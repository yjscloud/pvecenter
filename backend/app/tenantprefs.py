"""租户级偏好（白名单键）。

不是所有平台配置都能按租户覆盖：凭据类（SMTP 口令、AI API Key、连接 Token）
必须留在平台侧，租户覆盖等于把平台密钥下放。这里只放两类**行为开关**：

* ``tenant.ai.enabled``          —— 该租户是否允许使用 AI 助手；
* ``tenant.notify.tenant_admins`` —— 告警邮件是否抄送本租户管理员。

存储复用 ``panel_scoped_settings``（scope_type='tenant'），读取走
``scopedsettings.get_scoped``；没有覆盖行时用默认值。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import scopedsettings, store

AI_ENABLED = "tenant.ai.enabled"
NOTIFY_TENANT_ADMINS = "tenant.notify.tenant_admins"

DEFAULTS: Dict[str, bool] = {
    AI_ENABLED: True,
    NOTIFY_TENANT_ADMINS: False,
}

_TRUE = {"1", "true", "yes", "on"}


def _bool(value: Optional[str], default: bool) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in _TRUE


async def get_flag(tenant_id: str, key: str) -> bool:
    tenant = str(tenant_id or "").strip().lower()
    if not tenant:
        return DEFAULTS.get(key, False)
    raw = await scopedsettings.get_scoped(scopedsettings.SCOPE_TENANT, tenant, key)
    return _bool(raw, DEFAULTS.get(key, False))


async def set_flag(
    tenant_id: str, key: str, value: bool, *, updated_by: str = ""
) -> None:
    if key not in DEFAULTS:
        raise ValueError(f"不支持按租户覆盖的配置：{key}")
    tenant = str(tenant_id or "").strip().lower()
    if not tenant:
        raise ValueError("租户不能为空")
    await scopedsettings.set_scoped(
        scopedsettings.SCOPE_TENANT,
        tenant,
        key,
        "1" if value else "0",
        updated_by=updated_by,
    )


async def snapshot(tenant_id: str) -> Dict[str, bool]:
    """给接口 / 前端用的友好字段名。"""
    return {
        "ai_enabled": await get_flag(tenant_id, AI_ENABLED),
        "notify_tenant_admins": await get_flag(tenant_id, NOTIFY_TENANT_ADMINS),
    }


async def _tenant_of(username: str) -> str:
    text = str(username or "").strip()
    if not text:
        return ""
    user = await store.get_user(text) or {}
    return str(user.get("tenant_id") or "").strip()


async def ai_enabled_for(username: str) -> bool:
    tenant = await _tenant_of(username)
    if not tenant:
        return True
    return await get_flag(tenant, AI_ENABLED)


async def notify_admins_for(username: str) -> bool:
    tenant = await _tenant_of(username)
    if not tenant:
        return False
    return await get_flag(tenant, NOTIFY_TENANT_ADMINS)


async def tenant_admin_emails(tenant_id: str) -> List[str]:
    """本租户管理员的邮箱（去重、跳过空值）。"""
    from . import security

    tenant = str(tenant_id or "").strip().lower()
    if not tenant:
        return []
    out: List[str] = []
    for member in await store.list_users(tenant_id=tenant):
        if str(member.get("role") or "") != security.TENANT_ADMIN_ROLE:
            continue
        if not member.get("enabled", True):
            continue
        email = str(member.get("email") or "").strip()
        if email and email not in out:
            out.append(email)
    return out
