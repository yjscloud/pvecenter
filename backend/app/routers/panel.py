"""面板级设置的接口。

包括维护模式与 IP 访问白名单 / 黑名单。

维护模式语义是「对外暂停服务」：

* 普通用户**登不进来**（登录 / 两步验证 / 续期一并拒绝）；
* 已登录的普通用户每个接口都会拿到 503 + ``X-Error-Code: maintenance``；
* 管理员完全不受影响 —— 维护期间正是要有人能进去把它关掉。

白名单语义是「只让跳板机 / 固定公网 IP 访问」：来源不在名单内的请求在最外层
被拒（HTTP 444 空响应并断开、WebSocket 直接关闭）。它只给超级管理员读写 ——
能改白名单的人等于能决定谁进得来，和「停服」属于同一档能力。

维护模式的查询接口不要求登录：登录页得先知道「现在是不是维护中、公告写了什么」，
否则只会给出一个「用户名或密码错误」的误导提示。白名单的状态接口不公开：
连白名单条目本身都不该让匿名访客看到。
"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import accesscontrol, maintenance, security
from ..schemas import PanelAllowlistIn

router = APIRouter(prefix="/api/panel", tags=["panel"])


class MaintenanceIn(BaseModel):
    """维护模式开关 + 公告正文（留空 = 用内置文案）。"""

    enabled: bool = False
    message: str = Field(default="", max_length=maintenance.MAX_MESSAGE)


def _current_ip(request: Request) -> str:
    raw = security.client_ip(request)
    return accesscontrol.normalize_ip(raw) or raw


@router.get("/maintenance")
async def get_maintenance() -> Dict[str, Any]:
    """公开：登录页 / 维护公告页读这里。"""
    data = await maintenance.state()
    return {
        "enabled": bool(data["enabled"]),
        # 回**原始**公告（可能是空串）：设置页要在同一个框里编辑它，回填默认文案
        # 等于把某一种语言的默认值固化成用户内容。展示方自己用内置文案兜底。
        "message": data["message"],
    }


@router.put("/maintenance")
async def save_maintenance(
    payload: MaintenanceIn,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_admin()),
) -> Dict[str, Any]:
    """管理员开关维护模式。

    面板级配置归 ``settings.manage`` 那条线，这里明确只给超级管理员：让「维护
    模式」成为区域管理员也能按的开关，等于给了他们一键停服的能力。
    """
    data = await maintenance.save(payload.model_dump())
    await security.audit(
        request,
        user,
        "panel.maintenance",
        "settings",
        "success",
        "维护模式：" + ("开启" if data["enabled"] else "关闭"),
    )
    return {"enabled": data["enabled"], "message": data["message"]}


# ------------------------------------------------------------ IP 白名单 / 黑名单
# 读写都只给超级管理员（require_admin），写入口另加二次确认 —— 改白名单 / 黑名单
# 等于决定谁进得来，和「停服」同一档能力，不该只凭一个在线会话就能完成。
# 读接口不回落到任何人都能看：名单条目本身（跳板机 IP / 办公网段 / 封禁名单）
# 就是一份内网拓扑线索。


@router.get("/allowlist")
async def get_allowlist(
    request: Request,
    user: Dict[str, Any] = Depends(security.require_admin()),
) -> Dict[str, Any]:
    """白名单 / 黑名单当前生效状态（超级管理员）。"""
    state = await accesscontrol.current_state(force=True)
    return accesscontrol.public_state(state, _current_ip(request))


@router.post("/allowlist/recent-denied/clear")
async def clear_recent_denied(
    request: Request,
    user: Dict[str, Any] = Depends(security.require_admin()),
) -> Dict[str, Any]:
    """清空「最近被拒绝的来源」列表（超级管理员）。只清内存里的排查记录。"""
    accesscontrol.clear_recent_denied()
    await security.audit(
        request,
        user,
        "panel.allowlist",
        "settings",
        "success",
        "IP 访问白名单 / 黑名单：清空最近被拒绝的来源记录",
    )
    state = await accesscontrol.current_state(force=True)
    return accesscontrol.public_state(state, _current_ip(request))


@router.put("/allowlist")
async def save_allowlist(
    payload: PanelAllowlistIn,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_admin()),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """保存白名单与黑名单（超级管理员 + 二次确认）。

    ``reset_to_env=true`` 删除在线配置、回落到配置文件 ``PANEL_ALLOW_CIDRS`` /
    ``PANEL_DENY_CIDRS``。其余情况下做两道校验：

    1. 条目必须都是合法的 IP / CIDR / IP 段（由 accesscontrol 校验，非法即 400，
       不会「保存成功但悄悄少几条」）；
    2. **保存后当前管理员自己必须仍能访问面板**（在回环、或白名单未启用且未
       命中黑名单、或命中白名单且不在黑名单内）—— 否则保存的那一刻就把自己
       锁在门外，而且界面上再也改不回来。错误信息里给出当前来源 IP，让管理员
       对照着改。
    """
    if payload.reset_to_env:
        state = await accesscontrol.clear()
        await security.audit(
            request,
            user,
            "panel.allowlist",
            "settings",
            "success",
            "IP 访问白名单 / 黑名单：恢复到配置文件（PANEL_ALLOW_CIDRS / PANEL_DENY_CIDRS）",
        )
        return accesscontrol.public_state(state, _current_ip(request))

    try:
        preview = accesscontrol.preview_state(
            payload.enabled, payload.entries, payload.deny_entries
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    current_ip = _current_ip(request)
    normalized = accesscontrol.normalize_ip(current_ip)
    # 只有能识别出来源 IP 时才做「别把自己锁在门外」的校验：常规部署总能拿到
    # IP，但测试 / unix socket 这类场景来源可能不是合法地址，误拒会让界面不可用。
    if normalized and not accesscontrol.allowed_in_state(normalized, preview):
        raise HTTPException(
            status_code=400,
            detail=(
                f"当前来源 IP（{normalized}）在新名单下无法访问面板（命中黑名单，"
                "或不在新白名单内），保存后你将无法再进入。请先把当前 IP 移出"
                "黑名单 / 加入白名单，或保持白名单总开关关闭。"
            ),
        )

    try:
        state = await accesscontrol.save(
            payload.enabled, payload.entries, payload.deny_entries
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await security.audit(
        request,
        user,
        "panel.allowlist",
        "settings",
        "success",
        {
            "enabled": bool(state.get("enabled")),
            "entries": list(state.get("entries") or []),
            "deny_entries": list(state.get("deny_entries") or []),
        },
    )
    return accesscontrol.public_state(state, current_ip)
