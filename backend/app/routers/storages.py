"""Storage and storage-content endpoints."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile

from .. import (
    ctcatalog,
    guestguard,
    i18n,
    ownership,
    pvecache,
    pve_errors,
    security,
    store,
    vmconfig,
)
from ..pve import (
    ProxmoxClient,
    ProxmoxError,
    all_connection_clients,
    api_path,
    bound_connection,
    check_location,
    connection_label,
    get_client,
    requested_connection,
    set_request_connection,
)
from ..formatters import normalize_storage, pve_flag
from ..schemas import StorageDownloadUrl
from ..vm_scope import resolve_node_connection
from .backups import (
    BACKUP_CONTENT_TTL,
    _effective_owner,
    _owner_of,
    assert_backup_access,
)

logger = logging.getLogger(__name__)

#: PVE 拒绝上传文件时的扩展名话术。它只会说「扩展名不对」：没有中文，也不说
#: 这个内容类型接受哪些格式 —— 用户在浏览器里等了几十分钟的几 GB ISO，
#: 最后收到一句 ``filename: wrong file extension``，只能靠猜。
_UPLOAD_EXT_ERR = ("wrong extension", "invalid filename")

#: 磁盘镜像容器的 magic（文件前 4 字节）。扩展名不可信，这是唯一可靠的依据。
#:
#: Ubuntu 官方的 ``*-cloudimg-amd64.img`` 就是一只 qcow2 套着 ``.img`` 外壳
#: （3.5 GiB 虚拟 / 248 MiB 实际）。而 PVE 的 ``file_size_info`` 只对
#: ``.qcow2/.qed/.raw/.vmdk/.vdi/.vpc`` 这几种扩展名跑 ``qemu-img info``，
#: 其余（``.img`` 或自定义后缀）一律 ``stat`` 当裸盘 —— 于是 qcow2 容器会被
#: **整块当成 raw 复制**成系统盘，第一扇区是 ``QFI\xfb`` 而不是 ``55 aa``，
#: 开机就停在 ``Boot failed: not a bootable disk``。
#:
#: 上传是面板唯一拿得到文件字节的时刻，格式在这里判，别留给 PVE 按名字猜。
_IMAGE_MAGIC: Dict[bytes, str] = {
    b"QFI\xfb": "qcow2",
    b"KDMV": "vmdk",
}

#: PVE 会去 ``qemu-img info`` 的扩展名。不在这张表里的名字，PVE 不解析容器，
#: 直接按裸盘处理。判断只有一份，见 ``vmconfig.PVE_IMAGE_EXT``。
_PVE_RECOGNISED_EXT = vmconfig.PVE_IMAGE_EXT

#: 各内容类型常见的文件扩展名。仅用于出错时提示，真正的裁决者是 PVE ——
#: 所以这里宁含糊不过窄：写窄了会挡住用户，写宽了顶多少一句提示。
_UPLOAD_EXT_HINT: Dict[str, str] = {
    "iso": "ISO 安装镜像（.iso）或磁盘镜像（.img）",
    # .qcow2 / .raw / .vmdk 只有 import 目录收 —— iso 目录会以扩展名为由拒掉，
    # cloud 镜像与模板盘得传到这里才能被「从镜像建模板」选到。
    "import": "磁盘镜像（.qcow2 / .raw / .vmdk / .ova）",
    "vztmpl": "容器模板（.tar.gz / .tar.xz / .tar.zst / .tgz）",
    "backup": "备份文件（.vma / .vma.gz / .vma.lzo / .tar 系列）",
    "snippets": "片段文件（.yaml / .sh 等文本）",
}


def _probe_image_format(file: UploadFile) -> str:
    """读前 4 字节判断磁盘镜像的容器格式，认不出返回空串。

    只认 ``qcow2`` / ``vmdk`` 两种：ISO 安装盘、容器模板、备份归档都不是
    这两种 magic，返回空串即「照旧上传」。读不到（流不可 seek）也返回空串 ——
    宁可漏判，不能因为探测把一次正常上传拦下来。
    """
    try:
        file.file.seek(0)
        head = file.file.read(4)
    except Exception:  # noqa: BLE001 - 探测失败不阻断上传
        head = b""
    finally:
        # 无论成败都要把指针放回开头：探测动了读位置却没还原，后面就会
        # 少传几个字节，PVE 拿到一个坏文件还报「成功」。
        try:
            file.file.seek(0)
        except Exception:  # noqa: BLE001
            return ""
    for magic, fmt in _IMAGE_MAGIC.items():
        if head.startswith(magic):
            return fmt
    return ""


#: 容器模板压缩格式的 magic（前 4~6 字节）。扩展名可以被改，字节不会说谎。
_ARCHIVE_MAGIC: Tuple[Tuple[bytes, str], ...] = (
    (b"\x1f\x8b", "gzip"),
    (b"\xfd7zXZ\x00", "xz"),
    (b"\x28\xb5\x2f\xfd", "zstd"),
    (b"BZh", "bzip2"),
)


def _probe_vztmpl_format(file: UploadFile) -> str:
    """读前几个字节判断是不是合法的容器模板压缩包，认不出返回空串。

    与 :func:`_probe_image_format` 一样读完把指针放回开头；探测失败不抛异常。
    """
    try:
        file.file.seek(0)
        head = file.file.read(8)
    except Exception:  # noqa: BLE001
        head = b""
    finally:
        try:
            file.file.seek(0)
        except Exception:  # noqa: BLE001
            return ""
    for magic, fmt in _ARCHIVE_MAGIC:
        if head.startswith(magic):
            return fmt
    return ""


def _image_container_error(filename: str, fmt: str) -> str:
    """扩展名与容器格式对不上时给用户的话：说清后果，给出两条能走通的路。"""
    return (
        f"{filename} 实际是 {fmt} 磁盘镜像，扩展名却不在 PVE 会解析的那几种之内"
        f"（{'/'.join(_PVE_RECOGNISED_EXT)}）。对这种文件 PVE 不解析容器，直接按裸盘"
        "整块复制 —— 系统盘第一扇区就不是引导扇区，建出来的模板开机只会停在 "
        "“Boot failed: not a bootable disk”。\n"
        "两条可行做法：\n"
        f"① 上传到内容类型含 import 的存储，文件名以 {fmt} 结尾"
        "（面板会替你改好后缀，PVE 也能正确识别）；\n"
        f"② 先在宿主机上转成裸盘再上传：qemu-img convert -O raw {filename} 目标文件名.img。"
    )


def _upload_error_text(raw: str, content: str) -> str:
    """把 PVE 的上传拒绝话术翻成「该传什么」。"""
    lowered = str(raw).lower()
    if not any(needle in lowered for needle in _UPLOAD_EXT_ERR):
        return raw
    hint = _UPLOAD_EXT_HINT.get(content)
    detail = f"「{content}」通常放{hint}。" if hint else ""
    return (
        f"PVE 拒绝了这次上传：文件扩展名与所选内容类型不匹配。{detail}"
        f"（PVE 原文：{raw}）"
    )


async def bind_node_connection(node: Optional[str] = None) -> None:
    """路由级依赖：只给了节点名时，把请求绑定到拥有该节点的 PVE。

    与 :func:`app.vm_scope.bind_vm_connection` 同一套路 —— FastAPI 会把同名的
    查询参数 ``node`` 注入进来；**硬指定**了 ``X-PVE-Connection`` 时一律不干预
    （顶栏的软作用域不算，见 :func:`app.pve.bound_connection`）。
    推断本身复用 :func:`app.vm_scope.resolve_node_connection`（备份下载也要用）。
    """
    if not node or bound_connection():
        return
    conn_id = await resolve_node_connection(node)
    if conn_id:
        set_request_connection(conn_id)


router = APIRouter(
    prefix="/api",
    tags=["storages"],
    # 存储相关的接口都按「节点」寻址，统一在这里完成连接绑定
    dependencies=[Depends(bind_node_connection)],
)


def _raise(exc: ProxmoxError) -> None:
    raise HTTPException(
        status_code=exc.status_code if exc.status_code < 600 else 500,
        detail=exc.message,
    )


async def _storages_of_all_nodes(client: Any) -> List[Dict[str, Any]]:
    """汇总每个节点的存储状态。

    不能直接用 PVE 的 ``/storage``：那个端点返回的是存储「定义」（名称、类型、
    内容类型等），**没有 total / used / avail**。前端拿到的容量字段全是 undefined，
    「存储使用率」因此恒为 0。改成逐节点取 ``/nodes/{node}/storage`` 再拼起来，
    才是带容量数据的真实状态。单个节点不可达时跳过，不影响其余节点。
    """
    nodes = await client.nodes() or []
    names = [n.get("node") for n in nodes if n.get("node")]
    if not names:
        return []

    results = await asyncio.gather(
        *(client.storages(name) for name in names),
        return_exceptions=True,
    )

    merged: List[Dict[str, Any]] = []
    for name, items in zip(names, results):
        if isinstance(items, BaseException):
            logger.warning("读取节点 %s 的存储失败：%s", name, items)
            continue
        merged.extend(items or [])
    return merged


async def _storages_of_all_connections() -> List[Dict[str, Any]]:
    """汇总所有已保存 PVE 上的存储。

    与 ``/nodes`` 的语义保持一致：不指定 ``X-PVE-Connection`` 时覆盖全部主机，
    某一台连不上只跳过它自己。每条存储都标注来源连接 —— 两台主机上的同名存储
    是各自独立的两份容量，去重与展示都必须能区分开。
    """
    pairs = all_connection_clients()
    if not pairs:
        # 还没有任何连接配置，退回当前客户端，保留原有的报错行为
        return await _storages_of_all_nodes(get_client())

    async def collect(
        profile: Dict[str, Any], client: ProxmoxClient
    ) -> List[Dict[str, Any]]:
        try:
            items = await _storages_of_all_nodes(client)
        except ProxmoxError as exc:
            logger.warning(
                "读取 %s 的存储失败：%s", connection_label(profile), exc.message
            )
            return []
        cid = str(profile.get("id") or "")
        label = connection_label(profile)
        return [{**s, "connection_id": cid, "connection_name": label} for s in items]

    groups = await asyncio.gather(*(collect(p, c) for p, c in pairs))
    return [s for group in groups for s in group]


@router.get("/storages")
async def list_storages(
    node: Optional[str] = None,
    user: Dict[str, Any] = Depends(security.require_permission("storage.view")),
) -> List[Dict[str, Any]]:
    """存储列表。多 PVE 下的寻址规则与 ``/nodes`` 保持一致：

    * 只给 ``node`` —— ``bind_node_connection`` 已先把请求绑到该节点所在的 PVE；
    * 带了 ``X-PVE-Connection`` —— 只查该主机；
    * 都不给 —— 聚合全部主机的全部节点。

    不带 ``node`` 时绝不能直接查 ``/storage``：那个端点返回的是存储「定义」，
    没有 total / used / avail，前端容量会全是 undefined。
    """
    storages: List[Dict[str, Any]] = []
    try:
        if node or requested_connection():
            client = get_client()
            storages = (
                await client.storages(node)
                if node
                else await _storages_of_all_nodes(client)
            )
        else:
            storages = await _storages_of_all_connections()
    except ProxmoxError as exc:
        _raise(exc)

    # 单主机查询路径拿不到来源标识（只有聚合路径才会打标），而前端要靠它
    # 区分两台主机上的同名存储，这里统一补上本次实际使用的连接。
    from ..store import get_active_connection_id

    fallback = requested_connection() or str(get_active_connection_id() or "")
    rows = [
        normalize_storage(
            {**s, "connection_id": s.get("connection_id") or fallback}, node
        )
        for s in (storages or [])
    ]

    return rows


#: PBS 存储概况复用备份页的归档缓存（``BACKUP_CONTENT_TTL``）：两边读的是同一份
#: ``storage/content``，共用一个 key 才能让「刚建好的备份」同时出现在两处，
#: 也不会让同一次页面切换把 PVE 扫两遍。


def _pbs_console_url(config: Dict[str, Any]) -> Optional[str]:
    """从 PBS 存储定义拼出控制台地址；缺 ``server`` 时返回 ``None``。

    只用 ``server`` / ``port``：``username`` 之类的字段不该出现在响应里（存储定义
    是管理员视角的完整配置，前端只需要一个能点开的入口）。PBS 的 Web 服务默认
    跑在 8007 且只认 HTTPS。
    """
    server = str((config or {}).get("server") or "").strip()
    if not server:
        return None
    for prefix in ("https://", "http://"):
        if server.lower().startswith(prefix):
            server = server[len(prefix):]
    server = server.rstrip("/")
    if not server:
        return None
    port = str((config or {}).get("port") or "").strip() or "8007"
    return f"https://{server}:{port}/"


def _verify_state(entry: Optional[Dict[str, Any]]) -> Optional[str]:
    """PBS 归档的校验状态（``ok`` / ``failed`` / ``none``）；非 PBS 返回 ``None``。"""
    raw = (entry or {}).get("verification")
    if not isinstance(raw, dict):
        return None
    state = str(raw.get("state") or "").strip().lower()
    return state or None


def _backup_archive_owner(
    item: Dict[str, Any],
    owners: Dict[str, str],
    node: str,
    connection_id: str,
) -> Optional[str]:
    """归档的生效归属：机器归属优先，``[owner:x]`` 标记只作回落。

    与 ``routers/backups.list_backups`` 同一口径（那里是可见性判定的唯一实现，
    这里只是复用同一对函数）。两边口径一旦分叉，就会出现「备份列表里有 3 份、
    PBS 概况说 5 份」这种对不上的数字。
    """
    return _effective_owner(
        _owner_of(item.get("notes")), owners, node, item.get("vmid"), connection_id
    )


async def _scope_backup_archives(
    items: List[Dict[str, Any]],
    user: Dict[str, Any],
    node: str,
    connection_id: str,
) -> List[Dict[str, Any]]:
    """按当前用户的可见范围裁剪备份归档；管理员原样返回。

    **必须在缓存之外调用**（见 :func:`_scope_storage_content` 的同名说明）：
    ``backups:content`` 缓存的是 PVE 原始条目，把用户相关的过滤放进被缓存的
    lambda 会把 A 的可见集合缓存给 B。

    无归属记录、也没有创建者标记的归档对非管理员不可见 —— 与 ``/backups``
    的严格隔离一致（「未归属 = 管理员」）。
    """
    scope = await security.visible_owners(user)
    if scope is None:
        return list(items)
    owners = await ownership.guest_owners_map()
    # 运维代管（P2-7）：归档跟着机器归属走，但代管人也要能看见自己代管机器的备份，
    # 否则「能运维这台机器」在备份页上断掉。按 ref 精确匹配，不做节点名推断。
    steward_refs = await ownership.stewarded_refs_for(
        str(user.get("username") or "")
    )

    def _stewarded(item: Dict[str, Any]) -> bool:
        vmid = item.get("vmid")
        if vmid is None or not steward_refs:
            return False
        refs = {
            ownership.vm_ref(connection_id, node, vmid),
            ownership.vm_ref("", node, vmid),
        }
        return bool(refs & steward_refs)

    return [
        item
        for item in items or []
        if ownership.sees(
            scope, _backup_archive_owner(item, owners, node, connection_id)
        )
        or _stewarded(item)
    ]


@router.get("/storages/pbs-summary")
async def pbs_summary(
    node: Optional[str] = None,
    user: Dict[str, Any] = Depends(security.require_permission("storage.view")),
) -> List[Dict[str, Any]]:
    """PBS 存储的备份概况，供存储页的「最近备份」列与控制台入口使用。

    为什么要单独一个接口，而不是塞进 ``/storages``：后者是每个节点两次 PVE
    调用（节点列表 + 存储状态），而这里还要对**每个 PBS 存储**再扫一遍归档目录。
    把它塞进列表接口等于让「打开存储页」为 PBS 的额外读取买单；独立接口可以让
    前端只在真的存在 PBS 存储时才请求，且失败时不影响主列表。

    与 ``/backups`` 共用同一份归档缓存（key 前缀 ``backups:content``），备份新建 /
    删除后的缓存作废对这里同样生效。

    返回项按 ``(连接, 节点, 存储)`` 唯一 —— 两台 PVE 上的同名 PBS 存储是两份
    独立的数据，前端用它跟存储列表逐行对齐。

    ``console_url`` 只回给管理员（见下），其余字段仍是普通用户存备份所需的
    最小集：容量 / 归档数 / 最近一次备份时间。**非管理员看到的归档数、最近备份
    与最近 vmid 只统计自己可见的归档**（按归属表 + ``[owner:x]`` 标记解析，
    与 ``/backups`` 同口径）；无归属归档只对管理员可见。
    """
    from ..store import get_active_connection_id

    admin = security.is_admin(user)
    fallback = requested_connection() or str(get_active_connection_id() or "")
    pairs = all_connection_clients()
    wanted = requested_connection()
    if wanted:
        pairs = [p for p in pairs if str((p[0] or {}).get("id") or "") == wanted]
    if not pairs:
        # 还没有任何连接配置：保留与 /storages 相同的兜底行为
        pairs = [({}, get_client())]

    async def _archives(client: ProxmoxClient, cid: str, node_name: str, name: str):
        async def _load() -> List[Dict[str, Any]]:
            return await client.storage_content(node_name, name, content="backup")

        key = f"backups:content:{cid or '-'}:{node_name}:{name}:-"
        try:
            items = await pvecache.cached(key, BACKUP_CONTENT_TTL, _load)
        except ProxmoxError:
            # 单个存储读不到（未挂载 / 权限不足）只影响它自己
            return None
        # 缓存里是**原始**条目：归属裁剪必须在其外按当前用户现算，否则 A 的
        # 可见集合会被缓存给 B。租户只该看到自己机器（或带自己标记）的归档 ——
        # 归档数 / 最近备份 / 最近 vmid 全部从裁剪后的结果算。
        return await _scope_backup_archives(items or [], user, node_name, cid)

    async def collect(profile: Dict[str, Any], client: ProxmoxClient) -> List[Dict[str, Any]]:
        cid = str((profile or {}).get("id") or "") or fallback
        label = connection_label(profile) if profile else ""
        try:
            items = (
                await client.storages(node)
                if node
                else await _storages_of_all_nodes(client)
            )
        except ProxmoxError as exc:
            logger.warning("读取 %s 的存储失败：%s", label or cid, exc.message)
            return []

        pbs_items = [
            s for s in (items or [])
            if str(s.get("type") or "").strip().lower() == "pbs"
        ]
        if not pbs_items:
            return []
        # 存储定义里有 server / port / datastore（节点状态里没有）。读不到就只少了
        # 控制台入口，其余字段照常返回 —— 不让一次权限不足把整块概况打掉。
        try:
            definitions = await client.storages()
        except (ProxmoxError, Exception) as exc:  # noqa: BLE001
            logger.info("读取存储定义失败，PBS 控制台入口不可用：%s", exc)
            definitions = []
        defs = {str(d.get("storage") or ""): d for d in (definitions or [])}

        rows = await asyncio.gather(
            *(
                _archives(client, cid, str(s.get("node") or ""), str(s.get("storage") or ""))
                for s in pbs_items
            ),
            return_exceptions=True,
        )

        out: List[Dict[str, Any]] = []
        for item, archives in zip(pbs_items, rows):
            if isinstance(archives, BaseException) or archives is None:
                archives = []
            latest = max(
                archives or [], key=lambda entry: int(entry.get("ctime") or 0), default=None
            )
            definition = defs.get(str(item.get("storage") or "")) or {}
            out.append(
                {
                    "connection_id": cid,
                    "connection_name": label,
                    "node": str(item.get("node") or ""),
                    "storage": str(item.get("storage") or ""),
                    "archive_count": len(archives or []),
                    "last_ctime": int(latest.get("ctime") or 0) if latest else None,
                    "last_vmid": latest.get("vmid") if latest else None,
                    "last_verified": _verify_state(latest),
                    # 控制台入口是 PBS 的**管理面地址**（内网主机 + 8007 端口）。
                    # 只有管理员能拿到：普通用户看备份概况是为了确认「有没有备」，
                    # 不需要顺着这个 URL 摸到备份服务器的管理入口。
                    "console_url": _pbs_console_url(definition) if admin else None,
                    "datastore": str(definition.get("datastore") or ""),
                }
            )
        return out

    groups = await asyncio.gather(*(collect(p, c) for p, c in pairs))
    summary = [row for group in groups for row in group]
    summary.sort(
        key=lambda row: (
            row.get("connection_name") or "",
            row.get("node") or "",
            row.get("storage") or "",
        )
    )
    return summary


#: 存储内容列表的缓存时长（秒）。
#:
#: ``/nodes/{node}/storage/{storage}/content`` 是 PVE 里最慢的只读接口之一：
#: 目录型 / NFS / CIFS 存储每次都要真的扫一遍目录，冷缓存下几秒很常见。
#: 而这一页的用法是「点开一个存储看一眼、再点开另一个」——不缓存的话，每次点击
#: 都要重新扫一遍。20 秒足够覆盖「来回翻看几个存储」这一段，又短到不会让
#: 「刚上传的文件」长时间看不到（上传 / 删除成功后会主动作废缓存）。
_CONTENT_TTL = 20.0


#: 归属于某台客户机的内容类型：普通用户只能看自己名下机器的那几条。
#: ISO / vztmpl / snippets 是共享基础设施，不参与归属过滤（否则连安装镜像都选不到）。
_GUEST_CONTENT_TYPES = ("images", "rootdir", "backup", "import")
#: 不参与归属过滤的**已知**共享类型。必须是白名单：认不出的条目一律丢弃，
#: 否则一旦请求被打到别的 PVE 接口（用户表 / 任务列表），那些条目会被原样透传。
_SHARED_CONTENT_TYPES = ("iso", "vztmpl", "snippets")

def _check_location(node: str, storage: str) -> None:
    """校验 ``node`` / ``storage`` 的形状，不合法直接 400。

    这两个值来自查询参数，最终会出现在 PVE API 路径上。``api_path`` 会做编码，
    但「看起来就不像节点名」的值应该在入口就拒掉，而不是让它变成一个 404 或
    一条被编码成怪物的请求。字符集定义在 ``pve`` 里，上传等直接拼 URL 的
    调用方共用同一份。
    """
    try:
        check_location(node, storage)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _scope_storage_content(
    items: List[Dict[str, Any]],
    user: Dict[str, Any],
    node: str,
    storage: str,
) -> List[Dict[str, Any]]:
    """按归属裁剪存储内容清单。

    **必须在 ``pvecache`` 之外调用**：缓存 key 里没有用户，把过滤写进被缓存的
    lambda 会把 A 的可见集合缓存给 B（跨用户数据污染，比原来的泄露更糟）。

    判定分三类：
    * 导入文件（``import/`` 或 ``content=import``）：按 ``KIND_IMPORT`` 的 ref 判定；
    * 带 ``vmid`` 的卷（磁盘、备份归档）：按该客户机的归属判定，无归属记录的存量
      对普通用户不可见（与 ``/vms`` 同一套严格隔离）；
    * 其余（ISO、容器模板、片段）：共享资源，保持可见。
    """
    scope = await security.visible_owners(user)
    if scope is None:
        return items

    connection_id = guestguard.call_connection()
    if security.is_region_admin(user):
        region = store.connection_region(connection_id)
        return items if security.region_in_scope(user, region) else []

    owners = await ownership.guest_owners_map()
    import_owners: Optional[Dict[str, str]] = None
    out: List[Dict[str, Any]] = []
    for item in items or []:
        volid = str(item.get("volid") or "")
        ctype = str(item.get("content") or "")
        volume = volid.split(":", 1)[-1] if ":" in volid else volid

        if ctype == "import" or volume.startswith("import/"):
            if import_owners is None:
                import_owners = await ownership.owners_map(ownership.KIND_IMPORT)
            ref = ownership.import_ref(connection_id, storage, volume)
            if ownership.sees(scope, import_owners.get(ref)):
                out.append(item)
            continue

        vmid = item.get("vmid")
        if ctype not in _GUEST_CONTENT_TYPES and vmid is None:
            # 只放行已知的共享类型；认不出的条目丢掉。这一条是「参数被当成路径」
            # 的兜底：越权请求打到 /access/users 之类的接口时，返回的条目没有
            # content 字段，不该被当作共享资源原样透传给普通用户。
            if ctype in _SHARED_CONTENT_TYPES:
                out.append(item)
            continue
        if vmid is None:
            # 明确是客户机内容却拿不到 vmid：无法判定归属，严格隔离
            continue
        if ownership.sees(
            scope, ownership.vm_owner_from(owners, node, vmid, connection_id)
        ):
            out.append(item)
    return out


@router.get("/storages/content")
async def storage_content(
    node: str,
    storage: str,
    content: Optional[str] = Query(
        default=None, description="images | iso | backup | snippets | vztmpl"
    ),
    vmid: Optional[int] = None,
    user: Dict[str, Any] = Depends(security.require_permission("storage.view")),
) -> List[Dict[str, Any]]:
    _check_location(node, storage)
    client = get_client()
    # 连接作用域必须进 key：两台 PVE 上完全可能有同名节点 + 同名存储
    cache_key = (
        f"storage-content:{requested_connection() or ''}"
        f":{node}:{storage}:{content or ''}:{vmid or ''}"
    )
    try:
        items = await pvecache.cached(
            cache_key,
            _CONTENT_TTL,
            lambda: client.storage_content(node, storage, content=content, vmid=vmid),
        )
    except ProxmoxError as exc:
        _raise(exc)

    output: List[Dict[str, Any]] = []
    for item in items or []:
        volid = item.get("volid", "")
        output.append(
            {
                "volid": volid,
                "format": item.get("format", ""),
                "size": item.get("size"),
                "ctime": item.get("ctime"),
                "vmid": item.get("vmid"),
                "name": _display_name(volid),
                "content": item.get("content", content or ""),
                "used": item.get("used"),
                "protected": pve_flag(item.get("protected", 0)) == 1,
                "notes": item.get("notes", ""),
            }
        )
    # 归属裁剪放在缓存之后：缓存里是全量，按用户过滤只在出口做（见函数说明）
    output = await _scope_storage_content(output, user, node, storage)
    output.sort(key=lambda i: i.get("ctime") or 0, reverse=True)
    return output


def _display_name(volid: str) -> str:
    """``local:iso/ubuntu-24.04.iso`` -> ``ubuntu-24.04.iso``."""
    if "/" in volid:
        return volid.rsplit("/", 1)[-1]
    if ":" in volid:
        return volid.rsplit(":", 1)[-1]
    return volid


@router.delete("/storages/content")
async def delete_storage_content(
    request: Request,
    node: str = Query(...),
    storage: str = Query(...),
    volid: str = Query(...),
    user: Dict[str, Any] = Depends(security.require_permission("storage.manage")),
) -> Dict[str, Any]:
    """Delete a volume (ISO, backup, disk image, snippet).

    Parameters are query strings rather than a JSON body because some proxies
    strip request bodies from DELETE requests.
    """
    _check_location(node, storage)
    client = get_client()

    # 先确认这个卷真的存在：既拿到 content / vmid 用于归属判定，也避免「卷不存在
    # 也照发 DELETE」。注入形态（volid 里带 ../ 或 ?）在这里必然 404，请求根本
    # 发不出去 —— 这是除了路径编码之外的第二道。
    try:
        items = await client.storage_content(node, storage) or []
    except ProxmoxError as exc:
        _raise(exc)
    item = next(
        (i for i in items if str(i.get("volid") or "") == volid), None
    )
    if item is None:
        raise HTTPException(status_code=404, detail="该卷不存在")

    ctype = str(item.get("content") or "")
    volume = volid.split(":", 1)[-1] if ":" in volid else volid
    if ctype == "backup" or "vzdump" in volid:
        # 备份归档：严格归属（找不到卷 / 无归属 = 拒绝），改派后备份跟着机器走
        await assert_backup_access(
            user, node, storage, volid, strict_missing=True
        )
    elif ctype == "import" or volume.startswith("import/"):
        await guestguard.require_import_object(user, storage, volume)
    elif item.get("vmid") is not None:
        # 磁盘卷：按所属客户机的归属判定（rootdir = 容器，其余按虚拟机）
        kind = "ct" if ctype == "rootdir" else "vm"
        await guestguard.require_guest_object(
            user, node, int(item["vmid"]), kind
        )

    try:
        await client.delete(
            api_path("nodes", node, "storage", storage, "content", volid)
        )
    except ProxmoxError as exc:
        await security.audit(
            request, user, "storage.delete", target=f"{node}/{storage}/{volid}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    await security.audit(
        request, user, "storage.delete", target=f"{node}/{storage}/{volid}"
    )
    # 删掉的卷得立刻从列表里消失，不能等 TTL 到期
    pvecache.invalidate("storage-content:")
    # 容器模板列表缓存 60 秒（templates:vztmpl）：删掉的 vztmpl 要立刻从列表里消失
    if ctype == "vztmpl" or ":vztmpl/" in volid:
        pvecache.invalidate("templates:vztmpl")
    # PVE performs this synchronously and returns null.
    return {"task": None, "deleted": volid}


@router.post("/storages/upload")
async def upload_to_storage(
    request: Request,
    node: str = Form(...),
    storage: str = Form(...),
    content: str = Form("iso"),
    file: UploadFile = File(...),
    user: Dict[str, Any] = Depends(security.require_permission("storage.manage")),
) -> Dict[str, Any]:
    """Upload an ISO or image into a PVE storage.

    Streams the upload straight through to Proxmox so large ISOs never need to
    be buffered in memory.
    """
    # ``node`` 在 Form 里，路由器级的绑定依赖只能解析查询参数 / 路径参数，
    # 看不到它：不补这一次，请求固定落到「当前连接」，在另一套集群的节点上
    # 上传就会收到 ``hostname lookup 'node02' failed``（甚至传进同名的另一台）。
    await bind_node_connection(node)
    # 这条路径**绕过 client 直接拼 URL** 做流式转发：node / storage 不做形状校验
    # 的话，``..`` 经 httpx 点段归一化就变成另一条 PVE API（root 令牌）。
    _check_location(node, storage)
    client = get_client()
    http = await client._http()

    filename = file.filename or "upload.bin"
    endpoint = f"{client.conn.api_url}/nodes/{node}/storage/{storage}/upload"

    # 先按字节认清容器格式，再看名字对不对得上。
    #
    # 名字与内容不一致时不能放行：PVE 会按裸盘复制 qcow2 容器，建出来的模板
    # 开机就是「not a bootable disk」，而 PVE 那边整条任务都是成功的 ——
    # 故障会一路拖到开机那一刻才暴露（见 _IMAGE_MAGIC）。
    renamed_to = ""
    if content == "vztmpl":
        normalized = _normalize_vztmpl_name(filename)
        if normalized != filename:
            filename = normalized
            renamed_to = filename
        lowered = filename.lower()
        if not lowered.endswith(_VZTMPL_SUFFIX):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{filename} 不是容器模板：vztmpl 目录只收 tar 压缩包"
                    f"（{'/'.join(_VZTMPL_SUFFIX)}），例如 debian-12-standard_12.7-1_amd64.tar.zst。"
                ),
            )
        if not _SAFE_FILENAME_RE.match(filename):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"文件名 {filename} 含 PVE 不接受的字符：只能用字母、数字与 . _ -"
                    "（+ 会自动改成 _），且要以字母或数字开头。"
                ),
            )
        probed_archive = _probe_vztmpl_format(file)
        if not probed_archive:
            await security.audit(
                request, user, "storage.upload",
                target=f"{node}/{storage}/{filename}",
                result="failed", detail="unrecognised vztmpl container format",
            )
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{filename} 不是有效的 tar 压缩包（内容不是 gzip / xz / zstd / bzip2）。"
                    "容器模板请用 pveam 或官方提供的 .tar.gz / .tar.xz / .tar.zst 文件。"
                ),
            )
    if content in ("iso", "import"):
        probed = _probe_image_format(file)
        if probed and not filename.lower().endswith(_PVE_RECOGNISED_EXT):
            if content != "import":
                # iso 目录不收 .qcow2 / .vmdk（PVE 会以扩展名为由拒掉），
                # 改名上传照样失败 —— 只能当场说清楚该怎么处理。
                await security.audit(
                    request, user, "storage.upload",
                    target=f"{node}/{storage}/{filename}",
                    result="failed", detail=f"image container mismatch: {probed}",
                )
                raise HTTPException(
                    status_code=400, detail=_image_container_error(filename, probed)
                )
            # import 目录收 .qcow2/.vmdk：把后缀换对，PVE 就会去 qemu-img info，
            # 虚拟容量与容器格式都对，import-from 才能把盘建对。
            stem = filename.rsplit(".", 1)[0] if "." in filename else filename
            filename = f"{stem}.{probed}"
            renamed_to = filename

    # Stream the incoming file body to PVE as multipart form-data.
    try:
        files = {"filename": (filename, file.file, "application/octet-stream")}
        data = {"content": content}
        resp = await http.post(
            endpoint,
            data=data,
            files=files,
            headers=client._auth_headers(),
            timeout=httpx_timeout_long(),
        )
    except Exception as exc:  # noqa: BLE001
        await security.audit(
            request, user, "storage.upload", target=f"{node}/{storage}/{filename}",
            result="failed", detail=str(exc),
        )
        raise HTTPException(status_code=502, detail=f"上传失败：{exc}") from exc

    if resp.status_code >= 400:
        from ..pve import _extract_error

        raw = _extract_error(resp)
        # 审计留原文（对照 PVE 版本差异要用），给用户的换成「该传什么」
        await security.audit(
            request, user, "storage.upload", target=f"{node}/{storage}/{filename}",
            result="failed", detail=raw,
        )
        # 节点名被 PVE 当主机名解析：连接选错了，给一句能照着做的话，
        # 而不是把英文原文丢进「上传失败」里
        if pve_errors.is_unresolved(raw):
            raise HTTPException(
                status_code=502,
                detail=i18n.t(
                    "pve.error.nodeUnresolved",
                    node=pve_errors.unresolved_node(raw) or node,
                ),
            )
        # Proxmox 的 401/403 表示上游凭据问题，不能透传给前端当会话失效
        code = 502 if resp.status_code in (401, 403) else resp.status_code
        raise HTTPException(
            status_code=code, detail=_upload_error_text(raw, content)
        )

    await security.audit(
        request, user, "storage.upload", target=f"{node}/{storage}/{filename}"
    )

    # 新文件要能被下一次列表刷新看到，不能等 TTL 到期
    pvecache.invalidate("storage-content:")
    # 容器模板列表缓存 60 秒：刚上传的 vztmpl 必须立刻出现在新建容器向导里
    if content == "vztmpl":
        pvecache.invalidate("templates:vztmpl")
    # 镜像（iso / import）列表缓存 30 秒：新传的 ISO 得马上能被选中
    if content in ("iso", "import"):
        pvecache.invalidate("templates:images")

    payload = resp.json().get("data")
    return {
        "task": payload if isinstance(payload, str) else "",
        "filename": filename,
        # 非空表示文件名被改过：前端据此提示「已按内容识别为 qcow2，存成 xxx.qcow2」，
        # 免得用户在列表里找不到自己刚传的那个名字。
        "renamed_to": renamed_to,
    }


#: 压缩包后缀。PVE 的 download-url 不会解压，存进去就是一个没人能用的文件，
#: 等用户在建模板时才发现「镜像无效」比当场拒绝难查得多。
_COMPRESSED_SUFFIX = (".gz", ".xz", ".bz2", ".zip", ".zst", ".7z", ".tar")

#: ``iso`` 内容收的文件：安装盘。磁盘镜像一律走 import —— 放进 iso 目录时
#: PVE 不会解析容器（典型：Ubuntu 官方的 ``.img`` 其实是 qcow2）。
_ISO_IMAGE_SUFFIX = (".iso", ".dmg")

#: ``import`` 内容收的文件。``.img`` 不在这里：它会被 PVE 当裸盘整块复制，
#: 进来之前先改成 ``.qcow2``（见 _download_filename）。
_IMPORT_IMAGE_SUFFIX = vmconfig.PVE_IMAGE_EXT + (".ova",)

#: ``vztmpl`` 内容收的文件：容器系统模板本身就是 tar 压缩包。PVE 的
#: ``VZTMPL_EXT_RE`` 只认这几种（``.tgz`` 只是 gzip 的别名，一并收下）。
_VZTMPL_SUFFIX = (".tar.gz", ".tar.xz", ".tar.zst", ".tar.bz2", ".tgz")

#: PVE 对存储文件名的安全字符集（``$SAFE_CHAR_CLASS_RE``）。对不上会在传完之后
#: 才报 ``invalid filename``，所以先自己拦。
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


def _normalize_vztmpl_name(name: str) -> str:
    """容器模板文件名归一化。

    PVE 的 ``normalize_content_filename`` 只保留 ``[A-Za-z0-9_.-]``，会把 ``+``
    换成 ``_``。不先做这一步的话，接口返回的 volid 和存储里实际落盘的名字对
    不上（用户按返回的 volid 去选模板会选不中）。其余不安全字符交给调用方的
    ``_SAFE_FILENAME_RE`` 拦。
    """
    return name.replace("+", "_")


def _download_filename(url_path: str, wanted: str, content: str) -> str:
    """按内容类型校正下载后的文件名，返回最终名字。

    ``import`` 下的 ``.img`` 改成 ``.qcow2``：PVE 只对白名单后缀跑
    ``qemu-img info``，``.img`` 会被按裸盘整块复制 —— 如果那其实是一只 qcow2
    （Ubuntu 官方镜像就是这样），系统盘第一扇区就没有引导签名，模板开机停在
    ``Boot failed: not a bootable disk``。改成 ``.qcow2`` 后 PVE 会去解析内容，
    真 raw 的镜像也会被正确识别成 raw，两种情形都安全。
    """
    name = (wanted or "").strip() or unquote(url_path.rsplit("/", 1)[-1])
    if not name:
        raise HTTPException(
            status_code=400,
            detail="无法从链接推断文件名，请显式填写 filename（例如 ubuntu-24.04.qcow2）",
        )
    lowered = name.lower()

    if content == "vztmpl":
        if not lowered.endswith(_VZTMPL_SUFFIX):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{name} 不能放进 vztmpl 目录：容器模板必须是 tar 压缩包"
                    f"（{'/'.join(_VZTMPL_SUFFIX)}），例如 debian-12-standard_12.7-1_amd64.tar.zst。"
                ),
            )
        return _normalize_vztmpl_name(name)

    if lowered.endswith(_COMPRESSED_SUFFIX):
        raise HTTPException(
            status_code=400,
            detail=(
                f"{name} 是压缩包，PVE 的下载任务不会解压，存进去也用不了。"
                "请换未压缩的镜像链接（.qcow2 / .raw / .iso），"
                "或在宿主机上 gunzip 之后再导入。"
            ),
        )

    if content == "import":
        if lowered.endswith(".img"):
            return f"{name[: -len('.img')]}.qcow2"
        if not lowered.endswith(_IMPORT_IMAGE_SUFFIX):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{name} 不能放进 import 目录：那里收磁盘镜像"
                    f"（{'/'.join(_IMPORT_IMAGE_SUFFIX)}）。"
                    "ISO 安装盘请选内容类型为 iso 的存储。"
                ),
            )
        return name

    if not lowered.endswith(_ISO_IMAGE_SUFFIX):
        raise HTTPException(
            status_code=400,
            detail=(
                f"{name} 不能放进 iso 目录：那里只收安装盘（{'/'.join(_ISO_IMAGE_SUFFIX)}）。"
                "磁盘镜像（.qcow2 / .raw / .img）请下载到内容类型含 import 的存储 —— "
                "iso 目录里的磁盘镜像 PVE 不解析容器，会被当裸盘整块复制，建出来的模板开不了机。"
            ),
        )
    return name


@router.post("/storages/download-url")
async def download_image_from_url(
    payload: StorageDownloadUrl,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("storage.manage")),
) -> Dict[str, Any]:
    """让 **PVE** 直接把镜像从 URL 下载进存储，返回任务 UPID。

    这件事不该由面板代理字节来做：几百 MB 到几十 GB 的镜像走面板进程既占内存、
    又容易在反向代理那层超时；PVE 的 ``download-url`` 是原生任务，进度、限速、
    失败重试都由它管，面板只负责校验参数并等 UPID。

    校验的三件事都在「开始下载之前」做完，避免让用户等半小时才失败：
    链接协议、目标存储的内容类型、以及**文件名**（决定 PVE 会不会去解析容器）。

    边界：请求是 **PVE 节点**发出的，所以面板所在网段 / 节点内网的地址它也够得着
    （内网镜像站正是常见用法），不额外做地址黑白名单。能调用它的是持
    ``storage.manage`` 的账号 —— 与「往这台存储上传任意文件」等价。
    """
    parts = urlsplit(str(payload.url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise HTTPException(
            status_code=400, detail="下载链接只支持 http / https，且必须带主机名"
        )

    content = payload.content if payload.content in ("iso", "import", "vztmpl") else ""
    if not content:
        raise HTTPException(
            status_code=400,
            detail="content 只能是 import（磁盘镜像）、iso（安装盘）或 vztmpl（容器模板）",
        )

    original = (payload.filename or "").strip() or unquote(
        parts.path.rsplit("/", 1)[-1]
    )
    name = _download_filename(parts.path, payload.filename or "", content)
    if not _SAFE_FILENAME_RE.match(name):
        raise HTTPException(
            status_code=400,
            detail=(
                f"文件名 {name} 含 PVE 不接受的字符：只能用字母、数字与 . _ -"
                "（+ 会自动改成 _），且要以字母或数字开头（中文、空格会让 PVE 存进去之后列不出来）。"
            ),
        )

    # 路由级 ``bind_node_connection`` 只看得见**查询参数**，而这条接口的 node
    # 在 JSON body 里 —— 依赖里注入的永远是 None，等于没绑。请求于是落到
    # 「面板当前连接」，在那台 PVE 上找别的集群的节点名（``node02``），PVE 就把它
    # 当主机名解析，回 ``hostname lookup 'node02' failed``。这里按 body 里的节点
    # 补一次绑定；前端已带 ``X-PVE-Connection`` 时函数内部直接返回，不干预。
    await bind_node_connection(payload.node)

    client = get_client()
    try:
        storages = await client.storages(payload.node)
    except ProxmoxError as exc:
        _raise(exc)

    entry = next(
        (s for s in storages or [] if str(s.get("storage") or "") == payload.storage),
        None,
    )
    if entry is None:
        raise HTTPException(
            status_code=404,
            detail=f"节点 {payload.node} 上没有名为 {payload.storage} 的存储",
        )
    supported = {
        part.strip() for part in str(entry.get("content") or "").split(",")
    }
    if content not in supported:
        raise HTTPException(
            status_code=400,
            detail=(
                f"存储 {payload.storage} 的内容类型是「{entry.get('content') or '未设置'}」，"
                f"收不了 {content}。换个存储，或在 PVE 里给它加上这个内容类型。"
            ),
        )
    if pve_flag(entry.get("active", 1)) != 1:
        raise HTTPException(
            status_code=400,
            detail=f"存储 {payload.storage} 当前不可用（未挂载或节点离线）",
        )

    # 审计里不写整条链接：对象存储的预签名 URL 本身就带凭据，落库等于扩散
    safe_url = f"{parts.scheme}://{parts.netloc}{parts.path}"
    try:
        upid = await client.storage_download_url(
            payload.node,
            payload.storage,
            url=str(payload.url).strip(),
            content=content,
            filename=name,
            checksum=payload.checksum,
            checksum_algorithm=payload.checksum_algorithm,
            verify_certificates=payload.verify_certificates,
        )
    except ProxmoxError as exc:
        await security.audit(
            request, user, "storage.download",
            target=f"{payload.node}/{payload.storage}/{name}",
            result="failed", detail=f"{safe_url} → {exc.message}",
        )
        _raise(exc)

    await security.audit(
        request, user, "storage.download",
        target=f"{payload.node}/{payload.storage}/{name}",
        detail={"url": safe_url, "content": content},
    )

    # 新文件要能立刻出现在「镜像来源」下拉里。下载任务在 PVE 后台异步执行，
    # 前端要轮询到任务结束才刷新列表 —— 那时文件已在存储里，但不在这里失效
    # 缓存的话，列表会返回下载前的旧结果（IMAGES_TTL = 30s），刚下完的文件
    # 选不中，看起来像「下载了却没被自动选上」。做法与 /storages/upload 一致。
    if content in ("iso", "import"):
        pvecache.invalidate("templates:images")
    if content == "vztmpl":
        pvecache.invalidate("templates:vztmpl")
    pvecache.invalidate("storage-content:")

    return {
        "task": upid if isinstance(upid, str) else "",
        # 下载完成后就是这一卷：前端据此直接选中它，不必等列表刷新
        "volid": f"{payload.storage}:{content}/{name}",
        "filename": name,
        # 非空表示后缀被校正过（典型：.img → .qcow2）
        "renamed_to": name if name != original else "",
    }


def httpx_timeout_long() -> Any:
    """Long timeout for large uploads (ISOs can be several GB)."""
    import httpx

    return httpx.Timeout(1800.0, connect=20.0)


@router.get("/storages/ct-catalog")
async def list_ct_distro_catalog(
    fresh: bool = Query(False, description="绕过缓存，重新拉取各系统官方镜像索引"),
    user: Dict[str, Any] = Depends(security.require_permission("storage.manage")),
) -> List[Dict[str, Any]]:
    """各发行版官方容器模板目录（Linux Containers 官方镜像索引，amd64）。

    与 :func:`list_aplinfo` 的区别：aplinfo 是 PVE 自己打包的二十来个标准模板；
    这里列的是各发行版官方构建的容器根文件系统（Ubuntu / Debian / Alpine /
    Rocky / AlmaLinux / CentOS Stream / Fedora / Arch / openSUSE / Gentoo …），
    统一为扁平 ``root.tar.xz``，带 sha256 与下载直链。

    索引由面板服务端拉取并带缓存（索引约 1.2MB，不该每次打开弹窗都拉一遍）；
    真正下载仍走 :func:`download_image_from_url`（PVE 直连，不经过面板）。
    """
    import httpx

    try:
        return await ctcatalog.get_catalog(fresh=fresh is True)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"读取各系统官方镜像目录失败：{exc}",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"各系统官方镜像目录格式异常：{exc}",
        ) from exc


@router.get("/storages/aplinfo")
async def list_aplinfo(
    node: str = Query(...),
    user: Dict[str, Any] = Depends(security.require_permission("storage.manage")),
) -> List[Dict[str, Any]]:
    """PVE 官方应用模板目录（``GET /nodes/{node}/aplinfo``），只留容器模板。

    PVE 的 aplinfo 里同时有 ``lxc`` 与 ``qemu`` 两类；容器模板导入只关心
    ``type == "lxc"`` 的条目。``location`` 是官方下载直链，前端拿到后可以直接
    走 :func:`download_image_from_url`（content=vztmpl），不经过面板转发字节。
    """
    try:
        check_location(node, "x")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    client = get_client()
    try:
        items = await client.aplinfo(node)
    except ProxmoxError as exc:
        _raise(exc)
    out: List[Dict[str, Any]] = []
    for item in items or []:
        if str(item.get("type") or "").lower() != "lxc":
            continue
        out.append(
            {
                "template": str(item.get("template") or ""),
                "os": str(item.get("os") or ""),
                "version": str(item.get("version") or ""),
                "section": str(item.get("section") or ""),
                "description": str(item.get("description") or ""),
                "headline": str(item.get("headline") or ""),
                "location": str(item.get("location") or ""),
                "sha512sum": str(item.get("sha512sum") or ""),
                "md5sum": str(item.get("md5sum") or ""),
                "architecture": str(item.get("architecture") or ""),
                "package": str(item.get("package") or ""),
            }
        )
    out.sort(key=lambda i: (i["section"], i["os"], i["template"]))
    return out


@router.get("/storages/iso")
async def list_isos(
    node: str,
    user: Dict[str, Any] = Depends(security.require_permission("storage.view")),
) -> List[Dict[str, Any]]:
    """All ISO and disk-image volumes on a node, for the create wizard."""
    client = get_client()
    try:
        storages = await client.storages(node)
    except ProxmoxError as exc:
        _raise(exc)

    results: List[Dict[str, Any]] = []
    for storage in storages or []:
        name = storage.get("storage")
        contents = (storage.get("content") or "").split(",")
        if not name:
            continue
        for wanted in ("iso", "vztmpl"):
            if wanted not in contents:
                continue
            try:
                items = await client.storage_content(node, name, content=wanted)
            except ProxmoxError:
                continue
            for item in items or []:
                volid = item.get("volid", "")
                results.append(
                    {
                        "volid": volid,
                        "storage": name,
                        "name": _display_name(volid),
                        "size": item.get("size"),
                        "content": wanted,
                        "format": item.get("format", ""),
                        "is_cloud_image": volid.lower().endswith((".img", ".qcow2")),
                    }
                )
    return results
