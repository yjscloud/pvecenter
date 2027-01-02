"""自动制作模板流水线（``templatebuild``）的回归用例。

这些用例不启动 app、不碰数据库：直接驱动作业状态机与镜像准备步骤，
确保「参数拒绝 / 失败收口 / 一次性 root 密码 / 复用已有镜像」这些
不依赖真实 PVE 的契约不会退化。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import templatebuild  # noqa: E402
from app.pve import ProxmoxError  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_jobs():
    templatebuild._JOBS.clear()
    yield
    templatebuild._JOBS.clear()


class TestDownloadName:
    def test_img_is_renamed_to_qcow2(self):
        name = templatebuild._download_name(
            "https://cloud-images.ubuntu.com/noble/release/ubuntu-24.04-minimal-cloudimg-amd64.img"
        )
        assert name == "ubuntu-24.04-minimal-cloudimg-amd64.qcow2"

    def test_qcow2_kept(self):
        assert templatebuild._download_name("https://x/a/b.qcow2") == "b.qcow2"

    def test_archive_rejected(self):
        with pytest.raises(templatebuild.TemplateBuildError):
            templatebuild._download_name("https://x/a.qcow2.gz")

    def test_unknown_extension_rejected(self):
        with pytest.raises(templatebuild.TemplateBuildError):
            templatebuild._download_name("https://x/a.iso")

    def test_url_without_filename_rejected(self):
        with pytest.raises(templatebuild.TemplateBuildError):
            templatebuild._download_name("https://x/")


class TestStartValidation:
    def test_requires_image_or_url(self):
        with pytest.raises(templatebuild.TemplateBuildError):
            asyncio.run(
                templatebuild.start_build(
                    owner="u", connection="", node="pve1", name="t1", storage="local"
                )
            )

    def test_rejects_unsafe_url_before_creating_job(self):
        with pytest.raises(templatebuild.TemplateBuildError):
            asyncio.run(
                templatebuild.start_build(
                    owner="u",
                    connection="",
                    node="pve1",
                    name="t1",
                    storage="local",
                    image_url="https://x/a.iso",
                )
            )
        assert templatebuild.list_jobs() == []

    def test_existing_image_ignores_leftover_url(self):
        """选了已有镜像卷时，向导里残留的下载地址不参与校验也不触发下载。"""
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t1",
            storage="local",
            image="local:import/a.qcow2",
            image_url="https://x/a.iso",
        )
        assert job.image_url == "https://x/a.iso"  # 构造器不做校验

        async def fake_run(job):
            return None

        orig = templatebuild._run_build
        templatebuild._run_build = fake_run
        try:
            created = asyncio.run(
                templatebuild.start_build(
                    owner="u",
                    connection="",
                    node="pve1",
                    name="t2",
                    storage="local",
                    image="local:import/a.qcow2",
                    image_url="https://x/a.iso",
                )
            )
        finally:
            templatebuild._run_build = orig
        assert created.image_url == ""

    def test_duplicate_running_job_rejected(self):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="c",
            node="pve1",
            name="same",
            storage="local",
            image="local:import/a.qcow2",
        )
        job.vmid = 123
        job.status = "running"
        templatebuild._JOBS[job.id] = job
        with pytest.raises(templatebuild.TemplateBuildError):
            asyncio.run(
                templatebuild.start_build(
                    owner="u",
                    connection="c",
                    node="pve1",
                    name="other",
                    storage="local",
                    vmid=123,
                    image="local:import/a.qcow2",
                )
            )


class TestPublicSecret:
    def test_no_root_password_exposed(self):
        job = templatebuild.TemplateBuildJob(
            owner="alice", connection="", node="pve1", name="t", storage="local"
        )
        assert "root_password" not in job.public()


class TestGuessCiUser:
    """默认用户名不能再写死 ubuntu：应按镜像名 / 下载地址识别发行版。"""

    def test_known_distros(self):
        assert templatebuild.guess_ci_user("local:import/alpine-3.24.4-cloudinit.qcow2") == "alpine"
        assert templatebuild.guess_ci_user("https://x/OpenCloudOS-GenericCloud-9.6.qcow2") == "opencloudos"
        assert templatebuild.guess_ci_user("local:import/debian-12-genericcloud-amd64.qcow2") == "debian"
        assert templatebuild.guess_ci_user("CentOS-Stream-GenericCloud-9-latest.qcow2") == "cloud-user"
        assert templatebuild.guess_ci_user("AlmaLinux-9-GenericCloud.qcow2") == "almalinux"
        assert templatebuild.guess_ci_user("Rocky-9-GenericCloud.qcow2") == "rocky"
        assert templatebuild.guess_ci_user("Fedora-Cloud-Base-Generic.qcow2") == "fedora"
        assert templatebuild.guess_ci_user("Arch-Linux-x86_64-cloudimg.qcow2") == "arch"
        assert templatebuild.guess_ci_user("openSUSE-Leap-15.6.qcow2") == "opensuse"

    def test_unknown_falls_back_to_ubuntu(self):
        assert templatebuild.guess_ci_user("local:import/my-custom-image.qcow2") == "ubuntu"
        assert templatebuild.guess_ci_user("", None) == "ubuntu"

    def test_job_infers_from_image_and_url(self):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image="local:import/alpine-3.24.4-x86_64-cloudinit-r0.qcow2",
        )
        assert job.ci_user == "alpine"
        job2 = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image_url="https://x/debian-12-genericcloud-amd64.qcow2",
        )
        assert job2.ci_user == "debian"

    def test_explicit_ci_user_wins(self):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image="local:import/alpine-3.24.4-x86_64-cloudinit-r0.qcow2",
            ci_user="myuser",
        )
        assert job.ci_user == "myuser"


class TestStepPlan:
    def test_public_plan_lists_all_steps_pending(self):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        data = job.public()
        assert [item["key"] for item in data["plan"]] == [
            key for key, _ in templatebuild.STEP_PLAN
        ]
        assert all(item["status"] == "pending" for item in data["plan"])
        assert all(item["step"] for item in data["plan"])

    def test_mark_updates_status_and_stage(self):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.mark("download", "running", "下载中")
        item = next(i for i in job.plan if i["key"] == "download")
        assert item["status"] == "running"
        assert item["detail"] == "下载中"
        assert job.stage == item["step"]
        job.mark("download", "done", "已下载")
        assert item["status"] == "done"
        assert item["detail"] == "已下载"

    def test_fail_current_marks_running_step_and_keeps_others_pending(self):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.mark("create", "running")
        job.fail_current("建机失败")
        plan = {item["key"]: item for item in job.plan}
        assert plan["create"]["status"] == "failed"
        assert "建机失败" in plan["create"]["detail"]
        assert all(
            item["status"] == "pending"
            for item in job.plan
            if item["key"] != "create"
        )
        # 已有失败项时保留原失败原因
        job.fail_current("后续错误")
        assert "建机失败" in plan["create"]["detail"]

    def test_finish_plan_skips_leftover_steps(self):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.mark("template", "done")
        job.finish_plan()
        plan = {item["key"]: item for item in job.plan}
        assert plan["template"]["status"] == "done"
        assert plan["delete_image"]["status"] == "skipped"
        assert all(
            item["status"] in ("done", "skipped") for item in job.plan
        )


class TestEnsureImage:
    def test_existing_image_is_used_directly(self):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image="local:import/a.qcow2",
        )

        class Client:
            async def storage_content(self, *a, **k):  # pragma: no cover - 不该被调用
                raise AssertionError("已有镜像不应再查存储")

        volid = asyncio.run(templatebuild._ensure_image(job, Client()))
        assert volid == "local:import/a.qcow2"
        assert job.steps[-1]["ok"] is True
        plan = {item["key"]: item for item in job.plan}
        assert plan["image"]["status"] == "done"
        assert plan["download"]["status"] == "skipped"

    def test_downloaded_file_is_reused_without_download(self):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image_storage="imports",
            image_url="https://x/debian-12.qcow2",
        )

        class Client:
            async def storage_content(self, node, storage, content=None):
                assert storage == "imports"
                return [{"volid": "imports:import/debian-12.qcow2"}]

            async def storage_download_url(self, *a, **k):  # pragma: no cover
                raise AssertionError("已有同名文件不应重复下载")

        volid = asyncio.run(templatebuild._ensure_image(job, Client()))
        assert volid == "imports:import/debian-12.qcow2"
        assert job.downloaded is False
        assert job.image_storage == "imports"
        plan = {item["key"]: item for item in job.plan}
        assert plan["download"]["status"] == "warn"
        assert plan["image"]["status"] == "done"

    def test_fresh_download_marks_downloaded_and_uses_image_storage(self):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image_storage="imports",
            image_url="https://x/debian-12.img",
        )
        state = {"calls": 0}

        class Client:
            async def storage_content(self, node, storage, content=None):
                state["calls"] += 1
                if state["calls"] == 1:
                    return []
                return [{"volid": "imports:import/debian-12.qcow2"}]

            async def storage_download_url(self, node, storage, *, url, content, filename=None):
                assert storage == "imports"
                assert filename == "debian-12.qcow2"
                return "UPID:pve1:task"

            async def wait_for_task(self, upid, timeout=300):
                return {"status": "stopped", "exitstatus": "OK"}

        volid = asyncio.run(templatebuild._ensure_image(job, Client()))
        assert volid == "imports:import/debian-12.qcow2"
        assert job.downloaded is True
        assert any("已下载" in s["detail"] for s in job.steps)
        plan = {item["key"]: item for item in job.plan}
        assert plan["download"]["status"] == "done"
        assert plan["image"]["status"] == "done"

    def test_download_failure_raises(self):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image_url="https://x/debian-12.qcow2",
        )

        class Client:
            async def storage_content(self, *a, **k):
                return []

            async def storage_download_url(self, *a, **k):
                return "UPID:pve1:task"

            async def wait_for_task(self, upid, timeout=300):
                return {"status": "stopped", "exitstatus": "command failed"}

            async def task_log(self, upid, node=None, limit=50):
                return [{"t": "download failed"}]

        with pytest.raises(templatebuild.TemplateBuildError) as err:
            asyncio.run(templatebuild._ensure_image(job, Client()))
        assert "镜像下载失败" in str(err.value)
        plan = {item["key"]: item for item in job.plan}
        assert plan["download"]["status"] == "failed"


class TestHardwarePassthrough:
    """向导里的硬件选项（ostype / cpu_type / balloon）要一路透传到建机配置。"""

    def test_job_public_exposes_hardware_fields(self):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image="local:import/a.qcow2",
            ostype="win11",
            cpu_type="kvm64",
            balloon=1024,
        )
        data = job.public()
        assert data["ostype"] == "win11"
        assert data["cpu_type"] == "kvm64"
        assert data["balloon"] == 1024
        default = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        assert default.public()["ostype"] == "l26"
        assert default.public()["cpu_type"] == "host"
        assert default.public()["balloon"] is None

    def test_build_config_carries_hardware_fields(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image="local:import/a.qcow2",
            ostype="win11",
            cpu_type="kvm64",
            balloon=1024,
        )
        job.vmid = 123
        captured = {}

        async def fake_ensure_image(job, client):
            return job.image

        async def fake_pubkey(owner):
            return ""

        async def fake_allocate(*a, **k):
            return []

        async def noop(*a, **k):
            return None

        class Client:
            async def qemu_create(self, node, config):
                captured["config"] = config
                raise ProxmoxError("stop here", 500)

        monkeypatch.setattr(templatebuild, "_ensure_image", fake_ensure_image)
        monkeypatch.setattr(templatebuild.panelkey, "public_key", fake_pubkey)
        monkeypatch.setattr(templatebuild.ippool, "allocate", fake_allocate)
        monkeypatch.setattr(templatebuild.ippool, "release_guest", noop)
        monkeypatch.setattr(templatebuild.guest_ops, "record", noop)
        monkeypatch.setattr(templatebuild.defaults, "effective_dns", fake_pubkey)

        with pytest.raises(templatebuild.TemplateBuildError, match="创建虚拟机失败"):
            asyncio.run(templatebuild._execute(job, Client()))
        cfg = captured["config"]
        assert cfg["ostype"] == "win11"
        assert cfg["cpu"] == "kvm64"
        assert cfg["balloon"] == 1024
        # 给 cloud-init 云用户一个口令，避免镜像默认账号 locked 时 SSH 公钥被拒
        assert cfg.get("cipassword")


class TestVmidAllocation:
    """制作模板时 VMID 撞号的回归用例。"""

    @staticmethod
    def _job(**kwargs):
        return templatebuild.TemplateBuildJob(
            owner="u",
            connection="c",
            node="pve1",
            name="t",
            storage="local",
            image="local:import/a.qcow2",
            **kwargs,
        )

    class Client:
        def __init__(self, resources, next_id):
            self._resources = resources
            self._next_id = next_id

        async def cluster_resources(self):
            return self._resources

        async def nextid(self):
            return self._next_id

    def test_auto_suggestion_skips_occupied_ids(self):
        job = self._job()
        job.vmid = 107
        job.vmid_auto = True
        vmid = asyncio.run(
            templatebuild._allocate_vmid(
                job, self.Client([{"vmid": 107}, {"vmid": 108}], 107)
            )
        )
        assert vmid == 109

    def test_explicit_occupied_vmid_rejected_before_create(self):
        job = self._job()
        job.vmid = 107
        job.vmid_auto = False
        with pytest.raises(templatebuild.TemplateBuildError, match="已被占用"):
            asyncio.run(
                templatebuild._allocate_vmid(job, self.Client([{"vmid": 107}], 108))
            )

    def test_running_job_vmid_treated_as_occupied(self):
        other = self._job()
        other.vmid = 107
        other.status = "running"
        templatebuild._JOBS[other.id] = other
        job = self._job()
        job.vmid = 107
        job.vmid_auto = True
        vmid = asyncio.run(
            templatebuild._allocate_vmid(job, self.Client([], 107))
        )
        assert vmid == 108

    def test_execute_reallocates_when_create_reports_existing_vm(self, monkeypatch):
        job = self._job()
        job.vmid = 107
        job.vmid_auto = True
        job.disk_size = 0
        vmids: list = []
        resource_calls = {"n": 0}

        class Client:
            async def cluster_resources(self):
                resource_calls["n"] += 1
                return [] if resource_calls["n"] == 1 else [{"vmid": 107}]

            async def nextid(self):
                return 108

            async def qemu_create(self, node, config):
                vmids.append(int(config["vmid"]))
                if len(vmids) == 1:
                    raise ProxmoxError("VM 107 already exists on node 'pve'", 500)
                return "UPID:pve1:0001:0001:0001:qmcreate:108:root@pam:"

        async def fake_ensure_image(job, client):
            return job.image

        async def fake_pubkey(*a, **k):
            return ""

        async def fake_allocate(*a, **k):
            return []

        async def noop(*a, **k):
            return None

        async def fake_wait(*a, **k):
            raise templatebuild.TemplateBuildError("stop here")

        monkeypatch.setattr(templatebuild, "_ensure_image", fake_ensure_image)
        monkeypatch.setattr(templatebuild, "_wait_task", fake_wait)
        monkeypatch.setattr(templatebuild.panelkey, "public_key", fake_pubkey)
        monkeypatch.setattr(templatebuild.ippool, "allocate", fake_allocate)
        monkeypatch.setattr(templatebuild.ippool, "release_guest", noop)
        monkeypatch.setattr(templatebuild.guest_ops, "record", noop)
        monkeypatch.setattr(templatebuild.guest_ops, "clear", noop)
        monkeypatch.setattr(templatebuild.defaults, "effective_dns", noop)

        with pytest.raises(templatebuild.TemplateBuildError, match="stop here"):
            asyncio.run(templatebuild._execute(job, Client()))
        assert vmids == [107, 108]
        assert job.vmid == 108
        assert job.vmid_claimed is True

    def test_execute_rejects_explicit_vmid_conflict_up_front(self, monkeypatch):
        job = self._job()
        job.vmid = 107
        job.vmid_auto = False

        class Client:
            async def cluster_resources(self):
                return [{"vmid": 107}]

            async def nextid(self):
                return 108

            async def qemu_create(self, node, config):  # pragma: no cover - 不应走到建机
                raise AssertionError("conflict must be rejected before create")

        with pytest.raises(templatebuild.TemplateBuildError, match="已被占用"):
            asyncio.run(templatebuild._execute(job, Client()))
        assert job.vmid_claimed is False
        plan = {item["key"]: item for item in job.plan}
        assert plan["create"]["status"] == "failed"
        assert "已被占用" in plan["create"]["detail"]


class TestRunBuildFailure:
    def test_failure_records_step_and_detail(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="c",
            node="pve1",
            name="t",
            storage="local",
            image="local:import/a.qcow2",
        )
        job.stage = "启动虚拟机"
        templatebuild._JOBS[job.id] = job

        async def boom(job, client):
            raise templatebuild.TemplateBuildError("启动虚拟机失败：boom")

        released = []

        async def fake_release(connection, node, vmid):
            released.append((connection, node, vmid))

        async def noop(*a, **k):
            return None

        monkeypatch.setattr(templatebuild, "_execute", boom)
        monkeypatch.setattr(templatebuild, "client_for_connection", lambda c: object())
        monkeypatch.setattr(templatebuild.guest_ops, "clear", noop)
        monkeypatch.setattr(templatebuild.security, "audit_system", noop)
        monkeypatch.setattr(templatebuild, "_drop_ssh_rows", noop)
        monkeypatch.setattr(templatebuild.ippool, "release_guest", fake_release)

        asyncio.run(templatebuild._run_build(job))
        assert job.status == "failed"
        assert "boom" in job.detail
        assert job.steps and job.steps[-1]["ok"] is False
        assert "boom" in job.steps[-1]["detail"]
        assert job.finished > 0
        plan = {item["key"]: item for item in job.plan}
        assert plan["start"]["status"] == "failed"
        assert "boom" in plan["start"]["detail"]

    def test_unrelated_exception_is_captured(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="c",
            node="pve1",
            name="t",
            storage="local",
            image="local:import/a.qcow2",
        )

        async def boom(job, client):
            raise ProxmoxError("pve said no", 500)

        async def noop(*a, **k):
            return None

        monkeypatch.setattr(templatebuild, "_execute", boom)
        monkeypatch.setattr(templatebuild, "client_for_connection", lambda c: object())
        monkeypatch.setattr(templatebuild.guest_ops, "clear", noop)
        monkeypatch.setattr(templatebuild.security, "audit_system", noop)
        monkeypatch.setattr(templatebuild, "_drop_ssh_rows", noop)

        asyncio.run(templatebuild._run_build(job))
        assert job.status == "failed"
        assert "pve said no" in job.detail
        plan = {item["key"]: item for item in job.plan}
        assert [i["key"] for i in job.plan][0] == "image"
        assert plan["image"]["status"] == "failed"
        assert "pve said no" in plan["image"]["detail"]


class TestWaitReady:
    """镜像走 DHCP（cloud-init 网络被禁用）时，必须以 QGA 自报地址为准。"""

    def test_qga_reported_ip_overrides_static(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.vmid = 122
        job.ip = "172.16.149.103"
        lease = {"node": "pve1", "vmid": 122, "guest_type": "qemu", "os_type": "linux"}

        class Client:
            async def qemu_agent_ping(self, node, vmid):
                return {"pong": 1}

            async def qemu_agent_network(self, node, vmid):
                return [
                    {"name": "lo", "ip-addresses": [{"ip-address": "127.0.0.1"}]},
                    {"name": "eth0", "ip-addresses": [{"ip-address": "172.16.149.38"}]},
                ]

        async def fake_guest_text(lease, command, *, timeout=0):
            return "ok"

        monkeypatch.setattr(templatebuild.aivm, "_guest_text", fake_guest_text)
        ip = asyncio.run(templatebuild._wait_ready(job, Client(), lease))
        assert ip == "172.16.149.38"
        assert job.ip == "172.16.149.38"

    def test_selinux_blocked_waits_for_ssh_on_actual_ip(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.vmid = 122
        job.ci_user = "opencloudos"
        job.ip = "172.16.149.103"
        lease = {"node": "pve1", "vmid": 122, "guest_type": "qemu", "os_type": "linux"}
        probes = []

        class Client:
            async def qemu_agent_ping(self, node, vmid):
                return {"pong": 1}

            async def qemu_agent_network(self, node, vmid):
                return [
                    {"name": "eth0", "ip-addresses": [{"ip-address": "172.16.149.38"}]}
                ]

        async def fake_guest_text(lease, command, *, timeout=0):
            return "denied"

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            probes.append(row["host"])
            return True, ""

        monkeypatch.setattr(templatebuild.aivm, "_guest_text", fake_guest_text)
        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        ip = asyncio.run(templatebuild._wait_ready(job, Client(), lease))
        assert ip == "172.16.149.38"
        assert probes and set(probes) == {"172.16.149.38"}


class TestCleanupGuest:
    def test_disables_cloud_init_network_override(self, monkeypatch):
        """镜像自带 99-disable-network-config.cfg 会吞掉克隆时的静态地址，转模板前要停用。"""
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.vmid = 122
        commands = []

        async def fake_exec(lease, argv, *, timeout=0):
            commands.append(argv[-1])
            return {"exitcode": 0, "out": "", "err": ""}

        monkeypatch.setattr(templatebuild.aivm, "_agent_exec", fake_exec)
        ok = asyncio.run(templatebuild._cleanup_guest({}, job, object()))
        assert ok is True
        assert any(
            "cloud.cfg.d" in cmd and "config:[[:space:]]*" in cmd and "disabled" in cmd
            for cmd in commands
        )
        assert any("pvecenter-bak" in cmd for cmd in commands)


class TestInstallAgentViaSsh:
    def test_doas_fallback_and_alpine_qemu_ga_daemon(self, monkeypatch):
        """Alpine 没有 sudo：回退 doas；qemu-guest-agent 无 OpenRC 脚本，需直接拉起 qemu-ga。"""
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.ci_user = "alpine"
        calls = []

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            calls.append(command)
            if command.startswith("sudo "):
                return False, "sh: sudo: not found"
            return True, "installed"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        ok, note = asyncio.run(
            templatebuild._install_agent_via_ssh(job, object(), "172.16.149.107")
        )
        assert ok is True
        assert len(calls) == 2
        assert calls[1].startswith("doas -n sh -c ")
        assert "qemu-ga" in calls[1] and "$ga\" -d" in calls[1]

    def test_alpine_writes_resolv_and_falls_back_to_aliyun(self, monkeypatch):
        """Alpine 的 ifupdown-ng 不生成 resolv.conf，apk 会报 DNS transient error；
        脚本要先按 cloud-init 下发的 DNS 写 resolv.conf，并把 dl-cdn 切阿里云重试。"""
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.ci_user = "alpine"
        captured = {}

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            captured["command"] = command
            return True, "installed"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        ok, _ = asyncio.run(
            templatebuild._install_agent_via_ssh(job, object(), "172.16.149.103")
        )
        assert ok is True
        cmd = captured["command"]
        assert "ensure_resolv()" in cmd
        assert "dns-nameservers" in cmd
        assert "/etc/resolv.conf" in cmd
        assert "mirrors.aliyun.com" in cmd
        assert "dl-cdn.alpinelinux.org" in cmd
        assert "apk add failed:" in cmd

    def test_sudo_failure_in_install_does_not_fall_back(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.ci_user = "ubuntu"
        calls = []

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            calls.append(command)
            return False, "apk add failed: temporary failure"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        ok, note = asyncio.run(
            templatebuild._install_agent_via_ssh(job, object(), "172.16.149.107")
        )
        assert ok is False
        assert len(calls) == 1
        assert "apk add failed" in note

    def test_verify_init_accepts_openrc_started(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.vmid = 126
        replies = {
            "sshd -T": "permitrootlogin yes\npasswordauthentication yes\n",
            "passwd -S root": "root P 2026-11-05 0 99999 7 -1",
            "ssh": "status: started",
            "test -f": "yes",
            "systemctl cat": "",
        }

        class Client:
            async def qemu_config(self, node, vmid):
                return {"ciuser": "root", "cipassword": "x"}

        async def fake_exec(lease, argv, *, timeout=0):
            cmd = argv[-1]
            for key, value in replies.items():
                if key in cmd:
                    return {"exitcode": 0, "out": value, "err": ""}
            return {"exitcode": 0, "out": "", "err": ""}

        monkeypatch.setattr(templatebuild.aivm, "_agent_exec", fake_exec)
        asyncio.run(templatebuild._verify_init({}, Client(), job))
        assert job.status != "failed"
        assert any(s.get("step") == "核验初始化结果" for s in job.steps)
    """首启时 cloud-init 还在跑 apt：安装脚本必须先等它结束并带锁重试。"""

    def test_script_waits_for_cloud_init_and_uses_dpkg_lock_timeout(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.vmid = 122
        job.ci_user = "ubuntu"
        captured = {}

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            captured["command"] = command
            captured["timeout"] = timeout
            return True, "installed"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        ok, note = asyncio.run(
            templatebuild._install_agent_via_ssh(job, object(), "172.16.149.107")
        )
        assert ok is True
        assert note == "installed"
        # 首启竞态修复：等 cloud-init 结束、带锁等待、失败可重试
        assert "cloud-init status --wait" in captured["command"]
        assert "-o DPkg::Lock::Timeout=180" in captured["command"]
        assert "apt_run update -qq" in captured["command"]
        assert "apt_run install -y -qq qemu-guest-agent" in captured["command"]
        assert captured["timeout"] >= 600

    def test_failure_returns_diagnostic_output(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.ci_user = "ubuntu"

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            return False, "E: Unable to locate package qemu-guest-agent"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        ok, note = asyncio.run(
            templatebuild._install_agent_via_ssh(job, object(), "172.16.149.107")
        )
        assert ok is False
        assert "Unable to locate package" in note


# ---------------------------------------------------------------- API route
from fastapi.testclient import TestClient  # noqa: E402

from test_api_routes import ADMIN, api, auth_headers, user_with_permissions  # noqa: E402,F401


def _submit(api: TestClient, headers: dict, **extra) -> dict:
    body = {
        "node": "pve1",
        "name": "t-auto",
        "storage": "local",
        "image": "local:iso/ubuntu-24.04-cloudimg-amd64.img",
        "disk_size": 20,
        "cores": 2,
        "memory": 2048,
        **extra,
    }
    return api.post("/api/templates/auto-build", json=body, headers=headers)


class TestAutoBuildApi:
    def test_requires_image_or_url(self, api) -> None:
        admin = auth_headers(api)
        resp = _submit(api, admin, image="", url="")
        assert resp.status_code == 400
        assert "镜像" in resp.json()["detail"]

    def test_url_requires_storage_manage(self, api) -> None:
        """模板管理只能提交已有镜像；要 URL 下载还得有 storage.manage。"""
        headers = user_with_permissions(api, ["template.view", "template.manage"], "tb1")
        resp = _submit(api, headers, image="", url="https://x/debian-12.qcow2")
        assert resp.status_code == 403

    def test_unknown_image_volume_denied_for_regular_user(self, api) -> None:
        headers = user_with_permissions(api, ["template.view", "template.manage"], "tb2")
        resp = _submit(api, headers, image="local:import/does-not-exist.qcow2")
        assert resp.status_code in (403, 404)

    def test_vmid_auto_flag_reaches_job(self, api) -> None:
        """向导预填的建议号要带 vmid_auto，后端才会在号被占用时自动换号。"""
        admin = auth_headers(api)
        from app import templatebuild as tb
        orig = tb._run_build

        async def fake_run(job):
            job.status = "failed"
        tb._run_build = fake_run
        try:
            resp = _submit(api, admin, vmid=107, vmid_auto=True)
            assert resp.status_code == 200, resp.text
            job = tb.get_job(resp.json()["job"]["id"])
            assert job is not None and job.vmid_auto is True
        finally:
            tb._run_build = orig
            tb._JOBS.clear()

    def test_admin_submits_job_and_sees_once_password(self, api) -> None:
        admin = auth_headers(api)
        # 不真的执行流水线：只验证路由提交与作业列表/详情契约
        from app import templatebuild as tb
        orig = tb._run_build

        async def fake_run(job):
            job.status = "failed"
            job.detail = "stub"
            job.finished = job.created + 1
        tb._run_build = fake_run
        try:
            resp = _submit(api, admin)
            assert resp.status_code == 200, resp.text
            job = resp.json()["job"]
            job_id = job["id"]
            assert job["node"] == "pve1"
            listed = api.get("/api/templates/auto-build-jobs", headers=admin)
            assert listed.status_code == 200
            assert any(j["id"] == job_id for j in listed.json()["jobs"])
            detail = api.get(f"/api/templates/auto-build-jobs/{job_id}", headers=admin)
            assert detail.status_code == 200
            data = detail.json()["job"]
            assert data["status"] == "failed"
            assert "root_password" not in data
            missing = api.get("/api/templates/auto-build-jobs/nope", headers=admin)
            assert missing.status_code == 404
        finally:
            tb._run_build = orig
            tb._JOBS.clear()


class TestInstallAgentRegression:
    """临时日志文件必须每次新建，不能用固定路径。

    Ubuntu 镜像默认 ``fs.protected_regular=2``：上一次尝试（另一个用户）在 /tmp
    留下的同名文件，root 也无法再写入，错误还会被当成 apt 锁权限问题。
    """

    def test_log_file_is_per_attempt_mktemp(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.vmid = 122
        job.ci_user = "ubuntu"
        captured = {}

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            captured["command"] = command
            return True, "installed"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        ok, _ = asyncio.run(
            templatebuild._install_agent_via_ssh(job, object(), "172.16.149.107")
        )
        assert ok is True
        assert "mktemp /tmp/pvecenter-agent-install." in captured["command"]
        assert "/tmp/pvecenter-agent-install.log" not in captured["command"]

    def test_apt_install_failure_reports_tail(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.ci_user = "ubuntu"
        captured = {}

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            captured["command"] = command
            return True, "installed"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        asyncio.run(templatebuild._install_agent_via_ssh(job, object(), "172.16.149.107"))
        # install 失败也要把日志尾巴打出来，不能只静默回 >/dev/null
        assert "apt-get install failed:" in captured["command"]
        assert 'tail -n 20 "$log"' in captured["command"]

    def test_sudo_failure_does_not_rerun_as_plain_user(self, monkeypatch):
        """sudo -n 已经以 root 跑过却失败：别再换普通用户重跑（只会拉长等待并
        留下误导性的 Permission denied 日志）。"""
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.ci_user = "ubuntu"
        calls = []

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            calls.append(command)
            return False, "E: Unable to locate package qemu-guest-agent"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        ok, note = asyncio.run(
            templatebuild._install_agent_via_ssh(job, object(), "172.16.149.107")
        )
        assert ok is False
        assert len(calls) == 1
        assert "Unable to locate package" in note

    def test_sudo_unavailable_still_falls_back_to_plain(self, monkeypatch):
        """sudo 本身不可用（报 sudo: ...）时才回退到普通用户执行。"""
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.ci_user = "ubuntu"
        calls = []

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            calls.append(command)
            if command.startswith("sudo"):
                return False, "sudo: a password is required"
            return True, "installed"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        ok, note = asyncio.run(
            templatebuild._install_agent_via_ssh(job, object(), "172.16.149.107")
        )
        assert ok is True
        assert len(calls) == 2

    def test_debian_eol_falls_back_to_archive_mirror(self, monkeypatch):
        """Debian 11 已 EOL：原源 update 仍 Hit 但 install 包文件 404。

        脚本必须先按原源装，失败后自动切到 archive.debian.org 重试一次。
        """
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.ci_user = "debian"
        captured = {}

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            captured["command"] = command
            return True, "installed"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        asyncio.run(templatebuild._install_agent_via_ssh(job, object(), "172.16.149.107"))
        cmd = captured["command"]
        assert "switch_debian_archive()" in cmd
        assert "archive.debian.org/debian $codename main contrib non-free" in cmd
        assert "archive.debian.org/debian-security $codename-security main contrib non-free" in cmd
        assert "archive.debian.org/debian $codename-updates main contrib non-free" in cmd
        assert "archive.debian.org/debian-security $codename/updates main contrib non-free" in cmd
        assert "VERSION_ID:-}\" in 11|10|9|8)" in cmd
        assert "/etc/apt/sources.list.pvecenter.bak" in cmd
        assert "-o Acquire::Check-Valid-Until=false" in cmd
        assert "Dpkg::Options::=--force-confold" in cmd
        # 原源失败才切归档：switch 必须在第一次 install 失败之后
        assert cmd.index("switch_debian_archive || switch_ubuntu_old") > cmd.index(
            "apt_run install -y -qq"
        )

    def test_other_distros_have_mirror_fallbacks(self, monkeypatch):
        """其他发行版的同类隐患：EOL/停服源与缺包。"""
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.ci_user = "debian"
        captured = {}

        async def fake_private_key():
            return "KEY"

        async def fake_run(row, command, timeout=0):
            captured["command"] = command
            return True, "installed"

        monkeypatch.setattr(templatebuild.panelkey, "private_key", fake_private_key)
        monkeypatch.setattr(templatebuild.sshremote, "run_command", fake_run)
        asyncio.run(templatebuild._install_agent_via_ssh(job, object(), "172.16.149.107"))
        cmd = captured["command"]
        # Ubuntu EOL → old-releases
        assert "switch_ubuntu_old()" in cmd
        assert "old-releases.ubuntu.com" in cmd
        # CentOS 7 / Stream 8 / 9 / 10、Rocky、Alma → 阿里云镜像，绕开 CloudFront 403
        assert "mirrors.aliyun.com/centos-vault/7.9.2009" in cmd
        assert "mirrors.aliyun.com/centos-vault/8-stream" in cmd
        assert "mirrors.aliyun.com/centos-stream/${major}-stream" in cmd
        assert "mirrors.aliyun.com/rockylinux/$major" in cmd
        assert "mirrors.aliyun.com/almalinux/$major" in cmd
        assert "--disablerepo=" in cmd
        assert "--enablerepo=" in cmd
        assert "pvecenter-" in cmd
        # Alpine 补 community 仓库；Arch 用 pacman
        assert "/community" in cmd
        assert "pacman -S --noconfirm --needed qemu-guest-agent" in cmd
        assert "rc-update add qemu-guest-agent default" in cmd
        # 不再因为镜像没写 local 日志而静默 >/dev/null
        assert "package install failed:" in cmd


class TestNicRenameWorkaround:
    """Ubuntu 26.04 (resolute) 云镜像首启网卡改名竞态的规避（LP #2136392）。"""

    def test_detects_resolute_and_2604_images(self):
        def job_with(**kwargs):
            return templatebuild.TemplateBuildJob(
                owner="u", connection="c", node="pve1", name="t", storage="local", **kwargs
            )

        assert templatebuild._needs_nic_rename_workaround(
            job_with(
                image_url="https://cloud-images.ubuntu.com/resolute/current/resolute-server-cloudimg-amd64.img"
            )
        )
        assert templatebuild._needs_nic_rename_workaround(
            job_with(image="local:import/ubuntu-2604.qcow2")
        )
        assert not templatebuild._needs_nic_rename_workaround(
            job_with(image_url="https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img")
        )
        assert not templatebuild._needs_nic_rename_workaround(
            job_with(image="local:import/jammy-server-cloudimg-amd64.qcow2")
        )

    def test_format_network_spec_emits_link_down(self):
        spec = templatebuild.NetworkSpec(bridge="vmbr0", model="virtio", link_down=True)
        assert templatebuild.vmconfig.format_network_spec(spec).endswith(",link_down=1")
        assert "link_down" not in templatebuild.vmconfig.format_network_spec(
            templatebuild.NetworkSpec(bridge="vmbr0", model="virtio")
        )

    def test_build_config_sets_link_down_for_resolute(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image="local:import/resolute-server-cloudimg-amd64.qcow2",
        )
        job.vmid = 123
        captured = {}

        async def fake_ensure_image(job, client):
            return job.image

        async def fake_pubkey(*a, **k):
            return ""

        async def fake_allocate(*a, **k):
            return []

        async def noop(*a, **k):
            return None

        class Client:
            async def qemu_create(self, node, config):
                captured["config"] = config
                raise ProxmoxError("stop here", 500)

        monkeypatch.setattr(templatebuild, "_ensure_image", fake_ensure_image)
        monkeypatch.setattr(templatebuild.panelkey, "public_key", fake_pubkey)
        monkeypatch.setattr(templatebuild.ippool, "allocate", fake_allocate)
        monkeypatch.setattr(templatebuild.ippool, "release_guest", noop)
        monkeypatch.setattr(templatebuild.guest_ops, "record", noop)
        monkeypatch.setattr(templatebuild.defaults, "effective_dns", noop)

        with pytest.raises(templatebuild.TemplateBuildError, match="创建虚拟机失败"):
            asyncio.run(templatebuild._execute(job, Client()))
        cfg = captured["config"]
        assert "link_down=1" in cfg["net0"]
        assert "bridge=vmbr0" in cfg["net0"]
        assert job.nic_rename_guard is True

    def test_build_config_keeps_link_for_other_images(self, monkeypatch):
        job = templatebuild.TemplateBuildJob(
            owner="u",
            connection="",
            node="pve1",
            name="t",
            storage="local",
            image="local:import/noble-server-cloudimg-amd64.qcow2",
        )
        job.vmid = 123
        captured = {}

        async def fake_ensure_image(job, client):
            return job.image

        async def noop(*a, **k):
            return None

        class Client:
            async def qemu_create(self, node, config):
                captured["config"] = config
                raise ProxmoxError("stop here", 500)

        monkeypatch.setattr(templatebuild, "_ensure_image", fake_ensure_image)
        monkeypatch.setattr(templatebuild.panelkey, "public_key", noop)
        monkeypatch.setattr(templatebuild.ippool, "allocate", noop)
        monkeypatch.setattr(templatebuild.ippool, "release_guest", noop)
        monkeypatch.setattr(templatebuild.guest_ops, "record", noop)
        monkeypatch.setattr(templatebuild.defaults, "effective_dns", noop)

        with pytest.raises(templatebuild.TemplateBuildError, match="创建虚拟机失败"):
            asyncio.run(templatebuild._execute(job, Client()))
        assert "link_down" not in captured["config"]["net0"]
        assert job.nic_rename_guard is False

    def test_restore_nic_links_clears_only_linked_nics(self, monkeypatch):
        monkeypatch.setattr(templatebuild, "NIC_RENAME_GUARD_DELAY", 0.0)
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.vmid = 123
        changes = {}

        class Client:
            async def qemu_config(self, node, vmid):
                return {
                    "net0": "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr0,link_down=1",
                    "net1": "virtio=AA:BB:CC:DD:EE:02,bridge=vmbr1",
                }

            async def qemu_set_config(self, node, vmid, config):
                changes.update(config)

        asyncio.run(templatebuild._restore_nic_links(job, Client()))
        assert changes == {"net0": "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr0"}

    def test_restore_nic_links_noop_when_already_up(self, monkeypatch):
        monkeypatch.setattr(templatebuild, "NIC_RENAME_GUARD_DELAY", 0.0)
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.vmid = 123
        called = []

        class Client:
            async def qemu_config(self, node, vmid):
                return {"net0": "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr0"}

            async def qemu_set_config(self, node, vmid, config):  # pragma: no cover
                called.append(config)

        asyncio.run(templatebuild._restore_nic_links(job, Client()))
        assert called == []

    def test_wait_ready_releases_link_before_probing(self, monkeypatch):
        monkeypatch.setattr(templatebuild, "NIC_RENAME_GUARD_DELAY", 0.0)
        job = templatebuild.TemplateBuildJob(
            owner="u", connection="", node="pve1", name="t", storage="local"
        )
        job.vmid = 123
        job.ip = "172.16.149.103"
        job.nic_rename_guard = True
        lease = {"node": "pve1", "vmid": 123, "guest_type": "qemu", "os_type": "linux"}
        calls = []

        class Client:
            async def qemu_config(self, node, vmid):
                return {
                    "net0": "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr0,link_down=1"
                }

            async def qemu_set_config(self, node, vmid, config):
                calls.append(("set", dict(config)))

            async def qemu_agent_ping(self, node, vmid):
                calls.append(("ping", None))
                return {"pong": 1}

            async def qemu_agent_network(self, node, vmid):
                return [
                    {"name": "eth0", "ip-addresses": [{"ip-address": "172.16.149.103"}]}
                ]

        async def fake_guest_text(lease, command, *, timeout=0):
            return "ok"

        monkeypatch.setattr(templatebuild.aivm, "_guest_text", fake_guest_text)
        ip = asyncio.run(templatebuild._wait_ready(job, Client(), lease))
        assert ip == "172.16.149.103"
        assert calls[0] == (
            "set",
            {"net0": "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr0"},
        )
        assert calls[1] == ("ping", None)


class TestTemplateNicHardening:
    """模板封存时固化网卡名（net.ifnames=0），克隆体不再做首启断链保护。"""

    def test_detects_ubuntu26_images(self):
        assert templatebuild.needs_nic_rename_guard("Ubuntu26")
        assert templatebuild.needs_nic_rename_guard("ubuntu-26.04-template")
        assert templatebuild.needs_nic_rename_guard("", "resolute cloud image")
        # 24.04 / 普通名字不误伤
        assert not templatebuild.needs_nic_rename_guard("ubuntu2404")
        assert not templatebuild.needs_nic_rename_guard("Ubuntu24", "noble")
        assert not templatebuild.needs_nic_rename_guard(None, "")

    def test_clone_side_link_guard_removed(self):
        # 模板封存已写入 GRUB net.ifnames=0，克隆体首启无需再断链
        assert not hasattr(templatebuild, "arm_nic_link_guard")
        assert not hasattr(templatebuild, "schedule_nic_link_restore")
        assert not hasattr(templatebuild, "clear_nic_link_down")

    def test_cleanup_guest_writes_net_ifnames_for_guarded_template(self):
        executed = []

        async def fake_agent_exec(lease, cmd, timeout=60):
            executed.append(" ".join(cmd))
            return {"exitcode": 0, "out": "", "err": ""}

        class Client:
            async def qemu_set_config(self, node, vmid, data):
                return None

            async def qemu_cloudinit_regen(self, node, vmid):
                return None

        async def run(guard):
            executed.clear()
            job = templatebuild.TemplateBuildJob(
                owner="u", connection="", node="pve1", name="t", storage="local"
            )
            job.vmid = 123
            job.nic_rename_guard = guard
            fake_agent_exec_orig = templatebuild.aivm._agent_exec
            templatebuild.aivm._agent_exec = fake_agent_exec
            try:
                assert await templatebuild._cleanup_guest(
                    {"node": "pve1", "vmid": 123}, job, Client()
                )
            finally:
                templatebuild.aivm._agent_exec = fake_agent_exec_orig
            return list(executed)

        guarded = asyncio.run(run(True))
        assert any("net.ifnames=0" in cmd for cmd in guarded)
        assert any("systemd-networkd-wait-online.service" in cmd for cmd in guarded)
        plain = asyncio.run(run(False))
        assert not any("net.ifnames=0" in cmd for cmd in plain)
        # 与镜像无关：所有模板都要屏蔽等网络在线服务，否则 DHCP / 网络未就绪时开机卡住
        assert any("systemd-networkd-wait-online.service" in cmd for cmd in plain)
