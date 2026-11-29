"""批量下发用户级额度（P2-3）。

「批量额度」与「额度模板应用」共用这一段：两处都要求逐条回报、跨租户按
「用户不存在」处理、部分失败不影响其余。抽出来是为了别让两条路径的租户边界
抄成两份 —— 那种重复迟早会在某次修复里只改一边。

调用方负责写审计：一次批量操作只产生**一条**汇总审计，这里不写。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from . import quota, security, store

logger = logging.getLogger(__name__)


async def apply_to_users(
    usernames: List[str],
    limits: Optional[Dict[str, Any]],
    user: Dict[str, Any],
) -> Dict[str, Any]:
    """把同一份额度应用到多个用户，逐条收集结果。

    ``limits=None`` = 清除这些用户的额度、回到继承（不是「显式不限」）。
    空白用户名直接跳过，不占一条失败记录 —— 它更像调用方的脏数据，而不是
    「这个用户没设成功」。
    """
    own_tenant = security.tenant_of(user)
    results: List[Dict[str, Any]] = []
    applied = 0

    for raw_name in usernames:
        username = str(raw_name or "").strip()
        if not username:
            continue
        try:
            target = await store.get_user(username)
            if not target:
                raise HTTPException(status_code=404, detail="用户不存在")
            if not security.is_admin(user):
                if security.tenant_of(target) != own_tenant:
                    # 跨租户不确认用户存在，与其它租户接口的 404 口径一致
                    raise HTTPException(status_code=404, detail="用户不存在")
                await security.ensure_can_manage_account(user, target)
            await quota.set_user_limits(
                username, limits, actor=str(user.get("username") or "")
            )
            results.append({"username": username, "ok": True})
            applied += 1
        except HTTPException as exc:
            results.append(
                {"username": username, "ok": False, "error": str(exc.detail)}
            )
        except Exception as exc:  # noqa: BLE001 - 单个失败不影响整批
            logger.warning("批量额度写入失败：%s", username, exc_info=True)
            results.append(
                {"username": username, "ok": False, "error": str(exc)}
            )

    return {"applied": applied, "results": results}
