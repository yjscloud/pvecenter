"""模板上下线（可见性）的单元测试。

重点不是 PVE 交互，而是三件容易做坏的事：

* 身份键：模板机按「连接 + 节点 + VMID」，vztmpl 文件按「连接 + volid」，
  共享存储的节点必须是通配；
* 默认请求不能改变响应形状，也不能把已下线项漏给普通用户；
* 管理员显式请求全量时才补 ``hidden`` 标记，并且权限不足要 403。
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

from fastapi import HTTPException  # noqa: E402

from app import schemas  # noqa: E402
from app import template_visibility as tv  # noqa: E402
from app import store  # noqa: E402
from app.routers import lxc as lxc_router  # noqa: E402
from app.routers import templates as templates_router  # noqa: E402
from app.routers import vms as vms_router  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


class TestNormalise:
    def test_qemu_requires_vmid(self) -> None:
        assert tv.normalise_entry({"guest_type": "qemu", "vmid": 0}) is None

    def test_qemu_identity_fields(self) -> None:
        entry = tv.normalise_entry(
            {
                "guest_type": "qemu",
                "connection_id": "conn-1",
                "node": "pve1",
                "vmid": 9000,
                "name": "ubuntu-24.04",
            }
        )
        assert entry is not None
        assert entry["vmid"] == 9000
        assert entry["node"] == "pve1"
        assert entry["hidden"] is True

    def test_shared_lxc_clears_node(self) -> None:
        entry = tv.normalise_entry(
            {
                "guest_type": "lxc",
                "connection_id": "conn-1",
                "node": "pve2",
                "volid": "cephfs:vztmpl/debian-12.tar.zst",
                "shared": True,
            }
        )
        assert entry is not None
        # 共享存储上同一个 volid 从哪个节点看都是同一份，节点必须清空
        assert entry["node"] == ""

    def test_local_lxc_keeps_node(self) -> None:
        entry = tv.normalise_entry(
            {
                "guest_type": "lxc",
                "connection_id": "conn-1",
                "node": "pve2",
                "volid": "local:vztmpl/debian-12.tar.zst",
                "shared": False,
            }
        )
        assert entry is not None
        assert entry["node"] == "pve2"


class TestHiddenIndex:
    def test_machine_identity_is_exact(self) -> None:
        index = tv.HiddenIndex()
        index.add_machine("conn-1", "pve1", 9000)
        assert index.machine_hidden("conn-1", "pve1", 9000)
        assert not index.machine_hidden("conn-1", "pve2", 9000)
        assert not index.machine_hidden("conn-2", "pve1", 9000)

    def test_shared_file_matches_any_node(self) -> None:
        index = tv.HiddenIndex()
        index.add_file("conn-1", "", "cephfs:vztmpl/debian-12.tar.zst")
        assert index.file_hidden(
            "conn-1", "pve1", "cephfs:vztmpl/debian-12.tar.zst"
        )
        assert index.file_hidden(
            "conn-1", "pve2", "cephfs:vztmpl/debian-12.tar.zst"
        )

    def test_local_file_is_node_scoped(self) -> None:
        index = tv.HiddenIndex()
        index.add_file("conn-1", "pve1", "local:vztmpl/debian-12.tar.zst")
        assert index.file_hidden("conn-1", "pve1", "local:vztmpl/debian-12.tar.zst")
        assert not index.file_hidden(
            "conn-1", "pve2", "local:vztmpl/debian-12.tar.zst"
        )

    def test_item_hidden_uses_vmid_first(self) -> None:
        index = tv.HiddenIndex()
        index.add_machine("conn-1", "pve1", 9000)
        assert index.item_hidden(
            {"connection_id": "conn-1", "node": "pve1", "vmid": 9000}
        )
        # 有 vmid 的条目不再按 volid 判定
        assert not index.item_hidden(
            {"connection_id": "conn-1", "node": "pve1", "volid": "local:x"}
        )


class TestApply:
    def test_default_hides_and_keeps_response_shape(self, monkeypatch) -> None:
        index = tv.HiddenIndex()
        index.add_machine("conn-1", "pve1", 9000)

        async def fake_load(*_args, **_kwargs):
            return index

        monkeypatch.setattr(tv, "load_index", fake_load)
        rows = [
            {"connection_id": "conn-1", "node": "pve1", "vmid": 9000, "name": "a"},
            {"connection_id": "conn-1", "node": "pve1", "vmid": 9001, "name": "b"},
        ]
        result = _run(tv.apply(rows, include_hidden=False))
        assert [row["vmid"] for row in result] == [9001]
        # 普通用户默认请求不应看到 hidden 字段，响应形状与升级前一致
        assert "hidden" not in result[0]

    def test_include_hidden_marks_every_row(self, monkeypatch) -> None:
        index = tv.HiddenIndex()
        index.add_machine("conn-1", "pve1", 9000)

        async def fake_load(*_args, **_kwargs):
            return index

        monkeypatch.setattr(tv, "load_index", fake_load)
        rows = [
            {"connection_id": "conn-1", "node": "pve1", "vmid": 9000, "name": "a"},
            {"connection_id": "conn-1", "node": "pve1", "vmid": 9001, "name": "b"},
        ]
        result = _run(tv.apply(rows, include_hidden=True))
        assert {row["vmid"]: row["hidden"] for row in result} == {
            9000: True,
            9001: False,
        }


class TestPermission:
    def test_normal_user_cannot_request_hidden(self) -> None:
        with pytest.raises(Exception) as exc:
            templates_router._check_include_hidden({"role": "operator"}, True)
        assert getattr(exc.value, "status_code", None) == 403

    def test_admin_can_request_hidden(self) -> None:
        assert templates_router._check_include_hidden({"role": "admin"}, True) is True

    def test_default_false_is_not_treated_as_request(self) -> None:
        # 单测直接调用路由函数时，默认值还是 FastAPI 的 Query 对象
        from fastapi import Query

        assert (
            templates_router._check_include_hidden({"role": "operator"}, Query(False))
            is False
        )


class TestWritePathGuard:
    """创建 / 克隆入口的兜底。

    列表里不显示还不够：模板 id 在请求体里是明文，普通用户绕过界面直接调接口
    同样不能拿已下线模板创建。这几处判断都在函数最前面，所以测试在任何 PVE
    调用之前就能拿到 403；管理员则连下线记录都不该查（短路，省一次库读）。
    """

    @staticmethod
    def _pin_connection(monkeypatch) -> None:
        # 三个路由各自持有 _op_connection 引用，逐个固定成 conn-1，
        # 免得在无库环境里走 get_active_connection_id 的同步读。
        for module in (templates_router, vms_router, lxc_router):
            monkeypatch.setattr(module, "_op_connection", lambda: "conn-1")

    def test_clone_rejects_hidden_source_for_normal_user(self, monkeypatch) -> None:
        async def noop(*_args, **_kwargs):
            return None

        async def hidden(**_kwargs):
            return True

        self._pin_connection(monkeypatch)
        monkeypatch.setattr(templates_router, "_bind_source_connection", noop)
        monkeypatch.setattr(tv, "is_hidden", hidden)

        payload = schemas.TemplateClone(
            source_node="pve1", source_vmid=9000, name="web-01"
        )
        with pytest.raises(HTTPException) as exc:
            _run(
                templates_router.clone_template(
                    payload, object(), {"role": "operator"}
                )
            )
        assert exc.value.status_code == 403
        assert exc.value.detail == "该模板已下线，暂不可用"

    def test_clone_admin_skips_visibility_lookup(self, monkeypatch) -> None:
        async def noop(*_args, **_kwargs):
            return None

        async def boom(**_kwargs):
            raise AssertionError("管理员不该查下线记录")

        class _Stop(Exception):
            pass

        async def stop(*_args, **_kwargs):
            raise _Stop

        self._pin_connection(monkeypatch)
        monkeypatch.setattr(templates_router, "_bind_source_connection", noop)
        monkeypatch.setattr(tv, "is_hidden", boom)
        monkeypatch.setattr(
            templates_router.guestguard, "require_guest_object_if_owned", stop
        )

        payload = schemas.TemplateClone(
            source_node="pve1", source_vmid=9000, name="web-01"
        )
        # 走到下一步（归属校验）说明可见性判断被管理员身份短路了
        with pytest.raises(_Stop):
            _run(
                templates_router.clone_template(payload, object(), {"role": "admin"})
            )

    def test_vm_create_rejects_hidden_source(self, monkeypatch) -> None:
        async def hidden(**_kwargs):
            return True

        self._pin_connection(monkeypatch)
        monkeypatch.setattr(tv, "is_hidden", hidden)

        payload = schemas.VmCreateRequest(
            node="pve1",
            name="web-01",
            clone_from={"node": "pve1", "vmid": 9000},
        )
        with pytest.raises(HTTPException) as exc:
            _run(
                vms_router._create_vm_core(
                    payload, object(), {"role": "operator"}, None
                )
            )
        assert exc.value.status_code == 403
        assert exc.value.detail == "该模板已下线，暂不可用"

    def test_lxc_create_rejects_hidden_template(self, monkeypatch) -> None:
        async def hidden(**_kwargs):
            return True

        self._pin_connection(monkeypatch)
        monkeypatch.setattr(tv, "is_hidden", hidden)

        payload = schemas.LxcCreateRequest(
            node="pve1",
            name="ct-01",
            ostemplate="local:vztmpl/debian-12.tar.zst",
            storage="local-lvm",
        )
        with pytest.raises(HTTPException) as exc:
            _run(
                lxc_router._create_lxc_core(
                    payload, object(), {"role": "operator"}, None
                )
            )
        assert exc.value.status_code == 403
        assert exc.value.detail == "该模板已下线，暂不可用"

    def test_lxc_create_admin_skips_visibility_lookup(self, monkeypatch) -> None:
        async def boom(**_kwargs):
            raise AssertionError("管理员不该查下线记录")

        class _Stop(Exception):
            pass

        async def stop(*_args, **_kwargs):
            raise _Stop

        self._pin_connection(monkeypatch)
        monkeypatch.setattr(tv, "is_hidden", boom)
        monkeypatch.setattr(lxc_router.quota, "enforce_ip_create", stop)

        payload = schemas.LxcCreateRequest(
            node="pve1",
            name="ct-01",
            ostemplate="local:vztmpl/debian-12.tar.zst",
            storage="local-lvm",
        )
        with pytest.raises(_Stop):
            _run(
                lxc_router._create_lxc_core(
                    payload, object(), {"role": "admin"}, None
                )
            )

    def test_lxc_template_list_rejects_include_hidden(self) -> None:
        with pytest.raises(HTTPException) as exc:
            _run(
                lxc_router.list_container_templates(
                    node="pve1",
                    include_hidden=True,
                    user={"role": "operator"},
                )
            )
        assert exc.value.status_code == 403


class TestPersistence:
    """真库往返：确认 init_db 会建表，上下线写入 / 删除都按身份键生效。"""

    def test_roundtrip(self, clean_mysql_db_full) -> None:
        async def scenario() -> None:
            await store.init_db()
            qemu = {
                "guest_type": "qemu",
                "connection_id": "conn-1",
                "node": "pve1",
                "vmid": 9000,
                "name": "ubuntu-24.04",
            }
            lxc = {
                "guest_type": "lxc",
                "connection_id": "conn-1",
                "node": "pve2",
                "volid": "local:vztmpl/debian-12.tar.zst",
                "name": "debian-12.tar.zst",
            }
            await tv.set_entries([qemu, lxc], reason="test", updated_by="admin")

            entries = await tv.list_entries()
            assert {entry["vmid"] for entry in entries} == {9000, 0}
            assert all(entry["hidden"] for entry in entries)

            index = await tv.load_index()
            assert index.machine_hidden("conn-1", "pve1", 9000)
            assert index.file_hidden(
                "conn-1", "pve2", "local:vztmpl/debian-12.tar.zst"
            )
            assert not index.file_hidden(
                "conn-1", "pve3", "local:vztmpl/debian-12.tar.zst"
            )

            # 上线 = 删除记录；表里只保留已下线条目
            await tv.set_entries(
                [{**qemu, "hidden": False}], updated_by="admin"
            )
            remaining = await tv.list_entries()
            assert len(remaining) == 1
            assert remaining[0]["volid"] == "local:vztmpl/debian-12.tar.zst"

        _run(scenario())
