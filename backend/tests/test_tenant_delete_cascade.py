"""删除租户的依赖检查与强制清理（F-5）。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import ownership  # noqa: E402
from test_api_routes import api, auth_headers  # noqa: E402,F401


def _setup(api, admin, tenant_id: str) -> None:
    assert api.post(
        "/api/tenants", json={"id": tenant_id, "name": tenant_id.upper()}, headers=admin
    ).status_code == 200
    assert api.post(
        "/api/user-groups",
        json={"tenant_id": tenant_id, "name": "ops"},
        headers=admin,
    ).status_code == 200
    assert api.post(
        "/api/roles",
        json={
            "id": f"{tenant_id}-role",
            "name": "ops",
            "permissions": ["vm.view"],
            "tenant_id": tenant_id,
        },
        headers=admin,
    ).status_code == 200
    assert api.put(
        "/api/node-scope",
        json={
            "node": "pve1",
            "subject_type": "tenant",
            "subject": tenant_id,
            "allowed": True,
        },
        headers=admin,
    ).status_code == 200


def test_delete_tenant_requires_force_when_dependencies_exist(api) -> None:
    admin = auth_headers(api)
    _setup(api, admin, "acme")

    blocked = api.delete("/api/tenants/acme", headers=admin)
    assert blocked.status_code == 400, blocked.text
    assert "配置" in blocked.text

    forced = api.delete("/api/tenants/acme?force=1", headers=admin)
    assert forced.status_code == 200, forced.text

    # 组与私有角色都被清掉
    groups = api.get("/api/user-groups", headers=admin)
    assert groups.status_code == 200
    assert all(item.get("tenant_id") != "acme" for item in groups.json())
    roles = api.get("/api/roles", headers=admin)
    assert all(item.get("id") != "acme-role" for item in roles.json())


def test_delete_tenant_invalidates_ownership_caches(api) -> None:
    """删租户要作废归属缓存，并让其它 worker 知道（代际号 +1）。

    漏掉这一步时，被删租户的成员在缓存 TTL 内仍会看到挂着旧租户分档的资源与
    额度读数；多 worker 部署下别的进程更是要等自然过期。
    """
    admin = auth_headers(api)
    created = api.post(
        "/api/tenants", json={"id": "acme", "name": "ACME"}, headers=admin
    )
    assert created.status_code == 200, created.text

    before = api.portal.call(ownership.generation)
    deleted = api.delete("/api/tenants/acme", headers=admin)
    assert deleted.status_code == 200, deleted.text
    after = api.portal.call(ownership.generation)

    assert after > before
