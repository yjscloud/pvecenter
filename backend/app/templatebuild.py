"""后台自动制作 Cloud-Init 模板的流水线。

流程（每一步都会出现在作业的 ``steps`` 里，供界面展示进度）：

1. 准备镜像：已有 ``image`` 直接用；给了 ``url`` 则让 PVE ``download-url``
   下载进存储的 ``import`` 目录；支持下载后可选删除镜像文件。
2. 创建虚拟机并以 ``import-from`` 导入云镜像，按需扩容系统盘。
3. 启动虚拟机，等待 cloud-init 首次启动完成（静态地址或 Guest Agent 报了地址）。
4. 检测 Guest Agent；没有就经 cloud-init 注入的面板公钥用 SSH 登录并安装。
5. 执行「云模板初始化」（复用 ``aivm`` 的固定动作：开启 root SSH、关闭自动升级）。
6. 独立核验初始化结果：sshd 策略 / root 状态 / 自动升级配置与定时器 / QGA /
   PVE cloud-init 配置。任何一项失败都不转为模板。
7. 清理并关机：云镜像身份痕迹、临时快照、构建用 SSH 凭据、IP 配置恢复 DHCP，
   释放地址池登记，然后优雅关机（超时强制停止）。
8. 转为模板并验证模板配置（``template=1``）。

作业只存进程内存（与重装 / 导出作业一致）：面板重启后记录会丢，但虚拟机与模板
上的改动是真实发生过的。
"""
from __future__ import annotations

import asyncio
import logging
import re
import shlex
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from . import (
    aivm,
    defaults,
    formatters,
    guest_created,
    guest_ops,
    guestip,
    guestostype,
    ippool,
    isolation,
    ownership,
    panelkey,
    pve,
    pvecache,
    security,
    sshremote,
    vmconfig,
)
from .pve import ProxmoxError, api_path, client_for_connection, task_exit_ok
from .schemas import CloudInitSpec, DiskSpec, IpConfig, NetworkSpec, VmCreateRequest

logger = logging.getLogger(__name__)


#: 由镜像文件名 / 下载地址推测内置 cloud-init 用户名（与前端 cloudImages.ts 的
#: 规则保持一致）。调用方显式传了 ci_user 就不会走这里。
_CI_USER_RULES: Tuple[Tuple[Any, str], ...] = (
    (re.compile(r"opencloudos|open\s*cloud\s*os", re.I), "opencloudos"),
    (re.compile(r"alpine", re.I), "alpine"),
    (re.compile(r"almalinux|\balma\b", re.I), "almalinux"),
    (re.compile(r"rocky", re.I), "rocky"),
    (re.compile(r"centos[_-]?stream", re.I), "cloud-user"),
    (re.compile(r"centos", re.I), "centos"),
    (re.compile(r"ubuntu", re.I), "ubuntu"),
    (re.compile(r"debian", re.I), "debian"),
    (re.compile(r"fedora", re.I), "fedora"),
    (re.compile(r"open\s*suse|suse|sles", re.I), "opensuse"),
    (re.compile(r"arch[\s_-]*linux|archlinux|arch-cloud", re.I), "arch"),
    (re.compile(r"oracle", re.I), "opc"),
    (re.compile(r"kylin|麒麟", re.I), "kylin"),
    (re.compile(r"openeuler|open\s*euler", re.I), "openeuler"),
)


def guess_ci_user(*candidates: Any) -> str:
    """从镜像卷名 / 下载地址猜 cloud-init 默认用户名；猜不出返回 ubuntu。"""
    for candidate in candidates:
        text = str(candidate or "").strip()
        if not text:
            continue
        for pattern, user in _CI_USER_RULES:
            if pattern.search(text):
                return user
    return "ubuntu"


#: 自动制作模板的全部步骤（顺序固定）：界面按这份计划展示整个进度，
#: 每一步在开始 / 完成 / 失败 / 跳过时实时更新，不需要打开任务队列。
STEP_PLAN: List[tuple] = [
    ("image", "准备镜像"),
    ("download", "下载镜像"),
    ("create", "创建虚拟机并导入镜像"),
    ("resize", "扩容磁盘"),
    ("start", "启动虚拟机"),
    ("ready", "等待系统就绪"),
    ("agent", "检测并安装 Guest Agent"),
    ("init", "执行云模板初始化"),
    ("verify", "核验初始化结果"),
    ("cleanup", "清理并关机"),
    ("template", "转为模板"),
    ("delete_image", "删除下载的镜像"),
]


#: Ubuntu 26.04 (resolute) 云镜像的首启网卡改名竞态（LP #2136392）：cloud-init-local
#: 看到网卡上已有早期 IPv4LL（169.254/16，scope link）地址就不肯把网卡置 DOWN，内核
#: 拒绝重命名 ens*→eth0，netplan 的 eth0 配置永不生效，等待网络 120s 后仍拿不到地址，
#: SSH/QGA 都不通。cloud-init 26.3 已修。规避：建机时先给 net* 加 link_down=1，让网卡
#: 首启阶段没有载波、拿不到 IPv4LL，等改名阶段过去后再恢复链路；模板封存时再把
#: ``net.ifnames=0`` 写进 GRUB，让克隆出来的机器从内核起就叫 eth0，不再需要改名。
#:
#: 除镜像名 / 下载地址外，也认模板名字（用户给模板起名 Ubuntu26 之类的写法）：
#: 已有模板做不到逐台读盘里的发行版，只能按模板名 / 描述里的版本号兜底判断。
_NIC_RENAME_GUARD_RE = re.compile(
    r"resolute|26[._-]?04|ubuntu[\s._-]*26(?:\D|$)", re.I
)
#: 从开机到 cloud-init-local 完成网卡改名通常 10~20 秒：留足余量再恢复链路
NIC_RENAME_GUARD_DELAY = 45.0


def needs_nic_rename_guard(*values: Any) -> bool:
    """这些标识（镜像卷名 / 下载地址 / 模板名 / 描述）是否指向受改名竞态影响的镜像。"""
    return any(_NIC_RENAME_GUARD_RE.search(str(part or "")) for part in values)


def _needs_nic_rename_workaround(job: "TemplateBuildJob") -> bool:
    """按镜像标识判断是否需要「首启先断链」规避网卡改名竞态。"""
    return needs_nic_rename_guard(
        getattr(job, "image", ""),
        getattr(job, "image_url", ""),
        getattr(job, "volume", ""),
        getattr(job, "download_target", ""),
    )


class TemplateBuildError(RuntimeError):
    """流水线中的可读失败原因（直接展示给用户）。"""


class TemplateBuildCancelled(TemplateBuildError):
    """作业被用户主动停止（与失败区分开，便于收尾时做资源清理）。"""


class TemplateBuildJob:
    def __init__(
        self,
        *,
        owner: str,
        connection: str,
        node: str,
        name: str,
        storage: str,
        image_storage: str = "",
        image_url: str = "",
        image: str = "",
        disk_size: int = 20,
        cores: int = 1,
        memory: int = 2048,
        ostype: str = "l26",
        cpu_type: str = "host",
        balloon: Optional[int] = None,
        bridge: str = "vmbr0",
        ci_user: str = "",
        ssh_keys: str = "",
        tags: str = "",
        description: str = "",
        delete_image: bool = False,
        owner_scope: Optional[Any] = None,
    ) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.owner = owner
        self.connection = connection
        self.node = node
        self.vmid = 0
        self.vmid_auto = False           # 这个号只是建议 / 自动分配，被占用时可换号重取
        self.vmid_claimed = False        # VMID 是否已通过查重归属本作业（未归属时不能拿它做清理）
        self.ip_reserved = False         # 是否向地址池占过登记（冲突失败时不能误删别人的地址）
        self.nic_rename_guard = False    # 是否因首启网卡改名竞态先建了 link_down=1、待恢复链路
        self.name = name
        self.storage = storage
        self.image_storage = image_storage or storage
        self.image_url = image_url
        self.image = image
        self.volume = ""
        self.disk_size = int(disk_size or 0)
        self.cores = int(cores or 1)
        self.memory = int(memory or 2048)
        self.ostype = ostype or "l26"
        self.cpu_type = cpu_type or "host"
        self.balloon = balloon
        self.bridge = bridge or "vmbr0"
        self.ci_user = ci_user or guess_ci_user(image, image_url, name)
        self.ssh_keys = ssh_keys or ""
        self.tags = tags or ""
        self.description = description or ""
        self.delete_image = bool(delete_image)
        self.downloaded = False          # 当前镜像卷是否由本作业下载（删除时才允许删）
        self.owner_scope = owner_scope
        self.status = "running"          # running / success / failed / cancelled
        self.stage = ""
        self.detail = ""
        self.steps: List[Dict[str, Any]] = []
        self.plan: List[Dict[str, Any]] = [
            {"key": key, "step": label, "status": "pending", "detail": ""}
            for key, label in STEP_PLAN
        ]
        self.ip = ""
        self.ip_mismatch = False         # 客户机实际地址与 cloud-init 静态配置不一致
        self.template = False
        self.vm_created = False          # 虚拟机是否已经建出来（失败时据此决定是否保留归属/地址登记）
        self.create_started = False      # 是否已经向 PVE 提交建机任务（停止时据此判断残留）
        self.cancel_requested = False    # 用户点了「停止制作」
        self.active_upid = ""            # 当前正在等待的 PVE 任务（停止时先中止它）
        self.download_target = ""        # 本次下载的目标文件名（停止时清理残留）
        self.created = time.time()
        self.finished = 0.0
        self.started_at = 0.0
        self.task: Optional[asyncio.Task[Any]] = None

    def add_step(self, name: str, ok: bool, detail: str = "") -> None:
        self.steps.append({"step": name, "ok": bool(ok), "detail": str(detail or "")})
        self.stage = name

    def fail_step(self, name: str, detail: str = "") -> None:
        """记录失败步骤（末条已经是失败项时保留更具体的失败原因，不重复记）。"""
        if self.steps and not self.steps[-1].get("ok"):
            return
        self.add_step(name, False, detail)

    def mark(self, key: str, status: str, detail: Optional[str] = None) -> None:
        """更新步骤计划里某项的状态（pending / running / done / failed / skipped）。"""
        for item in self.plan:
            if item["key"] != key:
                continue
            item["status"] = status
            if detail is not None:
                item["detail"] = str(detail)[:500]
            if status == "running":
                self.stage = str(item["step"])
            return

    def fail_current(self, detail: str) -> None:
        """把当前执行中的步骤标为失败（已有失败项时保留原失败原因）。"""
        if any(item.get("status") == "failed" for item in self.plan):
            return
        for item in reversed(self.plan):
            if item.get("status") == "running":
                item["status"] = "failed"
                item["detail"] = str(detail)[:500]
                return
        # 没有显式 running 的步骤：先按阶段名匹配，再落到第一个待执行步骤
        for item in self.plan:
            if item.get("step") == self.stage and item.get("status") == "pending":
                item["status"] = "failed"
                item["detail"] = str(detail)[:500]
                return
        for item in self.plan:
            if item.get("status") == "pending":
                item["status"] = "failed"
                item["detail"] = str(detail)[:500]
                return

    def finish_plan(self) -> None:
        """成功收尾：未执行的步骤（如未勾选删除镜像）统一标为跳过。"""
        for item in self.plan:
            if item.get("status") in ("pending", "running"):
                item["status"] = "skipped"

    def cancel_plan(self, detail: str = "已停止制作") -> None:
        """用户停止：当前步骤标记为 cancelled，后续步骤标记为跳过。"""
        marked = False
        for item in self.plan:
            status = item.get("status")
            if status == "running":
                item["status"] = "cancelled"
                item["detail"] = str(detail)[:500]
                marked = True
            elif status == "pending":
                item["status"] = "skipped"
        if not marked:
            for item in self.plan:
                if item.get("status") == "skipped" and not item.get("detail"):
                    item["status"] = "cancelled"
                    item["detail"] = str(detail)[:500]
                    break

    def public(self) -> Dict[str, Any]:
        data = {
            "id": self.id,
            "owner": self.owner,
            "connection": self.connection,
            "node": self.node,
            "vmid": self.vmid,
            "name": self.name,
            "storage": self.storage,
            "image_storage": self.image_storage,
            "image_url": self.image_url,
            "image": self.image,
            "volume": self.volume,
            "disk_size": self.disk_size,
            "cores": self.cores,
            "memory": self.memory,
            "ostype": self.ostype,
            "tags": self.tags,
            "cpu_type": self.cpu_type,
            "balloon": self.balloon,
            "bridge": self.bridge,
            "ci_user": self.ci_user,
            "status": self.status,
            "cancel_requested": self.cancel_requested,
            "stage": self.stage,
            "detail": self.detail,
            "steps": list(self.steps),
            "plan": [dict(item) for item in self.plan],
            "ip": self.ip,
            "template": self.template,
            "created": self.created,
            "finished": self.finished,
            "started_at": self.started_at,
        }
        return data


_JOBS: Dict[str, TemplateBuildJob] = {}
_MAX_JOBS = 50
#: 取号与登记 vmid 的临界区：两个作业同时 nextid 会拿到同一个空号
_VMID_LOCK = asyncio.Lock()


def get_job(job_id: str) -> Optional[TemplateBuildJob]:
    return _JOBS.get(job_id)


def list_jobs() -> List[TemplateBuildJob]:
    return sorted(_JOBS.values(), key=lambda j: j.created, reverse=True)


def _prune() -> None:
    if len(_JOBS) <= _MAX_JOBS:
        return
    for job in sorted(_JOBS.values(), key=lambda j: j.created):
        if job.status == "running":
            continue
        _JOBS.pop(job.id, None)
        if len(_JOBS) <= _MAX_JOBS:
            break


def _download_name(url: str) -> str:
    """从 URL 推断落盘文件名，并按 import 目录规则把 .img 校正成 .qcow2。"""
    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    if not name:
        raise TemplateBuildError("无法从下载链接推断文件名，请在地址末尾带上 .qcow2 / .raw")
    lowered = name.lower()
    if lowered.endswith((".gz", ".xz", ".bz2", ".zip", ".zst", ".7z", ".tar")):
        raise TemplateBuildError(
            f"{name} 是压缩包，PVE 下载任务不会解压；请换未压缩的镜像链接"
        )
    if lowered.endswith(".img"):
        return f"{name[: -len('.img')]}.qcow2"
    if not lowered.endswith(vmconfig.PVE_IMAGE_EXT + (".ova",)):
        raise TemplateBuildError(
            f"{name} 不能放进 import 目录（需要 .qcow2 / .raw / .vmdk 等磁盘镜像）"
        )
    return name


def _task_ok(status: Dict[str, Any]) -> bool:
    return task_exit_ok((status or {}).get("exitstatus"))


async def _log_tail(client: Any, node: str, upid: str) -> str:
    try:
        lines = await client.task_log(upid, node=node, limit=50)
    except Exception:  # noqa: BLE001
        return ""
    text = " / ".join(
        str(item.get("t") or item.get("text") or "").strip()
        for item in (lines or [])
        if isinstance(item, dict)
    )
    return text[-300:]


async def start_build(
    *,
    owner: str,
    connection: str,
    node: str,
    name: str,
    storage: str,
    image_storage: str = "",
    image_url: str = "",
    image: str = "",
    vmid: Optional[int] = None,
    vmid_auto: bool = False,
    disk_size: int = 20,
    cores: int = 1,
    memory: int = 2048,
    ostype: str = "l26",
    cpu_type: str = "host",
    balloon: Optional[int] = None,
    bridge: str = "vmbr0",
    ci_user: str = "",
    ssh_keys: str = "",
    tags: str = "",
    description: str = "",
    delete_image: bool = False,
    owner_scope: Optional[Any] = None,
) -> TemplateBuildJob:
    """提交一次自动制作模板作业。

    能立刻发现的拒绝（缺镜像来源、命名冲突、同一台机器已有作业在跑）在这里就抛
    ``TemplateBuildError``，别让用户等几秒才收到一条参数错误。
    """
    url = str(image_url or "").strip()
    src = str(image or "").strip()
    if not src and not url:
        raise TemplateBuildError("请选择已有镜像文件，或填写镜像下载地址")
    if src:
        # 选了已有镜像卷就按「已有镜像」走，下载地址只是向导里残留的输入
        url = ""
    else:
        _download_name(url)
    for existing in _JOBS.values():
        if existing.status != "running":
            continue
        if existing.connection == connection and existing.node == node:
            if vmid and existing.vmid == vmid and not vmid_auto:
                raise TemplateBuildError(
                    f"VMID {vmid} 已有模板制作作业正在进行（作业 {existing.id}）"
                )
            if existing.name == name:
                raise TemplateBuildError(
                    f"名称 {name} 已有模板制作作业正在进行（作业 {existing.id}）"
                )

    job = TemplateBuildJob(
        owner=owner,
        connection=connection,
        node=node,
        name=name,
        storage=storage,
        image_storage=image_storage,
        image_url=url,
        image=src,
        disk_size=disk_size,
        cores=cores,
        memory=memory,
        ostype=ostype,
        cpu_type=cpu_type,
        balloon=balloon,
        bridge=bridge,
        ci_user=ci_user,
        ssh_keys=ssh_keys,
        tags=tags,
        description=description,
        delete_image=delete_image,
        owner_scope=owner_scope,
    )
    if vmid:
        job.vmid = int(vmid)
    # 没填 vmid 或只是向导预填的建议号：建机前若已被占用，允许自动换一个空号
    job.vmid_auto = bool(vmid_auto) or not bool(vmid)
    _JOBS[job.id] = job
    _prune()
    job.task = asyncio.create_task(_run_build(job))
    return job


# ----------------------------------------------------------------- execution


async def _ensure_image(job: TemplateBuildJob, client: Any) -> str:
    """第 1 步：得到可导入的镜像卷 ID。"""
    job.mark("image", "running", "检查镜像来源")
    if job.image:
        job.volume = job.image
        job.mark("download", "skipped", "使用已有镜像，无需下载")
        job.mark("image", "done", f"使用已有镜像 {job.image}")
        job.add_step("准备镜像", True, f"使用已有镜像 {job.image}")
        return job.image
    if not job.image_url:
        raise TemplateBuildError("没有可用的镜像来源")
    name = _download_name(job.image_url)
    # 同名文件已存在则直接复用，避免重复下载几十 GB
    try:
        items = await client.storage_content(
            job.node, job.image_storage, content="import"
        )
    except ProxmoxError:
        items = []
    existing = next(
        (
            item
            for item in (items or [])
            if str(item.get("volid") or "").endswith("/" + name)
        ),
        None,
    )
    if existing:
        volid = str(existing.get("volid") or "")
        job.volume = volid
        job.mark("download", "warn", f"复用存储里已有的 {name}，跳过下载")
        job.mark("image", "done", f"复用已下载镜像 {volid}")
        job.add_step("准备镜像", True, f"复用已下载镜像 {volid}")
        return volid
    job.mark("download", "running", f"{name} ← {job.image_url}")
    job.download_target = name
    try:
        result = await client.storage_download_url(
            job.node,
            job.image_storage,
            url=job.image_url,
            content="import",
            filename=name,
        )
    except ProxmoxError as exc:
        job.mark("download", "failed", f"提交下载任务失败：{exc.message}")
        raise TemplateBuildError(f"提交镜像下载任务失败：{exc.message}") from exc
    upid = result if isinstance(result, str) else (result or {}).get("task", "")
    if not isinstance(upid, str) or not upid.startswith("UPID:"):
        # 某些 PVE 版本直接同步返回 null，按「已完成」继续找文件
        upid = ""
    job.downloaded = True
    if upid:
        job.active_upid = upid
        try:
            status = await _await_cancellable(job, client, upid, timeout=3600)
        except ProxmoxError as exc:
            job.mark("download", "failed", f"等待下载任务失败：{exc.message}")
            raise TemplateBuildError(
                f"等待镜像下载任务失败：{exc.message}（任务 {upid}）"
            ) from exc
        finally:
            job.active_upid = ""
        if job.cancel_requested:
            raise TemplateBuildCancelled("已停止制作")
        if not _task_ok(status):
            tail = await _log_tail(client, job.node, upid)
            job.mark("download", "failed", f"{status.get('exitstatus') or '未知'}")
            raise TemplateBuildError(
                f"镜像下载失败：{status.get('exitstatus') or '未知'}"
                + (f"（{tail}）" if tail else "")
            )
    try:
        items = await client.storage_content(
            job.node, job.image_storage, content="import"
        )
    except ProxmoxError as exc:
        job.mark("download", "failed", f"读取存储内容失败：{exc.message}")
        raise TemplateBuildError(f"读取存储内容失败：{exc.message}") from exc
    match = next(
        (
            item
            for item in (items or [])
            if str(item.get("volid") or "").endswith("/" + name)
        ),
        None,
    )
    if not match:
        job.mark("download", "failed", f"存储 {job.image_storage} 里找不到 {name}")
        raise TemplateBuildError(
            f"下载任务已结束，但存储 {job.image_storage} 的 import 目录里找不到 {name}"
        )
    volid = str(match.get("volid") or "")
    job.volume = volid
    job.mark("download", "done", volid)
    job.mark("image", "done", f"{job.image_url} → {volid}")
    job.add_step("准备镜像", True, f"已下载 {job.image_url} → {volid}")
    return volid


async def _install_agent_via_ssh(
    job: TemplateBuildJob, client: Any, ip: str
) -> Tuple[bool, str]:
    """用 cloud-init 注入的面板公钥经 SSH 安装并启动 Guest Agent。

    返回 ``(是否成功, 诊断信息)``。失败原因要能直接展示在进度面板上 —— 首启
    阶段 cloud-init 还在跑 apt，SSH 端口先开、包列表还没就绪，这里是常见坑。
    """
    if not ip:
        return False, "没有可用的 IP"
    try:
        private_key = await panelkey.private_key()
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取面板 SSH 密钥失败：%s", exc)
        return False, f"读取面板 SSH 密钥失败：{exc}"
    row: Dict[str, Any] = {
        "id": f"template-build-{job.id}",
        "host": ip,
        "port": 22,
        "username": job.ci_user,
        "auth_type": "key",
        "secret": private_key,
        "origin": sshremote.ORIGIN_PANEL,
        "use_sudo": True,
    }
    # 首启时 SSH 往往比 cloud-init 先可用：必须先等 cloud-init 的首启包更新/升级
    # 跑完（会占着 apt/dpkg 锁并重新生成包索引），再带锁等待执行 apt-get；
    # 否则 update 被静默失败，install 只会得到 "Unable to locate package"。
    # 日志文件用 mktemp 每次新建：固定路径 /tmp/pvecenter-agent-install.log 在
    # Ubuntu 上会被 fs.protected_regular=2 挡住 —— 上一次尝试（另一个用户）留下的
    # 同名文件，root 也无法再打开写，报 "cannot create ... Permission denied"。
    #
    # 各发行版官方源的「过期 / 下线」处理（先按原源装，失败再切一次镜像重试）：
    # * Debian 10/11/9/8 已 EOL：deb.debian.org 包文件 404（apt update 仍 Hit），
    #   切 archive.debian.org；bullseye 安全套件叫 <codename>-security，更早的叫
    #   <codename>/updates；
    # * Ubuntu 已 EOL 的版本：archive/security.ubuntu.com 会下架，切
    #   old-releases.ubuntu.com；
    # * CentOS 7 的 mirrorlist.centos.org 已停服、CentOS Stream 8 已进 vault；而
    #   vault.centos.org / mirror.stream.centos.org 在国内会被 CloudFront 403，
    #   所以 RPM 系（CentOS/Rocky/Alma）失败时改写到阿里云镜像（centos-vault /
    #   centos-stream / rockylinux / almalinux）只用回退仓库重装；
    # * Alpine 的包在 community 仓库，没启用时自动补上；Arch 用 pacman（原脚本
    #   没有 pacman 分支，会直接报 unsupported package manager）。
    script = (
        "set -e\n"
        "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
        "log=$(mktemp /tmp/pvecenter-agent-install.XXXXXX) 2>/dev/null || log=/dev/null\n"
        "trap 'rm -f \"$log\"' EXIT\n"
        "has_agent() { [ -x /usr/sbin/qemu-ga ] || [ -x /usr/sbin/qemu-guest-agent ] || "
        "command -v qemu-guest-agent >/dev/null 2>&1 || command -v qemu-ga >/dev/null 2>&1; }\n"
        "fail() { echo \"$1\" >&2; tail -n 20 \"$log\" >&2; exit \"$2\"; }\n"
        # Alpine 的 ifupdown-ng 不处理 /etc/network/interfaces 里的 dns-nameservers，
        # cloud-init 写完静态网络后 /etc/resolv.conf 仍不存在，apk 会报
        # "DNS: transient error"。启动包安装前先把 cloud-init 已下发的 DNS 落盘。
        "ensure_resolv() {\n"
        "  if [ -s /etc/resolv.conf ] && grep -q '^nameserver' /etc/resolv.conf 2>/dev/null; then return 0; fi\n"
        "  ns=$(sed -n 's/.*dns-nameservers[[:space:]]*\\([^#]*\\).*/\\1/p' /etc/network/interfaces 2>/dev/null | head -1)\n"
        "  [ -n \"$ns\" ] || ns='223.5.5.5 119.29.29.29'\n"
        "  for n in $ns; do echo \"nameserver $n\"; done > /etc/resolv.conf 2>/dev/null || true\n"
        "}\n"
        "ensure_resolv\n"
        "if ! has_agent; then\n"
        "  if command -v cloud-init >/dev/null 2>&1; then "
        "timeout 900 cloud-init status --wait >/dev/null 2>&1 || true; fi\n"
        "  ensure_resolv\n"
        "  ID=; VERSION_ID=; VERSION_CODENAME=; "
        "if [ -r /etc/os-release ]; then . /etc/os-release; fi\n"
        "  if command -v apt-get >/dev/null 2>&1; then\n"
        "    apt_run() { DEBIAN_FRONTEND=noninteractive apt-get "
        "-o DPkg::Lock::Timeout=180 -o Acquire::Check-Valid-Until=false "
        "\"-o\" \"Dpkg::Options::=--force-confold\" \"$@\" >\"$log\" 2>&1; }\n"
        "    apt_update() { for i in 1 2 3; do apt_run update -qq && return 0; sleep 5; done; return 1; }\n"
        "    switch_debian_archive() {\n"
        "      [ \"${ID:-}\" = debian ] || return 1\n"
        "      case \"${VERSION_ID:-}\" in 11|10|9|8) ;; *) return 1 ;; esac\n"
        "      codename=\"${VERSION_CODENAME:-}\"; [ -n \"$codename\" ] || return 1\n"
        "      [ -f /etc/apt/sources.list ] && cp /etc/apt/sources.list "
        "/etc/apt/sources.list.pvecenter.bak 2>/dev/null || true\n"
        "      { echo \"deb http://archive.debian.org/debian $codename main contrib non-free\"; "
        "case \"${VERSION_ID}\" in 11|10) echo \"deb http://archive.debian.org/debian $codename-updates main contrib non-free\";; esac; "
        "if [ \"${VERSION_ID}\" = 11 ]; then echo \"deb http://archive.debian.org/debian-security $codename-security main contrib non-free\"; "
        "else echo \"deb http://archive.debian.org/debian-security $codename/updates main contrib non-free\"; fi; } "
        "> /etc/apt/sources.list\n"
        "      rm -f /etc/apt/sources.list.d/*.list 2>/dev/null || true\n"
        "      return 0\n"
        "    }\n"
        "    switch_ubuntu_old() {\n"
        "      [ \"${ID:-}\" = ubuntu ] || return 1\n"
        "      for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.list; do\n"
        "        [ -f \"$f\" ] || continue\n"
        "        sed -i -e 's|https\\?://[a-z0-9.]*archive\\.ubuntu\\.com/|http://old-releases.ubuntu.com/|g' "
        "-e 's|https\\?://security\\.ubuntu\\.com/|http://old-releases.ubuntu.com/|g' "
        "-e 's|https\\?://[a-z0-9.]*ports\\.ubuntu\\.com/|http://old-releases.ubuntu.com/|g' \"$f\"\n"
        "      done\n"
        "      return 0\n"
        "    }\n"
        "    if ! apt_update; then fail 'apt-get update failed:' 4; fi\n"
        "    if ! apt_run install -y -qq qemu-guest-agent; then\n"
        "      if switch_debian_archive || switch_ubuntu_old; then :; else fail 'apt-get install failed:' 5; fi\n"
        "      if ! apt_update; then fail 'apt-get update failed after mirror switch:' 4; fi\n"
        "      if ! apt_run install -y -qq qemu-guest-agent; then fail 'apt-get install failed:' 5; fi\n"
        "    fi\n"
        "  elif command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1; then\n"
        "    pm=dnf; command -v dnf >/dev/null 2>&1 || pm=yum\n"
        "    rpm_fallback_repo() {\n"
        "      major=\"${VERSION_ID%%.*}\"; base=\"\"; repos=\"\"\n"
        "      case \"${ID:-}\" in\n"
        "        centos)\n"
        "          if [ \"$major\" = 7 ]; then base=https://mirrors.aliyun.com/centos-vault/7.9.2009; repos='os updates extras'; "
        "elif [ \"$major\" = 8 ]; then base=https://mirrors.aliyun.com/centos-vault/8-stream; repos='BaseOS AppStream extras'; "
        "elif [ \"$major\" = 9 ] || [ \"$major\" = 10 ]; then base=https://mirrors.aliyun.com/centos-stream/${major}-stream; repos='BaseOS AppStream CRB'; fi ;;\n"
        "        rocky) base=https://mirrors.aliyun.com/rockylinux/$major; repos='BaseOS AppStream extras' ;;\n"
        "        almalinux) base=https://mirrors.aliyun.com/almalinux/$major; repos='BaseOS AppStream extras' ;;\n"
        "      esac\n"
        "      [ -n \"$base\" ] || return 1\n"
        "      : > /etc/yum.repos.d/pvecenter-fallback.repo\n"
        "      for r in $repos; do\n"
        "        p=$r; [ \"$r\" = os ] || p=\"$r/x86_64/os\"\n"
        "        { echo \"[pvecenter-$r]\"; echo \"name=pvecenter-$r\"; echo \"baseurl=$base/$p/\"; "
        "echo \"enabled=1\"; echo \"gpgcheck=0\"; echo \"skip_if_unavailable=1\"; } "
        ">> /etc/yum.repos.d/pvecenter-fallback.repo\n"
        "      done\n"
        "      return 0\n"
        "    }\n"
        "    if ! $pm install -y -q qemu-guest-agent >\"$log\" 2>&1; then\n"
        "      if rpm_fallback_repo; then\n"
        "        $pm install -y -q --disablerepo='*' --enablerepo='pvecenter-*' --nogpgcheck "
        "qemu-guest-agent >\"$log\" 2>&1 || fail 'package install failed:' 5\n"
        "      else fail 'package install failed:' 5; fi\n"
        "    fi\n"
        "  elif command -v zypper >/dev/null 2>&1; then\n"
        "    zypper --non-interactive --quiet install qemu-guest-agent >\"$log\" 2>&1 "
        "|| { zypper --non-interactive --quiet refresh >\"$log\" 2>&1 || true; "
        "zypper --non-interactive --quiet install qemu-guest-agent >\"$log\" 2>&1 "
        "|| fail 'zypper install failed:' 5; }\n"
        "  elif command -v apk >/dev/null 2>&1; then\n"
        "    ensure_resolv\n"
        "    apk update >\"$log\" 2>&1 || true\n"
        "    if ! apk add --quiet qemu-guest-agent >\"$log\" 2>&1; then\n"
        "      if [ -f /etc/apk/repositories ] && ! grep -q '/community' /etc/apk/repositories; then\n"
        "        repo=$(grep -m1 -E '^[^#].*/main' /etc/apk/repositories | sed 's|/main.*|/community|'); "
        "[ -n \"$repo\" ] && echo \"$repo\" >> /etc/apk/repositories || true\n"
        "      fi\n"
        "      apk update >\"$log\" 2>&1 || true\n"
        "      if ! apk add --quiet qemu-guest-agent >\"$log\" 2>&1; then\n"
        # dl-cdn 在国内网络经常解析/连接失败：切到阿里云镜像再试一次
        "        if grep -q 'dl-cdn.alpinelinux.org' /etc/apk/repositories 2>/dev/null; then\n"
        "          cp -a /etc/apk/repositories /etc/apk/repositories.pvecenter.bak 2>/dev/null || true\n"
        "          sed -i 's|https\\?://dl-cdn.alpinelinux.org|https://mirrors.aliyun.com|g' /etc/apk/repositories\n"
        "          ensure_resolv\n"
        "          apk update >\"$log\" 2>&1 || true\n"
        "          apk add --quiet qemu-guest-agent >\"$log\" 2>&1 || fail 'apk add failed:' 5\n"
        "        else fail 'apk add failed:' 5; fi\n"
        "      fi\n"
        "    fi\n"
        "  elif command -v pacman >/dev/null 2>&1; then\n"
        "    if ! pacman -S --noconfirm --needed qemu-guest-agent >\"$log\" 2>&1; then\n"
        "      pacman-key --init >\"$log\" 2>&1 || true\n"
        "      pacman-key --populate archlinux >\"$log\" 2>&1 || true\n"
        "      pacman -Sy --noconfirm --needed qemu-guest-agent >\"$log\" 2>&1 "
        "|| fail 'pacman install failed:' 5\n"
        "    fi\n"
        "  else fail 'unsupported package manager' 3; fi\n"
        "fi\n"
        "systemctl enable --now qemu-guest-agent >/dev/null 2>&1 || "
        "systemctl enable --now qemu-ga >/dev/null 2>&1 || "
        "rc-update add qemu-guest-agent default >/dev/null 2>&1 || true\n"
        "rc-service qemu-guest-agent start >/dev/null 2>&1 || "
        "service qemu-guest-agent start >/dev/null 2>&1 || true\n"
        # Alpine 的 qemu-guest-agent 包只带 /usr/bin/qemu-ga，没有 OpenRC 脚本：
        # 没有 systemd 时直接用 -d 拉起守护进程。
        "if ! ps -ef 2>/dev/null | grep -q '[q]emu-ga'; then "
        "ga=$(command -v qemu-ga || command -v qemu-guest-agent || true); "
        "[ -n \"$ga\" ] && \"$ga\" -d >/dev/null 2>&1 || true; fi\n"
        # RHEL / Rocky 的 QGA 默认禁用 guest-exec / guest-file RPC，模板构建需要放行
        "if [ -f /etc/sysconfig/qemu-ga ]; then "
        "sed -i 's/^BLACKLIST_RPC=.*/BLACKLIST_RPC=/' /etc/sysconfig/qemu-ga 2>/dev/null || true; "
        "sed -i 's/guest-exec[^ ,\"]*//g; s/guest-file[^ ,\"]*//g' /etc/sysconfig/qemu-ga 2>/dev/null || true; "
        "systemctl restart qemu-guest-agent >/dev/null 2>&1 || true; fi\n"
        "echo installed\n"
    )
    quoted = shlex.quote(script)
    # 云用户（ubuntu / debian / cloud-user …）大多不是 root：先试 sudo -n，
    # 不可用再按普通用户执行（镜像里默认就是 root 时直接成功）。
    # 若 sudo -n 真的以 root 跑过（输出里没有 sudo 自身的报错），失败就是
    # 安装本身失败，再换普通用户重跑一遍只会白等更久并留下误导性的
    # 「Permission denied」日志 —— 直接返回第一次的错误。
    last = ""
    # 云用户（ubuntu / debian / cloud-user …）大多不是 root：sudo 不可用（如
    # Alpine 只有 doas）再试 doas，最后按普通用户执行（镜像里默认就是 root 时直接成功）。
    attempts = (
        ("sudo", "sudo -n sh -c "),
        ("doas", "doas -n sh -c "),
        ("", "sh -c "),
    )
    for index, (tool, prefix) in enumerate(attempts):
        try:
            ok, output = await sshremote.run_command(row, prefix + quoted, timeout=1200)
        except Exception as exc:  # noqa: BLE001
            logger.info("SSH 安装 Guest Agent 异常（%s）：%s", ip, exc)
            return False, f"SSH 执行异常：{exc}"
        output = (output or "").strip()
        if ok:
            return True, output[-300:] or "installed"
        last = output[-300:] or "无输出"
        logger.info("SSH 安装 Guest Agent 失败（%s，%s）：%s", ip, prefix.strip(), last)
        # 提权工具本身不可用才换下一种；若已以 root 运行且失败，直接返回错误。
        if index < len(attempts) - 1 and aivm._escalation_unavailable(tool, output):
            continue
        break
    return False, last


async def _restore_nic_links(job: TemplateBuildJob, client: Any) -> None:
    """首启改名保护结束：等过改名窗口后去掉建机时写入的 net* ``link_down=1``。"""
    deadline = time.monotonic() + max(0.0, NIC_RENAME_GUARD_DELAY)
    while True:
        _check_cancelled(job)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(2.0, remaining))
    last_error = ""
    for attempt in range(3):
        _check_cancelled(job)
        try:
            cfg = await client.qemu_config(job.node, job.vmid) or {}
            changes: Dict[str, str] = {}
            for key in isolation.net_keys(cfg):
                raw = str(cfg.get(key) or "")
                if isolation.is_link_down(raw):
                    changes[key] = isolation.set_link_down(raw, False)
            if not changes:
                return
            await client.qemu_set_config(job.node, job.vmid, changes)
            logger.info(
                "模板构建：已恢复 VM %s 虚拟网卡链路（%s）",
                job.vmid,
                "、".join(sorted(changes)),
            )
            return
        except TemplateBuildCancelled:
            raise
        except ProxmoxError as exc:
            last_error = exc.message
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
        if attempt < 2:
            await asyncio.sleep(2)
    raise TemplateBuildError(f"恢复虚拟机网卡链路失败（link_down 未解除）：{last_error}")


async def _wait_ready(job: TemplateBuildJob, client: Any, lease: Dict[str, Any]) -> str:
    """等待虚拟机启动完成：返回可用的 IP（可能为空，若 QGA 先就绪）。

    两条探测路：
    * QGA 已应答（镜像自带 agent）→ 直接可用 QGA 通道；
    * 有静态地址（地址池分配）→ 尝试用面板公钥 SSH 登录安装 agent。
    """
    deadline = time.monotonic() + 600
    if job.nic_rename_guard:
        job.mark(
            "ready",
            "running",
            "等待云镜像首启完成网卡改名（建机时先断开网卡链路规避改名竞态）",
        )
        await _restore_nic_links(job, client)
    job.mark("ready", "running", "等待 cloud-init 首次启动完成，并探测 Guest Agent / SSH")
    started = time.monotonic()
    last_progress = started
    ip = job.ip
    if not ip:
        try:
            cfg = await client.qemu_config(job.node, job.vmid) or {}
            ip = guestip.static_ip_from_config(cfg)
        except ProxmoxError:
            pass
    ssh_ready = False
    while time.monotonic() < deadline:
        if job.cancel_requested:
            raise TemplateBuildCancelled("已停止制作")
        try:
            await asyncio.wait_for(
                client.qemu_agent_ping(job.node, job.vmid), timeout=10
            )
            # 镜像可能禁用了 cloud-init 网络配置（例如 OpenCloudOS 的
            # 99-disable-network-config.cfg），地址池下发的静态地址不会生效，
            # 客户机实际走 DHCP。此时必须以 Guest Agent 自报的地址为准，否则后续
            # QGA 被 SELinux 拦下、切到临时 SSH 通道时会连向不可达的静态地址。
            # QGA 刚应答时网卡可能还没配好地址，给一小段窗口等它报上来。
            agent_ip = ""
            net_deadline = time.monotonic() + 20
            while True:
                try:
                    interfaces = await asyncio.wait_for(
                        client.qemu_agent_network(job.node, job.vmid), timeout=10
                    )
                    agent_ip = guestip.pick_agent_ip(interfaces or [], prefer=ip)
                except Exception:  # noqa: BLE001 - 取不到自报地址就沿用配置里的地址
                    agent_ip = ""
                if agent_ip or time.monotonic() >= net_deadline:
                    break
                await asyncio.sleep(2)
            if agent_ip and agent_ip != ip:
                logger.info(
                    "模板构建：客户机实际地址 %s 与配置地址 %s 不一致，改用实际地址",
                    agent_ip,
                    ip or "无",
                )
                if ip:
                    job.ip_mismatch = True
                ip = agent_ip
                job.ip = agent_ip
            # 云模板初始化在 SELinux 下会切到临时 SSH 通道：只有 QGA 写不了
            # /etc 时才需要等 SSH 就绪（等 cloud-init 注入面板公钥）；QGA 可写
            # 的系统不必为一个不可用的 SSH 空等。
            qga_blocked = True
            try:
                probe = await aivm._guest_text(
                    lease,
                    "f=/etc/.pvecenter-probe-$$; "
                    "(echo x > $f) 2>/dev/null && { rm -f $f; echo ok; } || echo denied",
                )
                qga_blocked = probe != "ok"
            except Exception:  # noqa: BLE001 - 探测失败按需要 SSH 处理
                qga_blocked = True
            if qga_blocked and ip and job.ci_user:
                ssh_deadline = time.monotonic() + 60
                while time.monotonic() < ssh_deadline:
                    if job.cancel_requested:
                        raise TemplateBuildCancelled("已停止制作")
                    try:
                        private_key = await panelkey.private_key()
                        probe_row: Dict[str, Any] = {
                            "id": f"template-build-probe-{job.id}",
                            "host": ip,
                            "port": 22,
                            "username": job.ci_user,
                            "auth_type": "key",
                            "secret": private_key,
                            "origin": sshremote.ORIGIN_PANEL,
                        }
                        ssh_ok, _ = await sshremote.run_command(
                            probe_row, "true", timeout=10
                        )
                    except Exception:  # noqa: BLE001 - 尚未就绪，继续等
                        ssh_ok = False
                    if ssh_ok:
                        break
                    await asyncio.sleep(2)
            job.mark("ready", "done", "系统已就绪，Guest Agent 有响应")
            job.mark("agent", "done", "Guest Agent 在运行")
            return ip
        except TemplateBuildCancelled:
            raise
        except Exception:  # noqa: BLE001
            pass
        if ip and not ssh_ready and job.ci_user:
            # 先确认 SSH 已可用（cloud-init 可能还在跑）
            try:
                private_key = await panelkey.private_key()
                row: Dict[str, Any] = {
                    "id": f"template-build-probe-{job.id}",
                    "host": ip,
                    "port": 22,
                    "username": job.ci_user,
                    "auth_type": "key",
                    "secret": private_key,
                    "origin": sshremote.ORIGIN_PANEL,
                }
                ok, _ = await sshremote.run_command(row, "true", timeout=15)
            except Exception:  # noqa: BLE001 - 还没起来，继续等
                ok = False
            if ok:
                ssh_ready = True
                job.mark("ready", "done", f"SSH 可达（{job.ci_user}@{ip}）")
                job.mark(
                    "agent",
                    "running",
                    "未检测到 Guest Agent，经 SSH 登录安装（等待 cloud-init 完成后安装）",
                )
                job.add_step("检测 Guest Agent", True, f"SSH 可达（{job.ci_user}@{ip}），安装 Guest Agent")
                installed = False
                install_note = ""
                for attempt in range(1, 4):
                    installed, install_note = await _install_agent_via_ssh(
                        job, client, ip
                    )
                    if installed:
                        break
                    logger.info(
                        "Guest Agent 安装第 %s 次失败（%s）：%s",
                        attempt,
                        ip,
                        install_note,
                    )
                    job.mark(
                        "agent",
                        "running",
                        f"安装 Guest Agent 第 {attempt} 次失败，重试中…（{install_note[:120]}）",
                    )
                    await asyncio.sleep(10)
                if installed:
                    # 安装后给 agent 一点启动时间
                    for _ in range(30):
                        if job.cancel_requested:
                            raise TemplateBuildCancelled("已停止制作")
                        await asyncio.sleep(3)
                        try:
                            await asyncio.wait_for(
                                client.qemu_agent_ping(job.node, job.vmid), timeout=10
                            )
                            job.mark("agent", "done", "已通过 SSH 安装并启动")
                            job.add_step("安装 Guest Agent", True, "已通过 SSH 安装并启动")
                            return ip
                        except Exception:  # noqa: BLE001
                            continue
                    job.mark(
                        "agent",
                        "failed",
                        "Guest Agent 安装后仍未响应（已安装但 QGA 无响应）",
                    )
                    job.add_step(
                        "安装 Guest Agent", False, "SSH 安装后 Guest Agent 仍未响应"
                    )
                    raise TemplateBuildError(
                        "Guest Agent 安装后仍未响应，无法继续云模板初始化"
                    )
                job.mark(
                    "agent",
                    "failed",
                    f"Guest Agent 安装失败：{install_note[:200]}",
                )
                job.add_step(
                    "安装 Guest Agent",
                    False,
                    f"SSH 安装失败：{install_note[:200]}",
                )
                raise TemplateBuildError(
                    f"Guest Agent 安装失败：{install_note[:300]}"
                )
        now = time.monotonic()
        if now - last_progress >= 15:
            last_progress = now
            waited = int(now - started)
            if ip:
                login = f"{job.ci_user}@{ip}" if job.ci_user else ip
                job.mark(
                    "ready",
                    "running",
                    f"等待 cloud-init 首启完成：Guest Agent 未响应，{login} 尚不可登录（已等待 {waited}s）",
                )
            else:
                job.mark(
                    "ready",
                    "running",
                    f"等待 cloud-init 首启完成并获取地址（已等待 {waited}s）",
                )
        await asyncio.sleep(5)
    job.mark(
        "ready",
        "failed",
        "等待虚拟机启动 / Guest Agent 就绪超时",
    )
    raise TemplateBuildError(
        "等待虚拟机启动 / Guest Agent 就绪超时。若镜像未内置或无法安装 "
        "qemu-guest-agent，请先手动制作带 Guest Agent 的镜像，或在支持 import "
        "的存储上配置 IP 地址池以便面板通过 SSH 安装。"
    )


async def _verify_init(lease: Dict[str, Any], client: Any, job: TemplateBuildJob) -> None:
    """独立核验云模板初始化结果，任何一项失败都抛错。"""
    failures: List[str] = []

    async def text(command: str) -> str:
        result = await aivm._agent_exec(lease, ["sh", "-c", command], timeout=60)
        return (result.get("out") or result.get("err") or "").strip()

    try:
        effective = await text(
            "sshd -T 2>/dev/null || /usr/sbin/sshd -T 2>/dev/null || true"
        )
    except Exception as exc:  # noqa: BLE001
        failures.append(f"无法读取 sshd 配置：{exc}")
        effective = ""
    permit, passauth = aivm._root_ssh_values(effective)
    if not aivm._root_ssh_ready(permit, passauth):
        failures.append(
            f"sshd 未允许 root 密码登录（permitrootlogin={permit or '?'} / "
            f"passwordauthentication={passauth or '?'}）"
        )
    status = await text("passwd -S root 2>&1 || true")
    if aivm._root_account_locked(status):
        failures.append(f"root 账号仍处于锁定状态（{status or '无输出'}）")
    active = await text(aivm.SSHD_STATUS_CMD)
    if not aivm._sshd_running(active):
        failures.append(f"sshd 未在运行（{active or '无输出'}）")
    for path in (aivm.CLOUD_NO_UPDATE_DROPIN, aivm.APT_NO_UPDATE_DROPIN):
        exists = await text(f"test -f {shlex.quote(path)} && echo yes || echo no")
        if exists != "yes":
            failures.append(f"缺少自动升级关闭配置 {path}")
    units = " ".join(aivm.AUTO_UPDATE_UNITS)
    failed = await text(
        f"for u in {units}; do "
        'systemctl cat "$u" >/dev/null 2>&1 || continue; '
        'state=$(systemctl is-enabled "$u" 2>/dev/null || true); '
        'active=$(systemctl is-active "$u" 2>/dev/null || true); '
        'if [ "$state" = enabled ] || [ "$state" = enabled-runtime ] '
        '|| [ "$active" = active ]; then echo "$u"; fi; done'
    )
    if failed:
        failures.append(f"仍有自动升级定时器处于启用/运行状态：{failed}")
    try:
        cfg = await client.qemu_config(job.node, job.vmid) or {}
    except ProxmoxError as exc:
        failures.append(f"读取 PVE 配置失败：{exc.message}")
        cfg = {}
    if str(cfg.get("ciuser") or "") != "root":
        failures.append(f"PVE cloud-init 的 ciuser 不是 root（{cfg.get('ciuser') or '空'}）")
    if not str(cfg.get("cipassword") or ""):
        failures.append("PVE cloud-init 未写入 cipassword")
    if failures:
        detail = "；".join(failures)
        job.mark("verify", "failed", detail)
        job.add_step("核验初始化结果", False, detail)
        raise TemplateBuildError(f"初始化核验未通过：{detail}")
    job.mark("verify", "done", "sshd / root / 自动升级 / QGA / PVE cloud-init 全部通过")
    job.add_step("核验初始化结果", True, "sshd / root 账号 / 自动升级 / QGA / PVE cloud-init 全部通过")


async def _cleanup_guest(
    lease: Dict[str, Any], job: TemplateBuildJob, client: Any
) -> bool:
    """清理客户机内构建痕迹与临时快照，恢复模板可用的干净状态。

    返回是否清理成功：配置类命令失败不致命（模板上还会清 sshkeys / DHCP），
    但删除授权公钥 / machine-id / SSH host key 失败会让模板克隆出重复身份或
    残留登录凭据，此时调用方必须中止转模板。
    """
    commands = [
        "cloud-init clean --logs --seed 2>/dev/null || true",
        "rm -rf /var/lib/cloud/* /var/lib/cloud/instances/* 2>/dev/null || true",
        "if [ -f /etc/machine-id ]; then : > /etc/machine-id; fi",
        "rm -f /etc/ssh/ssh_host_* 2>/dev/null || true",
        "rm -f /var/lib/systemd/random-seed 2>/dev/null || true",
        "rm -rf /var/lib/dhcp/* /var/lib/dhclient/* /var/lib/NetworkManager/*.lease 2>/dev/null || true",
        ": > /root/.bash_history 2>/dev/null || true",
        "for f in /home/*/.bash_history; do [ -f \"$f\" ] && : > \"$f\"; done 2>/dev/null || true",
        "rm -f /root/.ssh/known_hosts 2>/dev/null || true",
        "for f in /home/*/.ssh/known_hosts; do rm -f \"$f\"; done 2>/dev/null || true",
        "rm -f /root/.ssh/authorized_keys 2>/dev/null || true",
        "for f in /home/*/.ssh/authorized_keys; do rm -f \"$f\"; done 2>/dev/null || true",
        ": > /var/log/wtmp 2>/dev/null || true",
        ": > /var/log/lastlog 2>/dev/null || true",
        # 部分镜像（如 OpenCloudOS 9.6）带 99-disable-network-config.cfg，把 cloud-init
        # 的网络配置整个关掉，克隆后 PVE 下发的 ipconfig0 静态地址不会生效（只能走
        # DHCP）。转模板前把这类文件改名停用，模板克隆出的机器才能正常应用 cloud-init
        # 网络配置；原文件留 .pvecenter-bak 备份。
        "for f in /etc/cloud/cloud.cfg.d/*.cfg; do "
        "[ -f \"$f\" ] || continue; "
        "grep -Eqs \"config:[[:space:]]*['\\\"]?disabled\" \"$f\" || continue; "
        "cp -a \"$f\" \"$f.pvecenter-bak\" && rm -f \"$f\" || true; done",
        # 屏蔽「等网络在线」服务：Ubuntu 26.04 云镜像里 systemd-networkd-wait-online
        # 没有超时（Job ... running no limit），模板 ipconfig0 是 dhcp、克隆体首启
        # 网络还没就绪（或改名/链路保护窗口内）时会一直卡在这一步，开机要白等
        # 1~2 分钟甚至更久。屏蔽后 networkd / cloud-init 仍会异步把网络配好，
        # 只是不再拿「网络在线」卡住整个启动流程；NetworkManager 系镜像同理。
        "mkdir -p /etc/systemd/system && "
        "ln -sfn /dev/null /etc/systemd/system/systemd-networkd-wait-online.service && "
        "ln -sfn /dev/null /etc/systemd/system/NetworkManager-wait-online.service && true",
    ]
    if job.nic_rename_guard:
        # 把网卡命名钉成 eth0（关闭 systemd 可预测命名）：模板封存后每个克隆体首启
        # 都不必再做 ens*→eth0 改名，从内核起来就是 eth0，彻底绕开 26.04 云镜像的
        # 改名竞态（首启白等 120s + cloud-init 下发的静态地址不生效、回落到外部 DHCP）。
        commands.append(
            "if [ -f /etc/default/grub ]; then "
            "grep -q 'net.ifnames=0' /etc/default/grub || "
            "sed -i -E 's|^(GRUB_CMDLINE_LINUX=\")([^\"]*)(\".*)$|"
            "\\1\\2 net.ifnames=0 biosdevname=0\\3|' /etc/default/grub; "
            "grep -q 'net.ifnames=0' /etc/default/grub || "
            "printf '%s\\n' 'GRUB_CMDLINE_LINUX=\"$GRUB_CMDLINE_LINUX "
            "net.ifnames=0 biosdevname=0\"' >> /etc/default/grub; "
            "fi; "
            "if command -v update-grub >/dev/null 2>&1; then "
            "update-grub >/dev/null 2>&1 || true; "
            "elif [ -e /boot/grub/grub.cfg ] "
            "&& command -v grub-mkconfig >/dev/null 2>&1; then "
            "grub-mkconfig -o /boot/grub/grub.cfg >/dev/null 2>&1 || true; "
            "fi; true"
        )
    failed_cleanup: List[str] = []
    for command in commands:
        try:
            result = await aivm._agent_exec(lease, ["sh", "-c", command], timeout=60)
            if int(result.get("exitcode") or 0) != 0:
                failed_cleanup.append(command)
        except Exception:  # noqa: BLE001
            logger.debug("模板清理命令失败：%s", command, exc_info=True)
            failed_cleanup.append(command)
    if failed_cleanup:
        logger.warning("模板清理有 %d 条命令未成功：%s", len(failed_cleanup), failed_cleanup)
        job.mark("cleanup", "failed", "；".join(failed_cleanup)[:300])
        job.steps.append({  # 保留在进度里，但不重复同一步名
            "step": "清理构建痕迹",
            "ok": False,
            "detail": "；".join(failed_cleanup)[:300],
        })
        return False
    snapshot = str(lease.get("snapshot") or "")
    if snapshot:
        try:
            result = await client.qemu_snapshot_delete(
                job.node, job.vmid, snapshot
            )
            upid = result if isinstance(result, str) else (result or {}).get("task", "")
            if isinstance(upid, str) and upid.startswith("UPID:"):
                await client.wait_for_task(upid, timeout=300)
        except Exception as exc:  # noqa: BLE001
            logger.info("删除模板构建临时快照失败（%s/%s/%s）：%s", job.node, job.vmid, snapshot, exc)
    # 模板不应带构建阶段的静态 IP / SSH 公钥
    try:
        await client.qemu_set_config(
            job.node, job.vmid, {"ipconfig0": "ip=dhcp"}
        )
        try:
            await client.qemu_set_config(
                job.node, job.vmid, {"delete": "sshkeys"}
            )
        except Exception:  # noqa: BLE001 - 没有 sshkeys 键时 PVE 会报错，忽略
            pass
        await client.qemu_cloudinit_regen(job.node, job.vmid)
    except Exception as exc:  # noqa: BLE001
        logger.info("恢复模板 cloud-init 网络配置失败：%s", exc)
    return True


async def cancel_build(job_id: str) -> Optional[TemplateBuildJob]:
    """停止一个正在执行的制作作业。

    先中止当前等待的 PVE 任务，再取消 asyncio 任务让流水线退出；残留的虚拟机、
    下载文件与登记由 ``_cleanup_cancelled`` 收尾。
    """
    job = get_job(job_id)
    if job is None:
        return None
    if job.status != "running":
        return job
    job.cancel_requested = True
    upid = job.active_upid
    if upid:
        try:
            client = client_for_connection(job.connection) if job.connection else pve.get_client()
            await client.delete(api_path("nodes", job.node, "tasks", upid))
        except Exception:  # noqa: BLE001
            logger.debug("停止作业 %s 时中止 PVE 任务 %s 失败", job.id, upid, exc_info=True)
    if job.task is not None and not job.task.done():
        job.task.cancel()
    return job


async def _cleanup_cancelled(job: TemplateBuildJob) -> None:
    """用户停止后的清理：中止残留任务、销毁构建中的虚拟机、删除本次下载的镜像与登记。"""
    try:
        client = client_for_connection(job.connection) if job.connection else pve.get_client()
    except Exception:  # noqa: BLE001
        client = None
    # 1) 已提交的 PVE 任务仍在跑的话先中止
    if client is not None and job.active_upid:
        try:
            await client.delete(api_path("nodes", job.node, "tasks", job.active_upid))
        except Exception:  # noqa: BLE001
            pass
    # 2) 建出的临时虚拟机：尽量销毁（可能仍挂着导入任务，重试几次）
    if client is not None and job.vmid and job.vmid_claimed and (job.create_started or job.vm_created) and not job.template:
        for attempt in range(3):
            try:
                res = await client.qemu_destroy(job.node, job.vmid, purge=True)
                upid = res if isinstance(res, str) else (res or {}).get("task", "")
                if isinstance(upid, str) and upid.startswith("UPID:"):
                    await client.wait_for_task(upid, timeout=120)
                break
            except Exception:  # noqa: BLE001
                if attempt == 2:
                    logger.info(
                        "停止作业 %s 后销毁临时虚拟机 %s 失败（需手动清理）",
                        job.id, job.vmid, exc_info=True,
                    )
                else:
                    await asyncio.sleep(2)
    # 3) 本次下载的镜像文件：取消时也一并删除，避免残留占用存储
    if client is not None and job.downloaded:
        volid = job.volume
        if not volid and job.download_target:
            try:
                items = await client.storage_content(
                    job.node, job.image_storage, content="import"
                )
                match = next(
                    (
                        item
                        for item in (items or [])
                        if str(item.get("volid") or "").endswith("/" + job.download_target)
                    ),
                    None,
                )
                if match:
                    volid = str(match.get("volid") or "")
            except Exception:  # noqa: BLE001
                volid = ""
        if volid:
            storage = volid.split(":", 1)[0] or job.storage
            try:
                await client.delete(
                    api_path("nodes", job.node, "storage", storage, "content", volid)
                )
            except Exception:  # noqa: BLE001
                logger.debug("停止作业 %s 后删除镜像 %s 失败", job.id, volid, exc_info=True)
    # 4) 面板侧登记与缓存（VMID 还没归属本作业时不能拿它去清别人的登记）
    if job.vmid and job.vmid_claimed:
        try:
            await ippool.release_guest(job.connection, job.node, job.vmid)
        except Exception:  # noqa: BLE001
            pass
        try:
            await ownership.forget_guest(job.connection, job.node, job.vmid)
        except Exception:  # noqa: BLE001:
            pass
        try:
            await guest_created.drop_record(job.connection, job.node, job.vmid, "qemu")
        except Exception:  # noqa: BLE001
            pass
        try:
            await guestip.forget(job.connection, job.node, job.vmid, "qemu")
            guestostype.forget(job.connection, job.node, "qemu", job.vmid)
        except Exception:  # noqa: BLE001
            pass
        try:
            await guest_ops.clear(job.connection, job.node, job.vmid)
        except Exception:  # noqa: BLE001
            pass
    pvecache.invalidate("templates:meta:")
    pvecache.invalidate("vms:template-rootfs:")
    pvecache.invalidate("templates:images:")


async def _drop_ssh_rows(job: TemplateBuildJob) -> None:
    """丢掉构建期临时 SSH 行在连接池里的复用连接（凭据不应留在内存里）。"""
    for host_id in (f"template-build-{job.id}", f"template-build-probe-{job.id}"):
        try:
            sshremote.forget_connection(host_id)
        except Exception:  # noqa: BLE001
            logger.debug("清理临时 SSH 连接失败 %s", host_id, exc_info=True)


async def _release_if_unused(job: TemplateBuildJob) -> None:
    """建机前失败：地址池登记是提前占的，必须还回去（否则池里凭空少一个地址）。

    建机后失败保留虚拟机由用户决定（重试 / 手动处理），地址登记留着便于排查。
    """
    await _drop_ssh_rows(job)
    if job.vm_created or not job.vmid or not job.vmid_claimed:
        return
    await _release_ip(job)


async def _run_build(job: TemplateBuildJob) -> None:
    job.started_at = time.time()
    cancelled = False
    try:
        client = client_for_connection(job.connection) if job.connection else pve.get_client()
        await _execute(job, client)
    except (TemplateBuildCancelled, asyncio.CancelledError) as exc:
        cancelled = True
        job.status = "cancelled"
        job.detail = str(exc) or "已停止制作"
        job.cancel_plan(job.detail)
        if not job.steps or job.steps[-1].get("ok"):
            job.add_step(job.stage or "模板制作", False, job.detail)
    except TemplateBuildError as exc:
        job.status = "failed"
        job.detail = str(exc)
        job.fail_step(job.stage or "模板制作", str(exc))
        job.fail_current(str(exc))
    except ProxmoxError as exc:
        job.status = "failed"
        job.detail = exc.message
        job.fail_step(job.stage or "模板制作", exc.message)
        job.fail_current(exc.message)
    except Exception as exc:  # noqa: BLE001
        job.status = "failed"
        job.detail = f"{type(exc).__name__}: {exc}"
        job.fail_step(job.stage or "模板制作", job.detail)
        job.fail_current(job.detail)
        logger.exception("模板制作作业 %s 异常结束", job.id)
    else:
        if job.cancel_requested:
            cancelled = True
            job.status = "cancelled"
            job.detail = "已停止制作"
            job.cancel_plan(job.detail)
        else:
            job.status = "success"
            job.finish_plan()
    finally:
        job.finished = time.time()
        job.stage = ""
        await _drop_ssh_rows(job)
        if cancelled:
            try:
                # 清理是对外 IO，且可能刚被 cancel() 打断；用 shield 确保收尾跑完
                await asyncio.shield(_cleanup_cancelled(job))
            except Exception:  # noqa: BLE001
                logger.exception("模板制作作业 %s 停止后清理异常", job.id)
        if job.status == "failed":
            await _release_if_unused(job)
        if job.vmid and job.vmid_claimed and not cancelled:
            try:
                await guest_ops.clear(job.connection, job.node, job.vmid)
            except Exception:  # noqa: BLE001
                pass
        try:
            await security.audit_system(
                job.owner or "system",
                "template.build",
                target=f"{job.node}/{job.vmid or job.name}",
                result=(
                    "success"
                    if job.status == "success"
                    else "cancelled" if job.status == "cancelled" else "failed"
                ),
                detail=(
                    f"作业 {job.id}：{job.image or job.image_url} → "
                    f"{job.steps[-1].get('step') if job.steps else ''}"
                    + (f"；{job.detail}" if job.detail else "")
                )[:400],
            )
        except Exception:  # noqa: BLE001
            logger.debug("模板制作审计写入失败", exc_info=True)


def _is_vmid_conflict(message: Any) -> bool:
    """PVE 对 VMID 撞号的原始报错：``VM 107 already exists on node 'pve'``。"""
    return "already exists on node" in str(message or "").lower()


async def _allocate_vmid(job: TemplateBuildJob, client: Any) -> int:
    """在建机前挑一个确定没被占用的 VMID。

    向导预填的建议号（``vmid_auto``）从取号到用户点提交之间可能已经被别的机器
    或上一次失败留下的残留占走；显式填写的号也直接交给 PVE 会在下载完镜像后
    才报一句英文的 ``VM ... already exists on node``。这里统一查一次集群占用表，
    把同一连接上其他运行中作业的号也当作已占用，避免并发作业各自 ``nextid``
    拿到同一个空号。
    """
    async with _VMID_LOCK:
        occupied: set = set()
        try:
            rows = await client.cluster_resources()
        except Exception:  # noqa: BLE001 - 读不到占用表时退回 PVE nextid
            rows = []
        for row in rows or []:
            try:
                occupied.add(int(row.get("vmid")))
            except (TypeError, ValueError):
                continue
        for other in _JOBS.values():
            if other is job or other.status != "running":
                continue
            if other.connection != job.connection or not other.vmid:
                continue
            occupied.add(int(other.vmid))

        wanted = int(job.vmid or 0)
        if wanted and wanted not in occupied:
            return wanted
        if wanted and not job.vmid_auto:
            raise TemplateBuildError(f"VMID {wanted} 已被占用，请更换其他 VMID")
        try:
            candidate = int(await client.nextid())
        except ProxmoxError as exc:
            raise TemplateBuildError(f"获取 VMID 失败：{exc.message}") from exc
        except Exception as exc:  # noqa: BLE001
            raise TemplateBuildError(f"获取 VMID 失败：{exc}") from exc
        while candidate in occupied:
            candidate += 1
        if wanted and wanted != candidate:
            logger.info(
                "模板制作作业 %s：建议的 VMID %s 已被占用，自动改用 %s",
                job.id, wanted, candidate,
            )
        return candidate


async def _release_ip(job: TemplateBuildJob) -> None:
    """只释放本作业确实占过的地址登记，避免拿冲突号误删别的机器的登记。"""
    if not job.ip_reserved or not job.vmid:
        return
    job.ip_reserved = False
    try:
        await ippool.release_guest(job.connection, job.node, job.vmid)
    except Exception:  # noqa: BLE001
        logger.debug("模板制作释放地址登记失败", exc_info=True)


async def _execute(job: TemplateBuildJob, client: Any) -> None:
    # ---- 0. VMID：先查重，号冲突在建机前就说清楚 ----
    try:
        job.vmid = await _allocate_vmid(job, client)
    except TemplateBuildError as exc:
        job.mark("create", "failed", str(exc))
        job.fail_step("创建虚拟机并导入镜像", str(exc))
        raise
    job.vmid_claimed = True

    # ---- 1. 镜像 ----
    volid = await _ensure_image(job, client)
    job.image = volid
    nic_guard = _needs_nic_rename_workaround(job)
    job.nic_rename_guard = nic_guard

    # ---- 2. 创建并导入 ----
    job.mark("create", "running", "构建配置并创建虚拟机（import-from 导入系统盘）")
    for attempt in range(2):
        try:
            await guest_ops.record(
                guest_ops.KIND_CREATING,
                connection_id=job.connection,
                node=job.node,
                vmid=job.vmid,
                name=job.name,
                username=job.owner,
            )
        except Exception:  # noqa: BLE001
            pass

        # cloud-init：注入面板公钥以便首次启动后通过 SSH 安装/检查 Guest Agent
        try:
            pubkey = await panelkey.public_key(job.owner)
        except Exception:  # noqa: BLE001
            pubkey = ""
        keys = "\n".join(
            line for line in (*[s.strip() for s in job.ssh_keys.splitlines() if s.strip()], pubkey) if line
        )
        ci_enabled = bool(job.ci_user)
        ip_entry = IpConfig(ip="dhcp", gateway="")
        assigned_ip = ""
        try:
            allocations = await ippool.allocate(
                [ippool.PoolScope(bridge=job.bridge)],
                owner_scope=job.owner_scope,
                node=job.node,
                connection_id=job.connection,
                vmid=job.vmid,
                guest_type="qemu",
            )
            job.ip_reserved = True
            if allocations and allocations[0] is not None:
                alloc = allocations[0]
                ip_entry.ip = alloc.cidr
                ip_entry.gateway = alloc.gateway
                assigned_ip = alloc.ip
        except ippool.PoolExhausted as exc:
            raise TemplateBuildError(f"地址池已满：{exc}") from exc
        except Exception as exc:  # noqa: BLE001
            raise TemplateBuildError(f"地址池分配失败：{exc}") from exc
        job.ip = assigned_ip

        dns = ""
        try:
            dns = await defaults.effective_dns(None)
        except Exception:  # noqa: BLE001
            pass
        # 不少云镜像（例如 Alpine）默认把 cloud-init 创建的用户锁住（shadow 里是 ``!``），
        # sshd 会以 "account is locked" 拒绝公钥登录。给云用户写一个临时口令让 cloud-init
        # 解锁账号；后续「云模板初始化」会把 PVE 的 cipassword 改成 root 口令。
        ci_password = aivm._new_root_password() if ci_enabled else None
        payload = VmCreateRequest(
            node=job.node,
            vmid=job.vmid,
            name=job.name,
            memory=job.memory,
            cores=job.cores,
            sockets=1,
            ostype=job.ostype,
            cpu_type=job.cpu_type,
            balloon=job.balloon,
            scsi_hw="virtio-scsi-single",
            bios="seabios",
            agent=True,
            tags=job.tags or None,
            description=job.description or None,
            source_image=volid,
            disks=[
                DiskSpec(
                    storage=job.storage,
                    size=max(1, job.disk_size or 20),
                    interface="scsi0",
                    format="qcow2",
                )
            ],
            networks=[
                NetworkSpec(bridge=job.bridge, model="virtio", link_down=nic_guard)
            ],
            cloudinit=CloudInitSpec(
                enabled=True,
                user=job.ci_user,
                password=ci_password,
                ssh_keys=keys or None,
                nameserver=dns or None,
                ip_configs=[ip_entry],
            )
            if ci_enabled
            else None,
        )
        try:
            storage_types: Dict[str, str] = {}
            config = vmconfig.build_vm_config(
                payload,
                vmid=job.vmid,
                storage_types=storage_types,
                import_disk=True,
            )
        except ValueError as exc:
            await _release_ip(job)
            raise TemplateBuildError(str(exc)) from exc
        try:
            result = await client.qemu_create(job.node, config)
        except ProxmoxError as exc:
            # 建机没成功：把刚占住的池地址还回去，别让池白少一个地址
            await _release_ip(job)
            # 取号到建机之间被别的请求抢先占用：建议号/自动号的作业换一个空号再试一次
            if attempt == 0 and job.vmid_auto and _is_vmid_conflict(exc.message):
                old_vmid = job.vmid
                logger.warning(
                    "模板制作作业 %s：VMID %s 建机时已被占用，自动换号重试",
                    job.id, old_vmid,
                )
                try:
                    await guest_ops.clear(job.connection, job.node, old_vmid)
                except Exception:  # noqa: BLE001
                    pass
                job.vmid_claimed = False
                job.vmid = 0
                try:
                    job.vmid = await _allocate_vmid(job, client)
                except TemplateBuildError as alloc_exc:
                    raise TemplateBuildError(
                        f"创建虚拟机失败：{exc.message}（{alloc_exc}）"
                    ) from exc
                job.vmid_claimed = True
                job.ip = ""
                job.mark(
                    "create",
                    "running",
                    f"VMID {old_vmid} 已被占用，改用 VMID {job.vmid} 重试",
                )
                continue
            raise TemplateBuildError(f"创建虚拟机失败：{exc.message}") from exc
        upid = result if isinstance(result, str) else (result or {}).get("task", "")
        break
    job.create_started = True
    job.active_upid = upid if isinstance(upid, str) else ""
    try:
        await _wait_task(job, client, job.node, upid, timeout=3600, label="创建虚拟机并导入镜像")
    except TemplateBuildError:
        await _release_ip(job)
        raise
    finally:
        job.active_upid = ""
    job.vm_created = True
    job.mark("create", "done", f"VMID {job.vmid} ← {volid}")
    job.add_step("创建虚拟机并导入镜像", True, f"VMID {job.vmid} ← {volid}")
    # 扩容
    if job.disk_size:
        job.mark("resize", "running", f"扩容到 {job.disk_size}G")
        try:
            r = await client.qemu_resize(
                job.node, job.vmid, "scsi0", f"{job.disk_size}G"
            )
            r_upid = r if isinstance(r, str) else (r or {}).get("task", "")
            if isinstance(r_upid, str) and r_upid.startswith("UPID:"):
                await _wait_task(job, client, job.node, r_upid, timeout=600, label="扩容磁盘")
            job.mark("resize", "done", f"{job.disk_size}G")
            job.add_step("扩容磁盘", True, f"{job.disk_size}G")
        except TemplateBuildCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            job.mark("resize", "warn", str(exc)[:200])
            job.add_step("扩容磁盘", False, str(exc)[:200])
    else:
        job.mark("resize", "skipped", "未设置扩容")

    _check_cancelled(job)

    # 记录面板侧元数据
    try:
        await asyncio.gather(
            guest_created.record(
                job.connection,
                job.node,
                job.vmid,
                "qemu",
                source="import",
                username=job.owner,
            ),
            ownership.claim(
                ownership.KIND_VM,
                ownership.vm_ref(job.connection, job.node, job.vmid),
                job.owner,
            ),
        )
    except Exception:  # noqa: BLE001
        logger.debug("模板构建登记归属/创建时间失败", exc_info=True)

    # ---- 3. 启动 ----
    job.mark("start", "running", "开机")
    try:
        start_res = await client.qemu_power(job.node, job.vmid, "start")
        start_upid = (
            start_res if isinstance(start_res, str) else (start_res or {}).get("task", "")
        )
        if isinstance(start_upid, str) and start_upid.startswith("UPID:"):
            await _wait_task(job, client, job.node, start_upid, timeout=300, label="启动虚拟机")
        job.mark("start", "done", "已开机")
        job.add_step("启动虚拟机", True, "已开机")
    except ProxmoxError as exc:
        raise TemplateBuildError(f"启动虚拟机失败：{exc.message}") from exc

    lease: Dict[str, Any] = {
        "id": f"build-{job.id}",
        "username": job.owner,
        "connection_id": job.connection,
        "node": job.node,
        "vmid": job.vmid,
        "vm_name": job.name,
        "guest_type": "qemu",
        "os_type": "linux",
        "mode": "compat",
        "access": aivm.ACCESS_OPS,
        "risk_max": aivm.RISK_CONFIG,
        "fs_ro": ["/"],
        "fs_rw": ["/"],
        "units": [],
        "status": "active",
        "snapshot": "",
        "_client": client,
        "_direct": True,
        "_temp_ssh_host_row": {},
    }

    # ---- 4. 等待就绪 + Guest Agent ----
    ready_ip = await _wait_ready(job, client, lease)
    _check_cancelled(job)
    if ready_ip and not job.ip:
        job.ip = ready_ip
    # SELinux 强制模式下的客户机里 QGA 写不了 /etc：备份一条临时云用户 SSH
    # 通道（凭据只在这个内存租约里，不落受管主机表），init 的固定动作会自动
    # 探测并在需要时切换过去。必须在 _wait_ready 拿到可达地址之后再建，
    # 否则镜像走 DHCP 时这里仍拿着地址池的静态地址。
    try:
        private_key = await panelkey.private_key()
        if job.ip:
            lease["_temp_ssh_host_row"] = {
                "id": f"template-build-{job.id}",
                "host": job.ip,
                "port": 22,
                "username": job.ci_user,
                "auth_type": "key",
                "secret": private_key,
                "origin": sshremote.ORIGIN_PANEL,
                "use_sudo": True,
            }
    except Exception:  # noqa: BLE001
        logger.debug("模板构建：准备临时 SSH 通道失败", exc_info=True)
    # 若走的是 SSH 安装分支，_wait_ready 已加过步骤；再确认 QGA 可用
    try:
        await asyncio.wait_for(client.qemu_agent_ping(job.node, job.vmid), timeout=15)
        if not any(s.get("step") in ("检测 Guest Agent", "安装 Guest Agent") for s in job.steps):
            job.mark("agent", "done", "Guest Agent 在运行")
            job.add_step("检测 Guest Agent", True, "已安装并运行")
    except Exception as exc:  # noqa: BLE001
        job.mark("agent", "failed", "Guest Agent 未响应")
        raise TemplateBuildError("Guest Agent 未响应，无法执行云模板初始化") from exc

    # ---- 5. 云模板初始化（复用 aivm 固定动作，不依赖 AI 配置）----
    job.mark("init", "running", "开启 root SSH 登录并关闭自动升级")
    try:
        with aivm.playbook_scope("rootssh"):
            outcome = await aivm._tool_enable_root_ssh(lease, {})
    except Exception as exc:  # noqa: BLE001
        job.mark("init", "failed", str(exc)[:300])
        job.add_step("云模板初始化", False, str(exc)[:300])
        raise TemplateBuildError(f"云模板初始化失败：{exc}") from exc
    if not outcome.get("ok"):
        job.mark("init", "failed", str(outcome.get("output") or "")[:400])
        job.add_step("云模板初始化", False, str(outcome.get("output") or "")[:400])
        raise TemplateBuildError(
            "云模板初始化失败：" + str(outcome.get("output") or "")[:400]
        )
    job.mark("init", "done", "root SSH 登录与关闭自动升级已配置")
    job.add_step("云模板初始化", True, "root SSH 登录与关闭自动升级已配置")

    # ---- 6. 独立核验 ----
    job.mark("verify", "running", "核查 sshd / root / 自动升级 / QGA / PVE cloud-init")
    try:
        await _verify_init(lease, client, job)
    except TemplateBuildError:
        raise
    except Exception as exc:  # noqa: BLE001
        job.mark("verify", "failed", str(exc)[:300])
        job.add_step("核验初始化结果", False, str(exc)[:300])
        raise TemplateBuildError(f"初始化核验异常：{exc}") from exc

    # ---- 7. 清理并关机 ----
    job.mark("cleanup", "running", "清理构建痕迹并关机")
    if job.ip_mismatch:
        job.add_step(
            "等待系统就绪",
            True,
            f"客户机实际地址 {job.ip} 与 cloud-init 静态配置不一致（镜像可能禁用了 "
            "cloud-init 网络配置），已改用实际地址继续",
        )
    cleanup_ok = await _cleanup_guest(lease, job, client)
    if not cleanup_ok:
        raise TemplateBuildError(
            "清理客户机构建痕迹时部分命令失败，为防止模板残留身份/凭据信息已取消转模板"
        )
    try:
        shut = await client.qemu_power(job.node, job.vmid, "shutdown", timeout=120)
        shut_upid = shut if isinstance(shut, str) else (shut or {}).get("task", "")
        if isinstance(shut_upid, str) and shut_upid.startswith("UPID:"):
            job.active_upid = shut_upid
            try:
                status = await _await_cancellable(job, client, shut_upid, timeout=180)
            finally:
                job.active_upid = ""
            if not _task_ok(status) and not job.cancel_requested:
                # 优雅关机超时：强制停止
                stop_res = await client.qemu_power(job.node, job.vmid, "stop")
                stop_upid = (
                    stop_res
                    if isinstance(stop_res, str)
                    else (stop_res or {}).get("task", "")
                )
                if isinstance(stop_upid, str) and stop_upid.startswith("UPID:"):
                    await _wait_task(job, client, job.node, stop_upid, timeout=120, label="关机")
    except ProxmoxError as exc:
        raise TemplateBuildError(f"关机失败，未转为模板：{exc.message}") from exc
    _check_cancelled(job)
    # 确认确实已关机
    try:
        st = await client.qemu_status(job.node, job.vmid) or {}
    except ProxmoxError as exc:
        raise TemplateBuildError(f"读取关机状态失败：{exc.message}") from exc
    if str(st.get("status") or "") != "stopped":
        raise TemplateBuildError(
            f"虚拟机仍处于 {st.get('status') or '未知'} 状态，无法转为模板"
        )
    job.mark("cleanup", "done", "已清理构建痕迹并关机")
    job.add_step("清理并关机", True, "已清理构建痕迹并关机")

    # ---- 8. 转为模板 ----
    _check_cancelled(job)
    job.mark("template", "running", "冻结为模板并校验 template=1")
    try:
        tpl_res = await client.qemu_to_template(job.node, job.vmid)
        tpl_upid = (
            tpl_res if isinstance(tpl_res, str) else (tpl_res or {}).get("task", "")
        )
        if isinstance(tpl_upid, str) and tpl_upid.startswith("UPID:"):
            job.active_upid = tpl_upid
            try:
                status = await _await_cancellable(job, client, tpl_upid, timeout=600)
            finally:
                job.active_upid = ""
            if not _task_ok(status) and not job.cancel_requested:
                raise TemplateBuildError(
                    f"转换为模板失败：{status.get('exitstatus') or '未知'}"
                )
        _check_cancelled(job)
        cfg = await client.qemu_config(job.node, job.vmid) or {}
        if not formatters.pve_flag(cfg.get("template", 0)):
            raise TemplateBuildError("转模板任务已结束，但模板配置里没有 template=1")
    except ProxmoxError as exc:
        raise TemplateBuildError(f"转换为模板失败：{exc.message}") from exc
    _check_cancelled(job)
    job.template = True
    job.mark("template", "done", f"已转为模板 {job.name}（VMID {job.vmid}）")
    job.add_step("转为模板", True, f"已转为模板 {job.name}（VMID {job.vmid}）")

    # 模板不带构建阶段的地址登记
    try:
        await guestip.forget(job.connection, job.node, job.vmid, "qemu")
        guestostype.forget(job.connection, job.node, "qemu", job.vmid)
        await ippool.release_guest(job.connection, job.node, job.vmid)
    except Exception:  # noqa: BLE001
        pass
    pvecache.invalidate("templates:meta:")
    pvecache.invalidate("vms:template-rootfs:")
    pvecache.invalidate("templates:images:")
    # 可选：删除下载的镜像文件（仅删本次下载的那个卷）
    if job.delete_image and job.downloaded and job.volume:
        storage = job.volume.split(":", 1)[0] or job.storage
        job.mark("delete_image", "running", f"删除 {job.volume}")
        try:
            await client.delete(
                api_path("nodes", job.node, "storage", storage, "content", job.volume)
            )
            job.mark("delete_image", "done", job.volume)
            job.add_step("删除下载的镜像", True, job.volume)
        except Exception as exc:  # noqa: BLE001
            job.mark("delete_image", "warn", str(exc)[:200])
            job.add_step("删除下载的镜像", False, str(exc)[:200])
    else:
        job.mark(
            "delete_image",
            "skipped",
            "未勾选删除或镜像不是本次下载的",
        )


def _check_cancelled(job: TemplateBuildJob) -> None:
    if job.cancel_requested:
        raise TemplateBuildCancelled("已停止制作")


async def _await_cancellable(
    job: TemplateBuildJob,
    client: Any,
    upid: str,
    *,
    timeout: float,
) -> Dict[str, Any]:
    """等待 PVE 任务结束；作业被停止时立即放弃等待并抛取消异常。

    ``cancel_build`` 会先 DELETE 这个 PVE 任务，通常 ``wait_for_task`` 很快返回；
    为了防止 PVE 侧响应慢导致面板一直等着，这里把等待放进独立 task 做竞速。
    """
    waiter = asyncio.ensure_future(client.wait_for_task(upid, timeout=timeout))
    try:
        while True:
            if job.cancel_requested:
                waiter.cancel()
                raise TemplateBuildCancelled("已停止制作")
            done, _ = await asyncio.wait({waiter}, timeout=0.5)
            if waiter in done:
                break
        return waiter.result()
    except asyncio.CancelledError:
        waiter.cancel()
        if job.cancel_requested:
            raise TemplateBuildCancelled("已停止制作")
        raise
    finally:
        if not waiter.done():
            waiter.cancel()


async def _wait_task(
    job: TemplateBuildJob,
    client: Any,
    node: str,
    upid: Any,
    *,
    timeout: float,
    label: str,
) -> None:
    if not isinstance(upid, str) or not upid.startswith("UPID:"):
        return
    job.active_upid = upid
    try:
        status = await _await_cancellable(job, client, upid, timeout=timeout)
    except TemplateBuildCancelled:
        raise
    except ProxmoxError as exc:
        if job.cancel_requested:
            raise TemplateBuildCancelled("已停止制作") from exc
        raise TemplateBuildError(f"{label}等待任务失败：{exc.message}") from exc
    finally:
        if job.active_upid == upid:
            job.active_upid = ""
    if job.cancel_requested:
        raise TemplateBuildCancelled("已停止制作")
    if not _task_ok(status):
        tail = await _log_tail(client, node, upid)
        raise TemplateBuildError(
            f"{label}失败：{status.get('exitstatus') or '未知'}"
            + (f"（{tail}）" if tail else "")
        )
