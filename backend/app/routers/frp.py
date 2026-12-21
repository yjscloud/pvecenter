"""内网穿透（frp）接口。

按职责拆成「服务端（admin only）」+「规则（按用户归属）」+「进程控制（admin）」：
- 服务端：frps 地址 / token / 启停 / 安装 —— 属于基础设施，普通用户不应改动。
- 规则：每个人把自己的服务通过 frpc 暴露出去 —— 按 username 归属，admin 可看全部。
  这里的 ``username`` 是**规则的创建人**，不是目标机器的归属：规则是用户自己的
  对象（不是从某台客户机派生出来的），所以它不会随客户机改派而改主人。目标的
  合法性在写入时按**当时**的归属校验（见 :mod:`app.frpguard`），并把目标机器记进
  ``guest_ref``；之后每次读取都按**当前**归属复核，机器改派或收回就让规则失效
  （``stale``，不删、不再渲染，见 :func:`app.frp.annotate_rules`）。
  升级前建的规则没有 ``guest_ref``，用 ``POST /rules/relink`` 补齐。
- 合并渲染：``frpc`` 实际只用一份配置文件，所以运行前要把 server + 所有人
  的规则合并后渲染成 frpc.toml。普通用户也能拉这个合并视图，确认自己
  的规则是否出现在最终生效的列表里。
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from .. import frp, frpgateway, frpguard, frpmon, panel_url, security, store, tenants
from ..schemas import (
    FrpAutoEnrollIn,
    FrpGrantIn,
    FrpPanelSubnetIn,
    FrpPortRangeIn,
    FrpRuleBatchDeleteIn,
    FrpRuleEnabledIn,
    FrpRuleIn,
    FrpRuleUpdateIn,
)

router = APIRouter(prefix="/api/frp", tags=["frp"])


# ---------------------------------------------------------------------------
# 权限复用
# ---------------------------------------------------------------------------
# 服务端 / 启停 / 安装 走 settings.manage（admin 专享）；
# 规则增删改走 frp.manage（每个登录用户都能管自己的）；
# 状态、日志、合并视图走 frp.view。
_PERM_VIEW = "frp.view"
_PERM_MANAGE_RULE = "frp.manage"
_PERM_ADMIN = "settings.manage"


def _is_admin(user: Dict[str, Any]) -> bool:
    return bool(user.get("permissions") and (
        "*" in user["permissions"] or _PERM_ADMIN in user["permissions"]
    ))


def _visible_username(user: Dict[str, Any]) -> Optional[str]:
    """返回「只看自己」时的用户名；admin 返回 None 表示不限制。"""
    return None if _is_admin(user) else str(user.get("username") or "")


def _servers_for_user(
    servers: List[Dict[str, Any]], user: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """当前用户可用的服务端：管理员看全部，普通用户只看对其开放的节点。

    管理员仍能看到全部节点，因为「frps 服务端」页要能管理（包括授权）每一台；
    但节点是否对其开放只影响**规则与运行视图**，见 :func:`app.frp.server_allows`。
    """
    if _is_admin(user):
        return list(servers)
    username = str(user.get("username") or "")
    tenant_id = security.tenant_of(user)
    return [s for s in servers if frp.server_allows(s, username, tenant_id)]


def _usable_servers(
    servers: List[Dict[str, Any]], user: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """按节点授权过滤：用于「建规则能选哪台」。管理员也不自动例外。"""
    username = str(user.get("username") or "")
    tenant_id = security.tenant_of(user)
    return [s for s in servers if frp.server_allows(s, username, tenant_id)]


async def _tenant_of(username: str, user: Dict[str, Any]) -> str:
    """规则归属者的租户：本人直接用会话里的值，管理员代建时查一次账号。

    查不到账号（已被删除）时返回空串，而不是 ``security.tenant_of(None)`` 的
    default —— 后者会让一个不存在的用户名借默认租户白名单通过校验。
    """
    name = str(username or "")
    if not name:
        return ""
    if name == str(user.get("username") or ""):
        return security.tenant_of(user)
    found = await store.get_user(name)
    return security.tenant_of(found) if found else ""


# ---------------------------------------------------------------------------
# 内部：读写持久化的辅助
# ---------------------------------------------------------------------------
async def _load_servers() -> List[Dict[str, Any]]:
    return await frp.load_servers()


async def _load_rules() -> List[Dict[str, Any]]:
    return await frp.load_rules()


def _public_server(
    server: Dict[str, Any], with_access: bool = False
) -> Dict[str, Any]:
    """对前端只暴露地址 / 端口 / token 是否设置 —— token 不回显。

    地址对**所有能看 frp 的用户**可见（页面上只读展示，便于核对连的是哪台
    frps）；写入仍然只有管理员。明文 token 始终不下发，只给 ``token_set``。

    ``with_access`` 只在管理员视角附带开放名单（弹窗回填要用）；普通用户
    只会拿到开放状态，避免把同平台其他用户名 / 租户名透出去。
    """
    data: Dict[str, Any] = {
        "id": server.get("id", frp.DEFAULT_SERVER_ID),
        "name": frp.server_label(server),
        "server_addr": server.get("server_addr", ""),
        "server_port": server.get("server_port", 7000),
        "public_addr": str(server.get("public_addr") or ""),
        "subdomain_host": str(server.get("subdomain_host") or ""),
        "vhost_http_port": int(server.get("vhost_http_port") or 0),
        "vhost_https_port": int(server.get("vhost_https_port") or 0),
        "token_set": bool(server.get("token")),
        "open_to_all": bool(server.get("open_to_all", True)),
        # 添加日期：0 表示旧数据没有记录，前端显示“—”
        "created_at": int(server.get("created_at") or 0),
    }
    if with_access:
        data["allowed_users"] = list(server.get("allowed_users") or [])
        data["allowed_tenants"] = list(server.get("allowed_tenants") or [])
        # 网关只给管理员看：地址 / 是否接入 / metrics 是否暴露。令牌与证书
        # 永远不出现在任何接口响应里。
        data["gateway_url"] = str(server.get("gateway_url") or "")
        data["gateway_set"] = bool(server.get("gateway_token"))
        data["gateway_metrics"] = bool(server.get("gateway_metrics"))
        data["gateway_registered_at"] = int(server.get("gateway_registered_at") or 0)
    return data


def _public_server_row(
    server: Dict[str, Any],
    rules: List[Dict[str, Any]],
    username: Optional[str],
    *,
    with_access: bool = False,
    with_runtime: bool = False,
    with_logs: bool = False,
    port_range: Optional[Tuple[int, int]] = None,
) -> Dict[str, Any]:
    """服务端列表的一行：配置 + 运行状态 + 可见规则数。

    规则数按当前用户可见范围统计（普通用户只看自己的），避免把别人的隧道数量
    当成本页的读数。

    ``with_runtime`` 额外带上「这台现在怎么样」的读数（端口占用 / 进程运行时长 /
    今日被看护拉起几次 / 当前还没恢复的报错）。这些都要读 /proc 和日志文件，只在列表
    页开；创建 / 更新接口的响应只要配置本身，不必为一次弹窗去扫日志。

    ``with_logs`` 控制日志摘要：普通用户拿不到（日志里有连不上 frps 的真实原因
    和每次代理的起停顺序），与 ``/logs`` 的门保持一致。
    """
    sid = str(server.get("id") or frp.DEFAULT_SERVER_ID)
    scoped = frp.rules_for_server(rules, sid)
    # 「规则数」只统计由面板 frpc 接管的规则：仅登记规则只在监控页作为已登记
    # 标记，不出现在穿透规则列表里，也不应让这里的计数看起来比列表多。
    own = frp.takeover_rules(_scope_rules(scoped, username))
    row: Dict[str, Any] = {
        **_public_server(server, with_access=with_access),
        "running": frp.is_running(sid),
        "rule_count": len(own),
    }
    if not with_runtime:
        return row
    # 端口占用按「这台」算：不同 frps 的公网端口空间互相独立（与写入校验同口径）
    used = frpguard.used_remote_ports(frp.takeover_rules(scoped))
    row["used_ports"] = used
    if port_range is not None:
        row["port_min"], row["port_max"] = port_range
    row["uptime_seconds"] = frp.process_uptime(sid)
    if with_logs:
        row.update(frp.log_summary(sid))
    return row


def _server_map(servers: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(s.get("id") or ""): s for s in servers}


def _resolve_server_id(
    raw: Any, servers: List[Dict[str, Any]], fallback: str = ""
) -> str:
    """规则要落到哪台服务端。

    显式指定时必须是已有服务端（否则 404，别把规则塞给一个不存在的目标）；
    没指定时沿用旧值 / 落到第一台，兼容升级前不带 server_id 的调用方。
    """
    wanted = frp.normalise_server_id(raw)
    if wanted:
        if any(str(s.get("id")) == wanted for s in servers):
            return wanted
        raise HTTPException(status_code=404, detail="选择的服务端不存在")
    if fallback and any(str(s.get("id")) == fallback for s in servers):
        return fallback
    if servers:
        return str(servers[0].get("id"))
    return frp.DEFAULT_SERVER_ID


def _public_host(server: Dict[str, Any]) -> str:
    """用户实际访问穿透服务时用的地址。

    管理员单独填了「对外访问地址」就用它（frps 在 NAT 后面、或走域名时常见）；
    没填则回落到 frps 地址。空串 = 管理员还没配，界面要据此给出提示。
    """
    return str(server.get("public_addr") or server.get("server_addr") or "").strip()


def _public_url(
    rule: Dict[str, Any],
    server: Optional[Dict[str, Any]],
    domains: List[str],
) -> str:
    """HTTP / HTTPS 规则的完整公网地址；端口未配置或普通规则返回空串。"""
    mode = frp.normalise_rule_mode(rule.get("mode"))
    rtype = str(rule.get("type") or "tcp").strip().lower()
    if mode == "record" or rtype not in ("http", "https") or not domains or not server:
        return ""
    port = int(
        (server.get("vhost_http_port") if rtype == "http" else server.get("vhost_https_port"))
        or 0
    )
    if not port:
        return ""
    default_port = 80 if rtype == "http" else 443
    host = domains[0]
    if port == default_port:
        return f"{rtype}://{host}"
    return f"{rtype}://{host}:{port}"


def _record_domains(
    rule: Dict[str, Any], server: Optional[Dict[str, Any]]
) -> List[str]:
    """仅登记规则的展示域名：优先保留自定义域名，否则展开子域名。"""
    custom = frpguard.normalise_domains(rule.get("custom_domains"))
    if custom:
        return custom
    sub = frpguard.normalise_subdomain(rule.get("subdomain"))
    if not sub:
        return []
    host = frpguard.normalise_domain((server or {}).get("subdomain_host"))
    return [f"{sub}.{host}" if host else sub]


def _prepare_takeover_domains(
    *,
    custom_domains: Optional[List[str]],
    subdomain: Optional[str],
    rule_type: str,
    is_admin: bool,
    server: Optional[Dict[str, Any]],
    rules: List[Dict[str, Any]],
    server_id: str,
    exclude_id: str = "",
    old_rule: Optional[Dict[str, Any]] = None,
) -> Tuple[List[str], str]:
    """校验并返回接管规则要落库的 ``(custom_domains, subdomain)``。

    - 域名权限：普通用户只能填服务端 ``subdomain_host`` 下的子域名；自定义域名
      仅管理员可用（普通用户编辑管理员设了自定义域名的规则时，域名不变允许保存，
      改动则拒绝）。
    - 唯一性：同一服务端、同一代理类型下域名唯一（``(server, type, domain)``）；
      子域名先展开成 ``subdomain.subdomain_host`` 再比较，暂停的接管规则同样占着
      域名，仅登记规则不占。
    """
    rtype = str(rule_type or "tcp").strip().lower()
    if rtype not in ("http", "https"):
        return [], ""
    custom = frpguard.normalise_domains(custom_domains)
    sub = frpguard.normalise_subdomain(subdomain)
    if custom and sub:
        raise HTTPException(status_code=422, detail="子域名与自定义域名只能二选一")
    if not custom and not sub:
        raise HTTPException(status_code=422, detail="请填写子域名或自定义域名")

    if custom:
        if not is_admin:
            old_custom: List[str] = []
            if (
                old_rule
                and frp.normalise_rule_mode(old_rule.get("mode")) != "record"
                and str(old_rule.get("type") or "").strip().lower() in ("http", "https")
            ):
                old_custom = frpguard.normalise_domains(old_rule.get("custom_domains"))
            if custom != old_custom:
                raise HTTPException(
                    status_code=403,
                    detail="自定义域名仅管理员可用，普通用户只能填写服务端子域名下的子域名",
                )
    else:
        host = frpguard.normalise_domain((server or {}).get("subdomain_host"))
        if not host:
            raise HTTPException(
                status_code=400,
                detail="该服务端尚未配置子域名后缀（subdomain_host），无法创建 HTTP/HTTPS 子域名规则；请联系管理员在服务端配置中填写",
            )

    domains = list(custom)
    if sub:
        host = frpguard.normalise_domain((server or {}).get("subdomain_host")) or ""
        domains = [f"{sub}.{host}"] if host else []

    for other in rules:
        if exclude_id and str(other.get("id") or "") == exclude_id:
            continue
        if frp.normalise_rule_mode(other.get("mode")) == "record":
            continue
        other_type = str(other.get("type") or "tcp").strip().lower()
        if other_type != rtype:
            continue
        other_domains = frp.rule_domains(other, server)
        for domain in domains:
            if domain in other_domains:
                raise HTTPException(
                    status_code=409,
                    detail=f"域名 {domain} 已被占用，请换一个",
                )
    return custom, sub


def _public_rule(
    rule: Dict[str, Any],
    proxy_name: str = "",
    server: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    mode = frp.normalise_rule_mode(rule.get("mode"))
    rule_type = str(rule.get("type") or "tcp").strip().lower()
    custom_domains = frpguard.normalise_domains(rule.get("custom_domains"))
    subdomain = frpguard.normalise_subdomain(rule.get("subdomain"))
    if mode == "record":
        domains = _record_domains(rule, server)
        public_url = ""
    else:
        domains = frp.rule_domains(rule, server) if rule_type in ("http", "https") else []
        public_url = _public_url(rule, server, domains)
    return {
        "id": rule.get("id"),
        "username": rule.get("username", ""),
        "name": rule.get("name", ""),
        # 这条规则在 frpc 里的实际名字（「归属用户_规则名」，见 frp.proxy_names）。
        # 界面用它判断「已生效 / 未应用」：合并后的代理名与规则名不再相等，
        # 少了这个字段每条规则都会显示成「未应用」。
        "proxy_name": proxy_name or rule.get("name", ""),
        # takeover = 面板 frpc 接管（进入 frpc 配置）；record = 仅登记
        # （只用于和 frps 上的代理对照，不进 frpc 配置也不触发重载）。
        "mode": mode,
        # 仅登记规则保存的原始代理名（frps 上的实际名称）；接管规则为空串。
        "source_proxy": rule.get("source_proxy", "") if mode == "record" else "",
        "type": rule.get("type", "tcp"),
        "local_ip": rule.get("local_ip", "127.0.0.1") if mode != "record" else rule.get("local_ip", ""),
        "local_port": rule.get("local_port", 80) if mode != "record" else rule.get("local_port", 0),
        "remote_port": rule.get("remote_port", 10000) if mode != "record" else rule.get("remote_port", 0),
        # HTTP / HTTPS 规则使用域名路由；custom_domains 与 subdomain 二选一。
        "custom_domains": custom_domains,
        "subdomain": subdomain,
        # 实际占用的完整域名（subdomain 已展开为完整域名；TCP / 仅登记为空或记录值）。
        "domains": domains,
        # 完整的公网访问地址（http(s)://域名[:端口]）；端口未配置时为空串。
        "public_url": public_url,
        # 这条规则挂在哪台 frps 上：客户端页面按它显示服务端名称，新建 / 编辑
        # 时用它预选下拉项。
        "server_id": rule.get("server_id", frp.DEFAULT_SERVER_ID),
        "server_name": frp.server_label(server) if server else "",
        # 该服务端的对外访问地址（public_addr 回落 server_addr）。
        # 多服务端下每条规则的公网入口可能不同，所以按规则下发。
        "public_host": _public_host(server) if server else "",
        # 关联到哪台机器 + 是否因改派而失效（见 frp.annotate_rules）。
        # 失效只是「不参与 frpc 渲染」，规则本身还在，作者能看到原因。
        "guest_ref": rule.get("guest_ref", ""),
        "stale": bool(rule.get("stale")),
        # 失效来源：guest = 目标机器改派 / 无主；access = 所在节点未对作者开放。
        # 界面据此选不同的说明，不再去解析中文 stale_reason。
        "stale_kind": rule.get("stale_kind", ""),
        "stale_reason": rule.get("stale_reason", ""),
        # 目标机器现在归谁（空串 = 无主）：界面按语言自行组织原因文案
        "stale_owner": rule.get("stale_owner", ""),
        # 创建时间（Unix 秒；0 = 加这个字段之前建的旧规则，界面显示「—」）。
        # 只读字段：接口写入不接受它，改规则也不会动它（见 frp.normalise_rule）。
        "created_at": float(rule.get("created_at") or 0),
        # 用户是否启用这条规则（暂停 = False）。与 stale 正交：stale 是系统按
        # 归属 / 节点授权判定的，enabled 是用户自己的意图。存量规则没有这个
        # 字段，读出来按启用处理。
        "enabled": bool(rule.get("enabled", True)),
        # 暂停时间 / 操作者，仅暂停时有值（恢复时清空，历史留在审计里）。
        "paused_at": float(rule.get("paused_at") or 0),
        "paused_by": str(rule.get("paused_by") or ""),
    }


def _scope_rules(
    rules: List[Dict[str, Any]], username: Optional[str]
) -> List[Dict[str, Any]]:
    """按可见范围挑选原始规则：``username`` 为 None（admin）时不过滤。"""
    if username is None:
        return list(rules)
    return [r for r in rules if r.get("username") == username]


async def _visible_rules(
    rules: List[Dict[str, Any]],
    username: Optional[str],
    servers: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """按当前用户过滤规则：admin 见全部，普通用户只看到自己 username 的。

    过滤后再标注失效状态：普通用户因此能看到「我的这条为什么不通」，管理员
    也能一眼看出哪些规则因为机器改派而不再生效。
    """
    scoped = _scope_rules(rules, username)
    # 名字按**全部**规则算：只拿自己的那几条算，撞名兜底的序号可能和真正渲染
    # 出去的不一样（见 frp.proxy_names）
    names = frp.proxy_names(rules)
    by_id = _server_map(servers)
    return [
        _public_rule(
            r,
            names.get(str(r.get("id") or ""), ""),
            by_id.get(str(r.get("server_id") or "")),
        )
        for r in await frp.annotate_rules(scoped)
    ]


def _visible_logs(
    logs: List[str], rules: List[Dict[str, Any]], username: Optional[str]
) -> List[str]:
    """日志按归属过滤。

    frpc 会把每条代理的名字写进日志，直接透传等于把别人的规则名暴露给
    所有登录用户；非 admin 只保留不涉及他人规则的行。
    """
    if username is None:
        return logs
    others = {
        str(r.get("name"))
        for r in rules
        if r.get("name") and r.get("username") != username
    }
    if not others:
        return logs
    return [line for line in logs if not any(name in line for name in others)]


# ===========================================================================
# 服务端 —— 仅 admin（settings.manage）能读写；其他 frp.view 用户只读
# ===========================================================================
async def _status_payload(user: Dict[str, Any]) -> Dict[str, Any]:
    """全局运行状态 + 每台服务端一行。

    顶层字段保留旧口径（``running`` = 任意一台在跑、地址取第一台），让旧的
    页头 / 兼容调用方不至于读不到值；新界面读 ``servers`` 逐台展示。
    """
    await frp.migrate_legacy()
    servers = _servers_for_user(await _load_servers(), user)
    rules = await _load_rules()
    username = _visible_username(user)
    names = frp.proxy_names(rules)
    # 归属复核只做一次（每做一次都要读本地归属表），再按服务端分组
    annotated_all = await frp.annotate_rules(rules)
    rows: List[Dict[str, Any]] = []
    any_running = False
    total = 0
    for server in servers:
        scoped = _scope_rules(
            frp.rules_for_server(rules, str(server.get("id"))), username
        )
        annotated = _scope_rules(
            frp.rules_for_server(annotated_all, str(server.get("id"))), username
        )
        cfg = frp.effective_config(server, annotated, names=names)
        state = frp.status(cfg, str(server.get("id")))
        any_running = any_running or state["running"]
        total += state["proxy_count"]
        rows.append(
            {
                **state,
                "id": str(server.get("id")),
                "name": frp.server_label(server),
                "token_set": bool(server.get("token")),
                "rule_count": len(scoped),
            }
        )
    available = bool(frp.frpc_binary())
    first = servers[0] if servers else None
    return {
        "running": any_running,
        "available": available,
        "version": frp.frpc_version() if available else "",
        "proxy_count": total,
        "server_addr": (first or {}).get("server_addr", ""),
        "server_port": (first or {}).get("server_port", 7000),
        "auto_restart": await frp.auto_restart_enabled(),
        "servers": rows,
    }


@router.get("/servers")
async def list_servers(
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_VIEW)),
) -> Dict[str, Any]:
    """全部 frps 服务端（脱敏）+ 运行状态 + 可见规则数。

    地址 / 对外地址对**所有 frp.view 用户**可见：普通用户在「frps 服务端」
    页面只读展示同样的内容，方便核对规则连的是哪台机器。写入只有管理员。
    普通用户只拿到对其开放的节点；管理员拿到全部（含开放名单，供弹窗回填）。
    """
    await frp.migrate_legacy()
    servers = _servers_for_user(await _load_servers(), user)
    rules = await _load_rules()
    username = _visible_username(user)
    is_admin = _is_admin(user)
    visible = _servers_for_user(servers, user)
    # 端口占用按台算，但区间是全局一份：一次读出来，别每行都去读设置
    port_range = await frpguard.remote_port_range()
    users = (
        sorted(
            str(item.get("username") or "")
            for item in await store.list_users()
            if str(item.get("username") or "")
        )
        if is_admin
        else []
    )
    # 授权弹窗的候选租户：与用户名一样只给管理员。停用的租户成员根本登不进来，
    # 把它们列出来只会让人以为「选了就能用」。默认租户在前（后端已排序）。
    tenant_rows = (
        [
            {"id": str(item.get("id") or ""), "name": str(item.get("name") or item.get("id") or "")}
            for item in await tenants.list_tenants(include_disabled=False)
        ]
        if is_admin
        else []
    )
    return {
        "servers": [
            _public_server_row(
                s,
                rules,
                username,
                with_access=is_admin,
                # 列表页才需要「这台现在怎么样」：端口占用 / 运行时长 / 今日重启
                with_runtime=True,
                # 日志摘要与 /logs 同一道门：普通用户看不到
                with_logs=is_admin,
                port_range=port_range,
            )
            for s in visible
        ],
        "is_admin": is_admin,
        # 授权弹窗的候选用户 / 租户：仅管理员需要，非管理员留空数组
        "users": users,
        "tenants": tenant_rows,
        "available": bool(frp.frpc_binary()),
        "version": frp.frpc_version(),
    }


def _check_server_domain_fields(
    payload: Dict[str, Any], cleaned: Dict[str, Any]
) -> None:
    """校验服务端 HTTP/HTTPS 虚拟主机字段的格式（空值表示未配置）。"""
    if "subdomain_host" in payload:
        raw = str(payload.get("subdomain_host") or "").strip()
        if raw and not cleaned.get("subdomain_host"):
            raise HTTPException(
                status_code=400,
                detail="子域名后缀格式不对：只填域名（例如 frp.example.com），不要带协议、端口、路径或通配符",
            )
    for key, label in (
        ("vhost_http_port", "HTTP"),
        ("vhost_https_port", "HTTPS"),
    ):
        if key not in payload:
            continue
        raw = payload.get(key)
        if raw in (None, ""):
            continue
        try:
            port = int(raw)
        except (TypeError, ValueError):
            port = -1
        if not 0 <= port <= 65535:
            raise HTTPException(
                status_code=400,
                detail=f"{label} 访问端口必须是 0–65535 之间的数字（0 表示未启用）",
            )


@router.post("/servers")
async def create_server(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """新增一台 frps 服务端（admin only）。"""
    raw = {key: value for key, value in payload.items() if key != "id"}
    cleaned = frp.normalise_server(raw, fallback_id="")
    _check_server_domain_fields(payload, cleaned)
    # 添加时间由服务端写：不信任请求里的创稿时间，改配置时也不会被刷新
    cleaned["created_at"] = int(time.time())
    if not cleaned.get("server_addr"):
        raise HTTPException(status_code=400, detail="请填写 frps 服务端地址")
    if str(payload.get("public_addr") or "").strip() and not cleaned.get("public_addr"):
        raise HTTPException(
            status_code=400,
            detail="对外访问地址格式不对：只填域名或 IP，不要带路径、空格或逗号",
        )
    servers = await _load_servers()
    if any(s["server_addr"] == cleaned["server_addr"] and s["server_port"] == cleaned["server_port"] for s in servers):
        raise HTTPException(status_code=400, detail="相同地址与端口的服务端已存在")
    servers.append(cleaned)
    await frp.save_servers(servers)
    await security.audit(
        request, user, "frp.server.create", f"frp/server/{cleaned['id']}",
        "success", f"name={frp.server_label(cleaned)} addr={cleaned['server_addr']}:{cleaned['server_port']}",
    )
    return _public_server_row(cleaned, await _load_rules(), None)


@router.put("/servers/{server_id}")
async def update_server(
    server_id: str,
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """修改一台 frps 服务端（admin only）。"""
    servers = await _load_servers()
    index = next(
        (i for i, s in enumerate(servers) if str(s.get("id")) == frp.normalise_server_id(server_id)),
        None,
    )
    if index is None:
        raise HTTPException(status_code=404, detail="服务端不存在")
    current = servers[index]
    merged = {**current, **payload, "id": current["id"]}
    cleaned = frp.normalise_server(merged, fallback_id=current["id"])
    _check_server_domain_fields(payload, cleaned)
    if not cleaned.get("server_addr"):
        raise HTTPException(status_code=400, detail="请填写 frps 服务端地址")
    if str(payload.get("public_addr") or "").strip() and not cleaned.get("public_addr"):
        raise HTTPException(
            status_code=400,
            detail="对外访问地址格式不对：只填域名或 IP，不要带路径、空格或逗号",
        )
    # 不传 token / token_clear 视为保持原值 —— 前端从来拿不到明文
    if not cleaned.get("token"):
        cleaned["token"] = "" if payload.get("token_clear") else current.get("token", "")
    if any(
        i != index
        and s["server_addr"] == cleaned["server_addr"]
        and s["server_port"] == cleaned["server_port"]
        for i, s in enumerate(servers)
    ):
        raise HTTPException(status_code=400, detail="相同地址与端口的服务端已存在")
    servers[index] = cleaned
    await frp.save_servers(servers)

    # 保存后若这台正跑着，立即按新配置重启
    restart_error = ""
    was_running = frp.is_running(cleaned["id"])
    if was_running:
        rules = await frp.annotate_rules(await _load_rules())
        cfg = frp.effective_config(
            cleaned,
            frp.rules_for_server(rules, cleaned["id"]),
            names=frp.proxy_names(await _load_rules()),
        )
        try:
            await asyncio.to_thread(frp.start, cfg, cleaned["id"])
        except frp.FrpError as exc:
            restart_error = str(exc)
    await security.audit(
        request, user, "frp.server.update", f"frp/server/{cleaned['id']}",
        "success" if not restart_error else "partial",
        f"更新服务端配置{'；重启失败：' + restart_error if restart_error else ''}",
    )
    return {
        **_public_server_row(cleaned, await _load_rules(), None),
        "restarted": was_running and not restart_error,
        "restart_error": restart_error,
    }


@router.delete("/servers/{server_id}")
async def delete_server(
    server_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """删除一台服务端（admin only）。

    名下还有规则时拒绝：直接删会让那些规则变成「指向不存在服务端的孤儿」，
    用户看到的隧道会无声失效。先把规则迁到别的服务端或删掉，再删服务端。
    """
    servers = await _load_servers()
    wanted = frp.normalise_server_id(server_id)
    target = next((s for s in servers if str(s.get("id")) == wanted), None)
    if target is None:
        raise HTTPException(status_code=404, detail="服务端不存在")
    rules = await _load_rules()
    owned = frp.rules_for_server(rules, wanted)
    if owned:
        raise HTTPException(
            status_code=400,
            detail=f"该服务端下还有 {len(owned)} 条规则，请先迁移或删除这些规则",
        )
    frp.stop(wanted)
    await frp.save_servers([s for s in servers if str(s.get("id")) != wanted])
    await security.audit(
        request, user, "frp.server.delete", f"frp/server/{wanted}",
        "success", f"name={frp.server_label(target)}",
    )
    return {"deleted": wanted}


@router.post("/server/install")
async def install_frpc(
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    try:
        path = await frp.install()
    except frp.FrpError as exc:
        await security.audit(request, user, "frp.server.install", "frp/server", "failed", str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await security.audit(request, user, "frp.server.install", "frp/server", "success", path)
    return {"binary": path}


@router.get("/gateway/install-command")
async def gateway_install_command(
    request: Request,
    _user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """「复制安装网关命令」按钮取的命令（admin only）。

    命令必须由后端拼：管理员可能从内网 IP 打开面板，而 frps 主机只认对外域名。
    ``panel_url.resolve`` 优先用设置里配置的对外地址（发信与接入脚本也是这一套），
    没配置才退回本次请求的 Host。
    """
    meta = frpgateway.meta()
    if not meta.get("available"):
        raise HTTPException(
            status_code=503,
            detail="当前部署没有附带网关安装脚本（scripts/setup-frps-api-gateway.sh）",
        )
    base = (await panel_url.resolve(request) or str(request.base_url)).rstrip("/")
    # 子路径部署时 request.url.path 自带前缀；与 config._onboard_path 同一取法
    path = request.url.path
    if path.endswith("/install-command"):
        path = path[: -len("/install-command")] + "/install.sh"
    url = f"{base}{path}"
    return {
        "url": url,
        "command": frpgateway.install_command(url),
        "script": meta,
    }


@router.get("/gateway/install.sh", include_in_schema=False)
async def gateway_install_script() -> PlainTextResponse:
    """把网关脚本原样发给 frps 主机（免鉴权）。

    命令是 ``bash -c "$(curl -fsSL '.../gateway/install.sh')"``：frps 主机跑 curl
    时不可能带着面板会话，所以这个端点必须匿名。脚本里没有任何凭据 —— Dashboard
    与 metrics 口令由脚本在 frps 主机上从 ``frps.toml`` 直接读取，因此匿名下发
    不泄露什么。

    ``no-store`` 是必须的：脚本随面板升级，中间缓存 / CDN 存住旧版本会让人
    「命令跑了，配置却还是旧的」。脚本缺失时回一段正常退出的说明脚本，而不是
    JSON —— 调用方的终端在执行它。
    """
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    body = frpgateway.read_script()
    if body is None:
        return PlainTextResponse(frpgateway.missing_script(), headers=headers)
    return PlainTextResponse(body.decode("utf-8", "replace"), headers=headers)


@router.post("/servers/{server_id}/gateway/enrollment")
async def enroll_gateway(
    server_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """给「安装监控网关」按钮签一张短期登记码，返回可直接复制的命令。

    登记码是 HMAC 签名的 ``server_id + 过期时间``，15 分钟有效、无状态；脚本装完
    网关后带着它回调 :func:`gateway_register`，面板据此把地址 / 令牌 / 证书存到
    这台 frps 的记录上。命令里的网关地址按服务端的对外地址拼，脚本再把它写进
    自签证书的 SAN，面板按同一个名字校验证书。
    """
    servers = await _load_servers()
    wanted = frp.normalise_server_id(server_id)
    server = next((s for s in servers if str(s.get("id")) == wanted), None)
    if server is None:
        raise HTTPException(status_code=404, detail="服务端不存在")
    if not str(server.get("server_addr") or "").strip():
        raise HTTPException(status_code=400, detail="请先填写这台 frps 的地址")

    meta = frpgateway.meta()
    if not meta.get("available"):
        raise HTTPException(
            status_code=503,
            detail="当前部署没有附带网关安装脚本（scripts/setup-frps-api-gateway.sh）",
        )

    base = (await panel_url.resolve(request) or str(request.base_url)).rstrip("/")
    script_path = str(request.url_for("gateway_install_script").path)
    register_path = str(request.url_for("gateway_register").path)
    gateway_url = frpgateway.gateway_url_for(str(server["server_addr"]))
    code = frpgateway.issue_enroll_code(wanted)
    command = frpgateway.enroll_command(
        script_url=f"{base}{script_path}",
        register_url=f"{base}{register_path}",
        code=code,
        gateway_url=gateway_url,
    )
    await security.audit(
        request,
        user,
        "frp.gateway.enroll",
        f"frp/server/{wanted}",
        "success",
        {"gateway_url": gateway_url, "expires_in": frpgateway.ENROLL_TTL},
    )
    return {
        "server_id": wanted,
        "code": code,
        "command": command,
        "gateway_url": gateway_url,
        "expires_at": int(time.time()) + frpgateway.ENROLL_TTL,
        "script": meta,
    }


@router.post("/gateway/enrollment")
async def enroll_new_server(
    request: Request,
    payload: Optional[FrpAutoEnrollIn] = None,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """签一张「建机券」：面板上还没有这台 frps，命令跑完它自己出现。

    与 :func:`enroll_gateway` 的区别只有两点：命令里不带 ``--gateway-url``
    （地址由脚本探测 / ``--server-addr`` 指定），登记时面板按上报的地址、端口、
    token **新建**一条服务端记录。管理员因此不用先手填任何字段。

    ``payload.install_frps`` 打开时命令多带 ``--install-frps``：脚本先把 frps
    对齐到 GitHub 最新版本（含首次安装），再装网关。默认不动主机上的 frps。
    """
    install_frps = bool(payload and payload.install_frps)
    meta = frpgateway.meta()
    if not meta.get("available"):
        raise HTTPException(
            status_code=503,
            detail="当前部署没有附带网关安装脚本（scripts/setup-frps-api-gateway.sh）",
        )

    base = (await panel_url.resolve(request) or str(request.base_url)).rstrip("/")
    script_path = str(request.url_for("gateway_install_script").path)
    register_path = str(request.url_for("gateway_register").path)
    code = frpgateway.issue_enroll_code("")
    command = frpgateway.enroll_command(
        script_url=f"{base}{script_path}",
        register_url=f"{base}{register_path}",
        code=code,
        install_frps=install_frps,
    )
    await security.audit(
        request,
        user,
        "frp.gateway.enroll",
        "frp/server/new",
        "success",
        {
            "mode": "auto-create",
            "install_frps": install_frps,
            "expires_in": frpgateway.ENROLL_TTL,
        },
    )
    return {
        "code": code,
        "command": command,
        "install_frps": install_frps,
        "expires_at": int(time.time()) + frpgateway.ENROLL_TTL,
        "script": meta,
    }


def _peer_ip(request: Request) -> str:
    """面板看到的调用方 IP：直连取 socket，反代后取 X-Forwarded-For 第一跳。"""
    peer = request.client.host if request.client else ""
    if not peer:
        return ""
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if not (addr.is_private or addr.is_loopback or addr.is_link_local):
        return peer
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return forwarded or peer


async def _register_new_server(request: Request, form: Any) -> Dict[str, Any]:
    """建机券的登记：用脚本上报的地址 / 端口 / token 新建（或补全）服务端。

    「按地址+端口去重」让重跑同一条命令变成幂等更新，而不是造出一堆重复节点。
    """
    url = str(form.get("url") or "").strip()
    token = str(form.get("token") or "")
    cert = str(form.get("cert") or "")

    error = frpgateway.check_token(token)
    if error:
        raise HTTPException(status_code=400, detail=error)
    error = frpgateway.check_cert(cert)
    if error:
        raise HTTPException(status_code=400, detail=error)

    addr = str(form.get("addr") or "").strip() or _peer_ip(request)
    error = frpgateway.check_server_addr(addr)
    if error:
        raise HTTPException(status_code=400, detail=error)
    error = frpgateway.check_gateway_url(url, addr)
    if error:
        raise HTTPException(
            status_code=400,
            detail=f"{error}（脚本探测到的地址与网关地址不一致时，用 --server-addr 指定）",
        )

    port_text = str(form.get("port") or "").strip()
    try:
        port = int(port_text) if port_text else 7000
    except ValueError:
        raise HTTPException(status_code=400, detail="frps bindPort 不是数字")
    if not 1 <= port <= 65535:
        raise HTTPException(status_code=400, detail="frps bindPort 超出 1-65535")

    name = str(form.get("name") or "").strip()[:64]
    frp_token = str(form.get("frp_token") or "")[:256]
    metrics = str(form.get("metrics") or "").strip().lower() in ("1", "true", "yes", "on")
    now = int(time.time())
    gateway = {
        "gateway_url": url,
        "gateway_token": token,
        "gateway_cert": cert,
        "gateway_metrics": metrics,
        "gateway_registered_at": now,
    }

    servers = await _load_servers()
    index = next(
        (
            i
            for i, s in enumerate(servers)
            if str(s.get("server_addr") or "") == addr
            and int(s.get("server_port") or 0) == port
        ),
        None,
    )
    if index is not None:
        existing = servers[index]
        sid = str(existing.get("id") or "")
        existing.update(gateway)
        if not existing.get("token") and frp_token:
            existing["token"] = frp_token
        if name and not existing.get("name"):
            existing["name"] = name
        servers[index] = frp.normalise_server(existing, fallback_id=sid)
        created = False
    else:
        cleaned = frp.normalise_server(
            {
                "name": name,
                "server_addr": addr,
                "server_port": port,
                "token": frp_token,
                "created_at": now,
                **gateway,
            },
            fallback_id="",
        )
        sid = str(cleaned["id"])
        servers.append(cleaned)
        created = True
    await frp.save_servers(servers)
    frpmon.invalidate(sid)
    await security.audit(
        request,
        {"username": "frps-gateway"},
        "frp.server.auto-create" if created else "frp.gateway.register",
        f"frp/server/{sid}",
        "success",
        {"addr": addr, "port": port, "url": url, "metrics": metrics},
    )
    return {
        "ok": True,
        "server_id": sid,
        "created": created,
        "gateway_url": url,
    }


@router.post("/gateway/register", include_in_schema=False)
async def gateway_register(request: Request) -> Dict[str, Any]:
    """网关安装脚本的回调（免登录，凭据是登记码）。

    脚本在 frps 主机上跑，拿不到面板会话，所以只能用登记码证明「面板管理员刚刚
    为这台 frps 授权过」。三道校验缺一不可：

    * 登记码签名与有效期；
    * 网关地址必须是 https，且主机名等于这台 frps 的 ``server_addr`` —— 否则这个
      匿名接口就成了「让面板去连任意地址」的 SSRF；
    * 令牌格式与 PEM 证书格式。

    证书只做格式校验；真正的信任在采集时由 :mod:`app.frpmon` 把它当唯一信任锚
    完成（证书不对就只是这台显示离线，不会把数据发错地方）。
    """
    form = await request.form()
    verdict = frpgateway.verify_enroll_code(str(form.get("code") or ""))
    if verdict is None:
        raise HTTPException(
            status_code=400, detail="登记码无效或已过期，请回到面板重新复制安装命令"
        )
    sid, _exp = verdict
    if not sid:
        # 建机券：面板上还没有这台 frps，用脚本上报的地址 / 端口 / token 新建。
        return await _register_new_server(request, form)

    servers = await _load_servers()
    index = next(
        (i for i, s in enumerate(servers) if str(s.get("id")) == sid), None
    )
    if index is None:
        raise HTTPException(status_code=404, detail="服务端已被删除，登记失败")
    server = servers[index]

    url = str(form.get("url") or "").strip()
    error = frpgateway.check_gateway_url(url, str(server.get("server_addr") or ""))
    if error:
        raise HTTPException(status_code=400, detail=error)
    token = str(form.get("token") or "")
    error = frpgateway.check_token(token)
    if error:
        raise HTTPException(status_code=400, detail=error)
    cert = str(form.get("cert") or "")
    error = frpgateway.check_cert(cert)
    if error:
        raise HTTPException(status_code=400, detail=error)
    metrics = str(form.get("metrics") or "").strip().lower() in ("1", "true", "yes", "on")

    server.update(
        {
            "gateway_url": url,
            "gateway_token": token,
            "gateway_cert": cert,
            "gateway_metrics": metrics,
            "gateway_registered_at": int(time.time()),
        }
    )
    servers[index] = frp.normalise_server(server, fallback_id=sid)
    await frp.save_servers(servers)
    frpmon.invalidate(sid)
    await security.audit(
        request,
        {"username": "frps-gateway"},
        "frp.gateway.register",
        f"frp/server/{sid}",
        "success",
        {"url": url, "metrics": metrics},
    )
    return {"ok": True, "server_id": sid, "gateway_url": url}


@router.get("/gateway/monitors")
async def gateway_monitors(
    _user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """所有已接入网关的 frps 概览（在线客户端 / 代理 / 连接 / 累计流量）。

    只给管理员：流量与连接数加起来就是整台 frps 的负载画像，普通用户只需要知道
    自己那条规则的状态。结果在 :mod:`app.frpmon` 里缓存 10 秒，前端按刷新间隔
    轮询不会把 frps 打爆。
    """
    servers = await _load_servers()
    targets = [
        s for s in servers if s.get("gateway_url") and s.get("gateway_token")
    ]
    monitors = await frpmon.probe_many(targets)
    return {"monitors": monitors, "checked_at": int(time.time())}


@router.get("/gateway/history")
async def gateway_history(
    hours: int = Query(24, ge=1, le=168),
    server_id: str = "",
    _user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """网关历史曲线：累计流量差分后的实时速率 + 连接 / 在线代理数。

    采样作业每 60 秒落一点（见 :func:`app.frpmon.sample_once`），这里按区间
    返回并抽稀到最多 240 点。``server_id`` 留空 = 所有已接入网关的服务端，
    前端一次拿齐用于「总览对比」。
    """
    servers = await _load_servers()
    wanted = str(server_id or "").strip()
    ids = [
        str(s.get("id") or "")
        for s in servers
        if s.get("gateway_url")
        and s.get("gateway_token")
        and (not wanted or str(s.get("id") or "") == wanted)
    ]
    return await frpmon.history(ids, hours=hours)


@router.get("/gateway/detail")
async def gateway_detail(
    server_id: str = Query("", description="服务端 id"),
    _user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """单台 frps 的明细：客户端、代理、进程指标、网关健康与配置漂移。

    与 ``/gateway/monitors`` 的分工：那边是总览（10 秒缓存、只读一个接口），
    这里给单机页用，连 2～3 个接口。漂移只报「面板登记了、frps 上没生效」的
    方向 —— frps 上还可能有别人直连的 frpc，反过来报「多出来的代理」会天天误报。
    暂停的规则（``enabled``）与失效的规则（``stale``，目标机器已改派 / 已删除 /
    节点未开放）都不进 frpc 配置，不算漂移，口径与配置漂移告警一致。
    """
    sid = str(server_id or "").strip()
    server = await frp.find_server(sid) if sid else None
    if server is None:
        raise HTTPException(status_code=404, detail="服务端不存在")

    data = await frpmon.detail(server)
    health = await frpmon.latest_health(sid) if data.get("configured") else {}
    if health:
        metrics = data.setdefault("metrics", {})
        metrics["cpu_percent"] = health.get("cpu_percent") or 0
        metrics["sampled_at"] = health.get("ts") or 0

    rules = await frp.annotate_rules(await frp.load_rules())
    names = frp.proxy_names(rules)
    server_rules = frp.rules_for_server(rules, sid)
    proxies = data.get("proxies") or []
    known = {str(item.get("name") or "") for item in proxies}
    # 与配置漂移告警同一口径（见 frp.rule_renders）：暂停的规则、目标机器已改派
    # 或已删除的规则都不进 frpc 配置，不算漂移；列表里有专门的状态提示。
    eligible = [rule for rule in server_rules if frp.rule_renders(rule)]
    expected = {
        names[str(rule.get("id") or "")]
        for rule in eligible
        if str(rule.get("id") or "") in names
    }
    missing: List[Dict[str, Any]] = []
    for rule in eligible:
        proxy = names.get(str(rule.get("id") or ""), "")
        if not proxy:
            continue
        candidates = [
            item for item in proxies if str(item.get("name") or "") == proxy
        ]
        # 同名代理还要对得上类型与目标（TCP 端口 / HTTP(S) 域名），否则也算漂移
        matched = [
            item
            for item in candidates
            if frp.rule_matches_proxy(rule, server, item)
        ]
        if any(item.get("online") for item in matched):
            continue
        phase = ""
        for item in matched or candidates:
            phase = str(item.get("phase") or "")
            if phase:
                break
        missing.append(
            {
                "rule_id": str(rule.get("id") or ""),
                "rule_name": str(rule.get("name") or ""),
                "proxy": proxy,
                "username": str(rule.get("username") or ""),
                "type": str(rule.get("type") or ""),
                "phase": phase or "missing",
            }
        )

    # 「未登记」= frps 上有、但面板里没有这条规则。暂停 / 失效的规则仍算
    # 已登记（只是不参与渲染），不能因为它们被排除出 expected 就标成未登记。
    # 同时给每个已登记代理标出对应规则是面板接管还是仅登记，监控页据此显示
    # 「面板规则」/「已登记」标签；仅登记规则不会出现在穿透规则列表里。
    registered: Dict[str, Dict[str, str]] = {}
    for rule in server_rules:
        rule_id = str(rule.get("id") or "")
        proxy_name = names.get(rule_id, "")
        if not proxy_name:
            continue
        registered[proxy_name] = {
            "rule_id": rule_id,
            "mode": frp.normalise_rule_mode(rule.get("mode")),
        }
    data["drift"] = {
        "expected": len(expected),
        "missing": missing[:50],
        "unknown": sorted(known - set(registered))[:20],
        "registered": {
            name: registered[name] for name in known if name in registered
        },
    }
    # 突增按「近 15 分钟 vs 昨日同时段」算，和告警共用同一份判定；
    # 单机页只展示这台服务端的条目。
    data["spikes"] = [
        item
        for item in await frpmon.proxy_spikes()
        if str(item.get("server_id") or "") == sid
    ]
    data["checked_at"] = int(time.time())
    return data


@router.post("/servers/{server_id}/start")
async def start_server(
    server_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """启动一台服务端的 frpc。"""
    server = await frp.find_server(server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="服务端不存在")
    rules = await frp.annotate_rules(await _load_rules())
    cfg = frp.effective_config(
        server,
        frp.rules_for_server(rules, server["id"]),
        names=frp.proxy_names(await _load_rules()),
    )
    try:
        await asyncio.to_thread(frp.start, cfg, server["id"])
    except frp.FrpError as exc:
        await security.audit(
            request, user, "frp.server.start", f"frp/server/{server['id']}", "failed", str(exc)
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await security.audit(
        request, user, "frp.server.start", f"frp/server/{server['id']}", "success",
        f"启动 frpc（{frp.server_label(server)}）",
    )
    return {**frp.status(cfg, server["id"]), "auto_restart": await frp.auto_restart_enabled()}


@router.post("/servers/{server_id}/stop")
async def stop_server(
    server_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """停止一台服务端的 frpc。

    与「全部停止」一致：手动停止同时关掉「自动拉起」，否则看护会在一分钟内
    又把它拉起来 —— 用户明明点了停止却停不掉，比没有看护更让人困惑。
    """
    server = await frp.find_server(server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="服务端不存在")
    frp.stop(server["id"])
    await frp.set_auto_restart(False)
    await security.audit(
        request, user, "frp.server.stop", f"frp/server/{server['id']}", "success",
        f"停止 frpc（{frp.server_label(server)}），并关闭自动拉起",
    )
    cfg = frp.effective_config(
        server,
        frp.rules_for_server(await frp.annotate_rules(await _load_rules()), server["id"]),
        names=frp.proxy_names(await _load_rules()),
    )
    return {**frp.status(cfg, server["id"]), "auto_restart": False}


@router.post("/server/start")
async def start_all(
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """启动全部服务端（没有规则的服务端跳过）。"""
    await frp.migrate_legacy()
    servers = await _load_servers()
    rules = await frp.annotate_rules(await _load_rules())
    names = frp.proxy_names(await _load_rules())
    started: List[str] = []
    errors: List[str] = []
    for server in servers:
        cfg = frp.effective_config(server, frp.rules_for_server(rules, server["id"]), names=names)
        if not cfg.get("proxies"):
            continue
        try:
            await asyncio.to_thread(frp.start, cfg, server["id"])
            started.append(frp.server_label(server))
        except frp.FrpError as exc:
            errors.append(f"{frp.server_label(server)}：{exc}")
    error = "；".join(errors)
    await security.audit(
        request, user, "frp.server.start", "frp/server",
        "failed" if error else "success",
        f"启动 {len(started)} 台服务端" + (f"；失败：{error}" if error else ""),
    )
    if error and not started:
        raise HTTPException(status_code=400, detail=error)
    return {
        **(await _status_payload(user)),
        "started": started,
        "start_error": error,
    }


@router.post("/server/stop")
async def stop_all(
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """停止全部服务端，并关闭自动拉起（原因见单台停止）。"""
    await frp.migrate_legacy()
    for server in await _load_servers():
        frp.stop(server["id"])
    await frp.set_auto_restart(False)
    await security.audit(
        request, user, "frp.server.stop", "frp/server", "success",
        "停止全部 frpc，并关闭自动拉起",
    )
    return {**(await _status_payload(user)), "auto_restart": False}


@router.post("/server/auto-restart")
async def set_auto_restart(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """开关「frpc 停止后自动拉起」。

    开启后由调度器的 frp_watchdog 作业看护；而开启这一下如果某台有规则却
    没在跑，就**立刻**拉一次 —— 用户按了开关却要等一分钟才看到效果，不像话。
    """
    enabled = str(payload.get("enabled", False)).strip().lower() in (
        "1", "true", "yes", "on",
    )
    await frp.set_auto_restart(enabled)

    started: List[str] = []
    error = ""
    if enabled:
        rules = await frp.annotate_rules(await _load_rules())
        names = frp.proxy_names(await _load_rules())
        for server in await _load_servers():
            if frp.is_running(server["id"]):
                continue
            cfg = frp.effective_config(
                server, frp.rules_for_server(rules, server["id"]), names=names
            )
            if not cfg.get("proxies"):
                continue
            try:
                # start() 里有一段探活等待，放进线程，别堵住事件循环
                await asyncio.to_thread(frp.start, cfg, server["id"])
                started.append(frp.server_label(server))
            except frp.FrpError as exc:
                error = f"{frp.server_label(server)}：{exc}"
                break

    await security.audit(
        request, user, "frp.server.auto_restart", "frp/server",
        "failed" if error else "success",
        f"{'开启' if enabled else '关闭'}自动拉起"
        + (f"；立即启动失败：{error}" if error else ("；已立即启动" if started else "")),
    )
    return {
        **(await _status_payload(user)),
        "auto_restart": enabled,
        "started": started,
        "start_error": error,
    }


# ===========================================================================
# 规则 —— 普通用户只看自己、只能改自己；admin 看到全部、可改任意
# ===========================================================================
@router.get("/rules")
async def list_rules(
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_VIEW)),
) -> Dict[str, Any]:
    """列出可见的规则。

    普通用户只看自己 username 的规则，admin 看全部。
    返回 ``own_username`` 让前端能区分「自己的」与「别人的」并按需禁用删除按钮。

    ``public_host`` 是规则的**公网访问地址**（``public_host:remote_port``）：
    建完规则却不知道从哪儿访问，等于没建 —— 这个字段对 frp.view 用户必须给。
    """
    rules = await _load_rules()
    servers = await _load_servers()
    username = _visible_username(user)
    return {
        "rules": await _visible_rules(rules, username, servers),
        "own_username": str(user.get("username") or ""),
        "is_admin": _is_admin(user),
        # 建规则时只能从**自己可用**的服务端里选（管理员同样按授权过滤：
        # 管理员可随时在服务端页把节点开放给自己，免得建完规则才发现被暂停）。
        # 带上 running：规则行要标出「所属服务端没在跑」，否则一条停着的隧道
        # 看起来和正常规则没区别。
        "servers": [
            _public_server_row(server, rules, username)
            for server in _usable_servers(servers, user)
        ],
        # 旧口径：第一台的对外访问地址（新的逐条规则自带 public_host）
        "public_host": _public_host(servers[0]) if servers else "",
    }


@router.get("/policy")
async def get_policy(
    with_targets: bool = Query(
        default=False,
        description="管理员：附带全平台目标清单（逐连接读 PVE，较慢）",
    ),
    server_id: Optional[str] = Query(
        default=None,
        description="按某台服务端计算端口占用；不传时沿用第一台",
    ),
    exclude_rule_id: Optional[str] = Query(
        default=None,
        description="编辑规则时排除该规则自身占用的公网端口，避免自冲突误报",
    ),
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_VIEW)),
) -> Dict[str, Any]:
    """规则策略快照：端口区间 / 关键端口黑名单 / 目标白名单。

    端口区间取管理员在页面上设定的值（见 :func:`set_port_range`），没设置过
    时跟随环境配置，默认 40000–50000。

    前端用它做即时校验与提示（"你能选哪些目标"、"哪些端口已被占"）。

    ``targets`` 是创建规则时「目标地址」下拉的选项（含名字 / VMID）：

    * 普通用户 —— 自己名下虚机 / 容器的地址，也就是他们**被允许指向的全部**
      （名下没有归属机器时后端根本不会碰 PVE，所以这份总是照算）；
    * 管理员 —— 全部虚机 / 容器的地址，只是「手边有哪些地址可以点」的快捷入口，
      不是权限边界（管理员本来就不受白名单限制，见 frpguard.check_target）。
      这份要逐条连接读 PVE、再逐台解析 IP，离线连接还会拖到超时，所以**默认不算**，
      由前端在「新建规则」弹窗打开时带 ``with_targets=1`` 单独取一次 —— 否则每次
      进页面都要等一遍全平台清单，而管理员多数时候并不在建规则。

    目标列表读 PVE 失败时不让整页报错：``own_ips_error`` 说明原因，
    ``targets`` / ``own_ips`` 为空即可（写入时仍然会 fail-closed）。

    ``granted`` 是管理员在「用户授权」里单独放行给这个人的 IP / 网段 —— 与
    ``targets`` 一样可以直接作为下拉选项 / 手动输入的依据。
    """
    rules = await _load_rules()
    servers = _servers_for_user(await _load_servers(), user)
    wanted = frp.normalise_server_id(server_id)
    server = next((s for s in servers if str(s.get("id")) == wanted), None)
    if server is None:
        server = servers[0] if servers else None
    # 端口占用只在同一台服务端上互相冲突：不同 frps 可以复用同一个公网端口
    scoped_rules = (
        frp.rules_for_server(rules, str(server.get("id")))
        if server is not None
        else rules
    )
    # 端口占用只看由面板 frpc 接管的规则：仅登记规则不进入 frpc 配置、不占端口。
    # 编辑已有规则时把这条规则自己排除：它原本占用的端口当然在列表里，
    # 不排除的话前端会把自己的端口当成撞车，连改名都保存不了。
    exclude = str(exclude_rule_id or "").strip()
    scoped_port_rules = [
        r
        for r in frp.takeover_rules(scoped_rules)
        if not (exclude and str(r.get("id") or "") == exclude)
    ]
    is_admin = _is_admin(user)
    username = str(user.get("username") or "")
    data: Dict[str, Any] = await frpguard.policy()
    targets: List[Dict[str, Any]] = []
    own_ips_error = ""
    if with_targets or not is_admin:
        try:
            # 管理员拿到的是**全部**虚机 / 容器（见 frpguard.all_guest_targets）
            targets = (
                await frpguard.all_guest_targets()
                if is_admin
                else await frpguard.own_guest_targets(username)
            )
        except Exception as exc:  # noqa: BLE001 - 只影响提示，不影响写入判定
            own_ips_error = str(exc)
    grants = {} if is_admin else await frp.load_grants()
    # 端口占用要分两个口径：
    #
    # * ``used_remote_ports`` —— 单台口径，只看 ``server``。新建 / 编辑规则时
    #   拿它判冲突，而不同 frps 各自有独立的公网端口空间，只有同台才互斥。
    # * ``port_usage`` —— 全局口径，运行概况的 KPI 用。必须按「服务端 + 端口」
    #   逐台累加：直接把端口号求并集时，两台各占 40000 会被算成「只占 1 个」，
    #   而在两台上这是两个互不相干的端口。容量同理按台数倍增（每台区间一样）。
    span = max(data["remote_port_max"] - data["remote_port_min"] + 1, 0)
    port_usage = {"servers": 0, "used": 0, "capacity": 0}
    for item in servers:
        ports = frpguard.used_remote_ports(
            frp.takeover_rules(frp.rules_for_server(rules, str(item.get("id"))))
        )
        port_usage["servers"] += 1
        port_usage["used"] += len(ports)
        port_usage["capacity"] += span
    data.update(
        {
            "restricted": not is_admin,
            "granted": grants.get(username, []),
            "public_host": _public_host(server) if server else "",
            "subdomain_host": str((server or {}).get("subdomain_host") or ""),
            "vhost_http_port": int((server or {}).get("vhost_http_port") or 0),
            "vhost_https_port": int((server or {}).get("vhost_https_port") or 0),
            "server_id": str(server.get("id")) if server else "",
            "targets": targets,
            "own_ips": [item["ip"] for item in targets],
            "own_ips_error": own_ips_error,
            "used_remote_ports": frpguard.used_remote_ports(scoped_port_rules),
            "port_usage": port_usage,
            "default_remote_port": frpguard.first_free_port(
                scoped_port_rules, (data["remote_port_min"], data["remote_port_max"])
            ),
        }
    )
    return data


@router.put("/policy/panel-subnet")
async def set_panel_subnet_block(
    payload: FrpPanelSubnetIn,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """开关「阻止把穿透目标指向面板后端所在网段」（admin only）。

    关掉它等于允许普通用户把服务穿透到面板 / PVE 管理网 —— 攻击面立刻变大，
    所以和规则写入一样要求二次确认。面板自身地址在任何状态下都仍然拒绝，
    这里的开关只影响「同网段的其它地址」。
    """
    enabled = bool(payload.enabled)
    await frpguard.set_block_panel_subnet(enabled)
    await security.audit(
        request,
        user,
        "frp.policy.panel_subnet",
        "frp/policy",
        "success",
        f"block_panel_subnet={enabled}",
    )
    return {"block_panel_subnet": enabled}


@router.put("/policy/port-range")
async def set_port_range(
    payload: FrpPortRangeIn,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """设定用户可用的公网端口区间（admin only）。

    原先区间写死在 40000–50000：frps 前面有 NAT / 云安全组时，管理员往往只能
    映射很窄的一段端口，写死的区间等于让规则「建得出来但连不上」。现在区间
    由管理员按实际可用范围设定，普通用户建规则时只能填这一段。

    关键端口黑名单与区间无关、始终生效（把区间放宽到 1–65535 也不会放出 22 /
    80 / 443 / 8006）。已有规则不会因为区间收窄而失效 —— 只是下次修改时必须
    改到新区间内，响应里的 ``out_of_range_ports`` 把这类端口列出来提醒管理员。
    """
    try:
        low, high = await frpguard.set_remote_port_range(
            payload.remote_port_min, payload.remote_port_max
        )
    except frpguard.PolicyError as exc:
        await security.audit(
            request, user, "frp.policy.port_range", "frp/policy", "denied",
            f"remote_port={payload.remote_port_min}-{payload.remote_port_max}：{exc.message}",
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    out_of_range: List[int] = []
    for rule in await _load_rules():
        try:
            port = int(rule.get("remote_port") or 0)
        except (TypeError, ValueError):
            continue
        if port and not (low <= port <= high) and port not in out_of_range:
            out_of_range.append(port)
    out_of_range.sort()
    await security.audit(
        request, user, "frp.policy.port_range", "frp/policy", "success",
        f"remote_port={low}-{high}"
        + (f"；已有规则端口不在区间内：{out_of_range}" if out_of_range else ""),
    )
    return {
        "remote_port_min": low,
        "remote_port_max": high,
        "out_of_range_ports": out_of_range,
    }


@router.post("/rules")
async def create_rule(
    payload: FrpRuleIn,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_MANAGE_RULE)),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """新建一条规则。

    username 自动归属到当前用户，admin 可通过 ``username`` 字段代为创建
    （典型场景：批量初始化 / 把旧无主规则挪到对应用户下）。

    三道防线见 :mod:`app.frpguard`：目标白名单（只能指向自己名下的虚机，
    或管理员放行的网段）、公网端口区间 + 关键端口黑名单、端口冲突检查。
    二次确认（step-up）与防火墙保持一致 —— 这条规则一落库就会被 frpc 生效。
    """
    rules = await _load_rules()
    servers = await _load_servers()
    target_user = str(user.get("username") or "")
    if _is_admin(user) and payload.username:
        target_user = str(payload.username or "")
    if not target_user:
        raise HTTPException(status_code=400, detail="无法确定规则归属用户")

    # 规则必须落到一台具体的服务端：客户端页面建规则时从下拉里选。
    # 没传（旧前端 / 旧测试）则用第一台；一台都没配时保留 default 占位，
    # 规则仍可先建好，等管理员配上服务端后再生效。
    server_id = _resolve_server_id(payload.server_id, servers)
    mode = payload.mode
    record_only = mode == "record"
    # 节点授权：接管模式规则归属的用户必须在该 frps 的开放名单里，否则建了也
    # 不会生效；仅登记不产生暴露，只做记录，不要求节点对归属用户开放。
    target_server = next(
        (s for s in servers if str(s.get("id")) == server_id), None
    )
    if (
        not record_only
        and target_server is not None
        and not frp.server_allows(
            target_server, target_user, await _tenant_of(target_user, user)
        )
    ):
        message = (
            f"服务端「{frp.server_label(target_server)}」未对用户 {target_user} 开放，"
            "请联系管理员调整节点授权"
        )
        await security.audit(
            request, user, "frp.rule.create", "frp/rule", "denied",
            f"username={target_user} server={server_id}：节点未开放",
        )
        raise HTTPException(status_code=403, detail=message)
    siblings = frp.takeover_rules(frp.rules_for_server(rules, server_id))

    rule_type = str(payload.type or "tcp").strip().lower() or "tcp"
    local_ip = ""
    remote_port = 0
    local_port = 0
    guest_ref = ""
    custom_domains: List[str] = []
    subdomain = ""
    if record_only:
        # 仅登记：不强加接管模式的目标白名单 / 端口区间约束，字段按原样记录。
        local_ip = str(payload.local_ip or "").strip()
        local_port = int(payload.local_port or 0)
        remote_port = int(payload.remote_port or 0)
        custom_domains = frpguard.normalise_domains(payload.custom_domains)
        subdomain = frpguard.normalise_subdomain(payload.subdomain)
    else:
        grants = await frp.load_grants()
        port_range = await frpguard.remote_port_range()
        try:
            local_ip = await frpguard.check_target(
                payload.local_ip,
                username=target_user,
                is_admin=_is_admin(user),
                granted=grants.get(target_user, []),
            )
            if rule_type == "tcp":
                # 端口冲突只在**同一台** frps 上成立：不同服务端各自有独立的公网端口空间
                remote_port = frpguard.check_remote_port(
                    payload.remote_port, siblings, port_range=port_range
                )
            else:
                # HTTP / HTTPS 不占公网端口；域名权限与冲突单独校验
                remote_port = 0
        except frpguard.PolicyError as exc:
            await security.audit(
                request, user, "frp.rule.create", "frp/rule", "denied",
                f"username={target_user} name={payload.name} server={server_id} "
                f"local_ip={payload.local_ip} remote_port={payload.remote_port}：{exc.message}",
            )
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        if rule_type in ("http", "https"):
            try:
                custom_domains, subdomain = _prepare_takeover_domains(
                    custom_domains=payload.custom_domains,
                    subdomain=payload.subdomain,
                    rule_type=rule_type,
                    is_admin=_is_admin(user),
                    server=target_server,
                    rules=siblings,
                    server_id=server_id,
                )
            except HTTPException as exc:
                await security.audit(
                    request, user, "frp.rule.create", "frp/rule", "denied",
                    f"username={target_user} name={payload.name} server={server_id} "
                    f"type={rule_type}：{exc.detail}",
                )
                raise
        local_port = int(payload.local_port or 0)
        # 记下这条隧道指向哪台机器：改派之后要靠它判断该不该继续生效
        guest_ref = await frpguard.guest_ref_for_ip(target_user, local_ip)

    rule = frp.normalise_rule(
        {
            "name": payload.name,
            "mode": mode,
            "type": rule_type,
            "source_proxy": payload.source_proxy,
            "local_ip": local_ip,
            "local_port": local_port,
            "remote_port": remote_port,
            "custom_domains": custom_domains,
            "subdomain": subdomain,
            "username": target_user,
            "server_id": server_id,
            "guest_ref": guest_ref,
            # 创建时间只在这里写一次；之后的每次保存都原样带回去
            "created_at": time.time(),
        },
        username=target_user,
    )
    # 防重名（同一服务端 + 同一用户内不允许）—— 跨服务端 / 跨用户的同名不会
    # 互相干扰：各台 frpc 的配置互相独立，渲染名还带归属前缀。
    if any(
        r.get("username") == rule["username"]
        and r.get("name") == rule["name"]
        and frp.normalise_server_id(r.get("server_id")) == server_id
        for r in rules
    ):
        raise HTTPException(
            status_code=400,
            detail=f"该服务端下用户 {rule['username']} 已存在同名规则 {rule['name']}",
        )
    # 仅登记规则按代理名对齐 frps 上的代理：同服务端下不让两条规则登记同一个
    # 代理（否则漂移对照会把两条规则都算到同一个代理上）。
    if record_only:
        target_proxy = frp.rule_proxy_base(rule)
        if any(
            frp.normalise_server_id(r.get("server_id")) == server_id
            and frp.rule_proxy_base(r) == target_proxy
            for r in rules
        ):
            raise HTTPException(
                status_code=400,
                detail=f"该服务端下的代理 {target_proxy} 已被另一条规则登记",
            )
    rules.append(rule)
    await frp.save_rules(rules)
    # 仅登记不改 frpc 配置，不必触发重载
    if not record_only:
        await _restart_if_running()
    await security.audit(
        request, user, "frp.rule.create", f"frp/rule/{rule['id']}",
        "success",
        f"username={rule['username']} name={rule['name']} server={server_id} mode={mode}",
    )
    return _public_rule(
        rule,
        frp.proxy_names(rules).get(rule["id"], ""),
        next((s for s in servers if s["id"] == server_id), None),
    )


@router.post("/rules/relink")
async def relink_rules(
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """给存量规则补上「指向哪台机器」（仅管理员）。

    补上之后这些规则才会被改派复核覆盖：目标机器换主人时自动失效，而不是继续把
    前主人的隧道留在公网上。反查要用 PVE 侧的客户机地址，解析不到的规则保持
    「未关联」并逐条返回，界面提示用户把目标改成自己名下的地址。

    只补空字段，不覆盖已有值、不改归属、不重启 frpc —— 补的是「关联」，不是
    「生效状态」；失效与否仍然每次读取时按归属现算。
    """
    result = await frp.relink_guests()
    await security.audit(
        request, user, "frp.rule.relink", "frp/rules", "success",
        f"checked={result['checked']} linked={result['linked']}",
    )
    return result


@router.put("/rules/{rule_id}")
async def update_rule(
    rule_id: str,
    payload: FrpRuleUpdateIn,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_MANAGE_RULE)),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """修改规则（全字段必填，走与新建完全相同的校验）。"""
    rules = await _load_rules()
    servers = await _load_servers()
    idx = next((i for i, r in enumerate(rules) if r.get("id") == rule_id), None)
    if idx is None:
        raise HTTPException(status_code=404, detail="规则不存在")
    target = rules[idx]
    # 权限：owner 或 admin
    is_owner = target.get("username") == str(user.get("username") or "")
    if not (is_owner or _is_admin(user)):
        raise HTTPException(status_code=403, detail="只能修改自己的规则")

    # 服务端可以改（把一条隧道挪到另一台 frps）：没传就沿用原值。
    server_id = _resolve_server_id(
        payload.server_id,
        servers,
        fallback=frp.normalise_server_id(
            target.get("server_id"), frp.DEFAULT_SERVER_ID
        ),
    )
    siblings = frp.rules_for_server(rules, server_id)

    # 目标是否允许按**规则归属者**判定：管理员替别人改规则时也不该把一条
    # 指向某人无权访问的机器的规则塞给他（管理员自身仍走 bypass）。
    owner = str(target.get("username") or "")
    # 未显式传 mode 时沿用原模式，避免一次普通改名把仅登记规则悄悄变成接管。
    mode = (
        frp.normalise_rule_mode(payload.mode)
        if "mode" in payload.model_fields_set and payload.mode
        else frp.normalise_rule_mode(target.get("mode"))
    )
    record_only = mode == "record"
    siblings = frp.takeover_rules(siblings)
    target_server = next(
        (s for s in servers if str(s.get("id")) == server_id), None
    )
    if (
        not record_only
        and target_server is not None
        and not frp.server_allows(
            target_server, owner, await _tenant_of(owner, user)
        )
    ):
        message = (
            f"服务端「{frp.server_label(target_server)}」未对用户 {owner} 开放，"
            "无法把规则设到这台节点"
        )
        await security.audit(
            request, user, "frp.rule.update", f"frp/rule/{rule_id}", "denied",
            f"owner={owner} server={server_id}：节点未开放",
        )
        raise HTTPException(status_code=403, detail=message)
    fields = payload.model_fields_set
    old_was_takeover = frp.normalise_rule_mode(target.get("mode")) != "record"
    old_type = str(target.get("type") or "tcp").strip().lower()
    if "type" in fields:
        rule_type = str(payload.type or "tcp").strip().lower() or "tcp"
    elif record_only:
        rule_type = str(target.get("type") or "tcp").strip().lower() or "tcp"
    else:
        rule_type = old_type if old_type in ("tcp", "http", "https") else "tcp"
    local_ip = ""
    local_port = 0
    remote_port = 0
    guest_ref = ""
    custom_domains: List[str] = []
    subdomain = ""
    if record_only:
        # 仅登记：请求里传了的字段按传来的值（留空即清空），没传的沿用原值；
        # 不做目标与端口策略校验。
        local_ip = (
            str(payload.local_ip or "").strip()
            if "local_ip" in fields
            else str(target.get("local_ip") or "").strip()
        )
        local_port = (
            int(payload.local_port or 0)
            if "local_port" in fields
            else int(target.get("local_port") or 0)
        )
        remote_port = (
            int(payload.remote_port or 0)
            if "remote_port" in fields
            else int(target.get("remote_port") or 0)
        )
        custom_domains = (
            frpguard.normalise_domains(payload.custom_domains)
            if "custom_domains" in fields
            else frpguard.normalise_domains(target.get("custom_domains"))
        )
        subdomain = (
            frpguard.normalise_subdomain(payload.subdomain)
            if "subdomain" in fields
            else frpguard.normalise_subdomain(target.get("subdomain"))
        )
    else:
        # 从仅登记切换到接管：必须补齐内网目标与公网端口（HTTP/HTTPS 填域名），
        # 否则按 422 拒绝，避免把一条没有目标的记录直接塞进 frpc 配置。
        if payload.local_port is None or not str(payload.local_ip or "").strip():
            raise HTTPException(
                status_code=422,
                detail="切换为面板接管时必须填写目标 IP 与本地端口",
            )
        if rule_type == "tcp" and payload.remote_port is None:
            raise HTTPException(
                status_code=422,
                detail="切换为面板接管时必须填写公网端口",
            )
        grants = await frp.load_grants()
        port_range = await frpguard.remote_port_range()
        try:
            local_ip = await frpguard.check_target(
                payload.local_ip,
                username=owner,
                is_admin=_is_admin(user),
                granted=grants.get(owner, []),
            )
            if rule_type == "tcp":
                # 只看同一台服务端上的端口占用：换台 frps 后端口可以重复
                remote_port = frpguard.check_remote_port(
                    payload.remote_port, siblings, exclude_id=rule_id, port_range=port_range
                )
            else:
                remote_port = 0
        except frpguard.PolicyError as exc:
            await security.audit(
                request, user, "frp.rule.update", f"frp/rule/{rule_id}", "denied",
                f"name={payload.name} local_ip={payload.local_ip} "
                f"remote_port={payload.remote_port}：{exc.message}",
            )
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        if rule_type in ("http", "https"):
            raw_custom = (
                payload.custom_domains
                if "custom_domains" in fields
                else (
                    target.get("custom_domains")
                    if old_was_takeover and old_type == rule_type
                    else []
                )
            )
            raw_sub = (
                payload.subdomain
                if "subdomain" in fields
                else (
                    target.get("subdomain")
                    if old_was_takeover and old_type == rule_type
                    else ""
                )
            )
            try:
                custom_domains, subdomain = _prepare_takeover_domains(
                    custom_domains=raw_custom,
                    subdomain=raw_sub,
                    rule_type=rule_type,
                    is_admin=_is_admin(user),
                    server=target_server,
                    rules=siblings,
                    server_id=server_id,
                    exclude_id=rule_id,
                    old_rule=target,
                )
            except HTTPException as exc:
                await security.audit(
                    request, user, "frp.rule.update", f"frp/rule/{rule_id}", "denied",
                    f"name={payload.name} server={server_id} type={rule_type}：{exc.detail}",
                )
                raise
        local_port = int(payload.local_port)
        # 目标地址换了就重新关联（改到别台机器上时 ref 必须跟着变）
        guest_ref = await frpguard.guest_ref_for_ip(owner, local_ip)

    new_rule = frp.normalise_rule(
        {
            **target,
            "id": rule_id,
            "username": target.get("username", ""),
            "name": payload.name,
            "mode": mode,
            "type": rule_type,
            "source_proxy": (
                payload.source_proxy
                if ("source_proxy" in fields or not record_only)
                else target.get("source_proxy") or ""
            ),
            "server_id": server_id,
            "local_ip": local_ip,
            "local_port": local_port,
            "remote_port": remote_port,
            "custom_domains": custom_domains,
            "subdomain": subdomain,
            "guest_ref": guest_ref,
        },
        username=target.get("username", ""),
    )
    # 防重名：同一服务端下同人不能与其它规则同名
    if any(
        i != idx
        and r.get("username") == new_rule["username"]
        and r.get("name") == new_rule["name"]
        and frp.normalise_server_id(r.get("server_id")) == server_id
        for i, r in enumerate(rules)
    ):
        raise HTTPException(
            status_code=400,
            detail=f"该服务端下用户 {new_rule['username']} 已存在同名规则 {new_rule['name']}",
        )
    # 仅登记改为接管时，也要防止把公网端口撞到同一台已有的接管规则上
    # （HTTP / HTTPS 没有公网端口，域名冲突已在上方校验）
    if not record_only and rule_type == "tcp":
        for other in siblings:
            if str(other.get("id") or "") == rule_id:
                continue
            if int(other.get("remote_port") or 0) == remote_port:
                raise HTTPException(
                    status_code=409,
                    detail=f"公网端口 {remote_port} 已被占用，请换一个",
                )
    if record_only:
        target_proxy = frp.rule_proxy_base(new_rule)
        if any(
            i != idx
            and frp.normalise_server_id(r.get("server_id")) == server_id
            and frp.rule_proxy_base(r) == target_proxy
            for i, r in enumerate(rules)
        ):
            raise HTTPException(
                status_code=400,
                detail=f"该服务端下的代理 {target_proxy} 已被另一条规则登记",
            )
    old_record_only = frp.normalise_rule_mode(target.get("mode")) == "record"
    rules[idx] = new_rule
    await frp.save_rules(rules)
    # 只有接管侧（改动前或改动后）会影响 frpc 配置时才重载
    if not (old_record_only and record_only):
        await _restart_if_running()
    await security.audit(
        request, user, "frp.rule.update", f"frp/rule/{rule_id}",
        "success", f"name={new_rule['name']} server={server_id} mode={mode}",
    )
    return _public_rule(
        new_rule,
        frp.proxy_names(rules).get(rule_id, ""),
        next((s for s in servers if s["id"] == server_id), None),
    )


@router.put("/rules/{rule_id}/enabled")
async def set_rule_enabled(
    rule_id: str,
    payload: FrpRuleEnabledIn,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_MANAGE_RULE)),
) -> Dict[str, Any]:
    """暂停 / 恢复一条规则（owner 或 admin）。

    暂停 = 把规则从 frpc 配置里摘掉，并只重启它所属的那台 frpc；恢复 = 重新
    渲染并重启同一台。其它节点上的隧道不受影响（见 ``frp.restart_if_running``）。

    刻意**不要求二次确认**：操作可逆，恢复的也是用户自己已经建好的规则，不新增
    对外暴露；但暂停 / 恢复都会写审计。暂停中的规则**仍然占用公网端口**
    （``frpguard.check_remote_port`` 用全量规则判定），恢复时不会撞上后来者。

    ``enabled`` 已经是目标值时直接返回（幂等）：连点、重试不会多一次重启。
    """
    rules = await _load_rules()
    servers = await _load_servers()
    idx = next((i for i, r in enumerate(rules) if r.get("id") == rule_id), None)
    if idx is None:
        raise HTTPException(status_code=404, detail="规则不存在")
    target = rules[idx]
    is_owner = target.get("username") == str(user.get("username") or "")
    if not (is_owner or _is_admin(user)):
        raise HTTPException(status_code=403, detail="只能暂停或恢复自己的规则")

    server_id = frp.normalise_server_id(
        target.get("server_id"), frp.DEFAULT_SERVER_ID
    )
    server = next((s for s in servers if str(s.get("id")) == server_id), None)
    # 名字按全量规则算（暂停不影响渲染名，见 frp.proxy_names）
    names = frp.proxy_names(rules)

    if bool(target.get("enabled", True)) == payload.enabled:
        annotated = await frp.annotate_rules([target])
        return _public_rule(annotated[0], names.get(rule_id, ""), server)

    updated = frp.normalise_rule(
        {
            **target,
            "id": rule_id,
            "enabled": payload.enabled,
            # 暂停时记下操作者与时间；恢复时清空（历史在审计日志里）
            "paused_at": 0.0 if payload.enabled else time.time(),
            "paused_by": "" if payload.enabled else str(user.get("username") or ""),
        },
        username=target.get("username", ""),
    )
    rules[idx] = updated
    await frp.save_rules(rules)
    # 只重启这条规则所属的服务端：改一条规则不该抖所有节点。
    # 仅登记规则不参与 frpc 渲染，启停它不需要（也不应该）重载进程。
    record_only = frp.normalise_rule_mode(updated.get("mode")) == "record"
    restart_error = "" if record_only else await frp.restart_if_running(server_id)
    await security.audit(
        request,
        user,
        "frp.rule.resume" if payload.enabled else "frp.rule.pause",
        f"frp/rule/{rule_id}",
        "success" if not restart_error else "partial",
        f"username={updated.get('username')} name={updated.get('name')} "
        f"server={server_id}" + (f"：{restart_error}" if restart_error else ""),
    )
    annotated = await frp.annotate_rules([updated])
    return {
        **_public_rule(annotated[0], names.get(rule_id, ""), server),
        # 落库成功但 frpc 没重载成功：前端据此提示「已暂停但节点未重载」，
        # 免得用户以为隧道已经按预期断开了。
        "restart_error": restart_error,
    }


@router.post("/rules/batch-delete")
async def batch_delete_rules(
    payload: FrpRuleBatchDeleteIn,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_MANAGE_RULE)),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """批量删除穿透规则（owner 或 admin，全有或全无）。

    先校验全部目标规则都存在且当前用户有权删除，再一次性落库；任意一条
    不存在（404）或无权删除（403）时整批拒绝，不会出现「删了一半」。
    只要删掉的是接管规则就统一重载一次 frpc，避免逐条重启进程。
    """
    ids: List[str] = []
    seen: set = set()
    for raw in payload.ids:
        rid = str(raw or "").strip()
        if rid and rid not in seen:
            seen.add(rid)
            ids.append(rid)
    if not ids:
        raise HTTPException(status_code=422, detail="请至少选择一条规则")
    rules = await _load_rules()
    targets = [r for r in rules if str(r.get("id") or "") in seen]
    found = {str(r.get("id") or "") for r in targets}
    if any(rid not in found for rid in ids):
        raise HTTPException(status_code=404, detail="规则不存在或已被删除")
    for target in targets:
        is_owner = target.get("username") == str(user.get("username") or "")
        if not (is_owner or _is_admin(user)):
            raise HTTPException(status_code=403, detail="只能删除自己的规则")
    has_takeover = any(
        frp.normalise_rule_mode(r.get("mode")) != "record" for r in targets
    )
    rules = [r for r in rules if str(r.get("id") or "") not in seen]
    await frp.save_rules(rules)
    # 仅登记规则不在 frpc 配置里，只删它们不需要重载进程
    if has_takeover:
        await _restart_if_running()
    await security.audit(
        request, user, "frp.rule.batch_delete", "frp/rules",
        "success",
        f"count={len(ids)} ids={','.join(ids[:50])} "
        f"names={','.join(str(r.get('name') or '') for r in targets[:20])}",
    )
    return {"deleted": ids, "count": len(ids)}


@router.delete("/rules/{rule_id}")
async def delete_rule(
    rule_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_MANAGE_RULE)),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    rules = await _load_rules()
    target = next((r for r in rules if r.get("id") == rule_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="规则不存在")
    is_owner = target.get("username") == str(user.get("username") or "")
    if not (is_owner or _is_admin(user)):
        raise HTTPException(status_code=403, detail="只能删除自己的规则")
    rules = [r for r in rules if r.get("id") != rule_id]
    await frp.save_rules(rules)
    # 仅登记规则不在 frpc 配置里，删除它不需要重载进程
    if frp.normalise_rule_mode(target.get("mode")) != "record":
        await _restart_if_running()
    await security.audit(
        request, user, "frp.rule.delete", f"frp/rule/{rule_id}",
        "success", f"name={target.get('name')} mode={frp.normalise_rule_mode(target.get('mode'))}",
    )
    return {"deleted": rule_id}


# ===========================================================================
# 用户授权 —— 管理员给某个普通用户额外放行可穿透的目标（IP / 网段）
#
# 为什么需要它：目标白名单只认「自己名下的虚机 / 容器 IP」，而有些机器拿不到
# IP（没装 Guest Agent、没开机、也没配静态地址），用户就完全没法把自己的服务
# 暴露出去。管理员在这里按人放行一两个具体地址，比在全球配置里开一整个网段
# 精确得多。授权同样受端口策略、面板自身地址与二次确认约束。
# ===========================================================================
def _grant_item(username: str, value: str) -> Dict[str, str]:
    return {
        "username": username,
        "value": value,
        "kind": "cidr" if "/" in value else "ip",
    }


@router.get("/grants")
async def list_grants(
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
) -> Dict[str, Any]:
    """全部用户授权（仅管理员），附带可选用户列表供界面下拉。"""
    grants = await frp.load_grants()
    items = [
        _grant_item(username, value)
        for username, values in sorted(grants.items())
        for value in values
    ]
    users = sorted(
        str(item.get("username") or "")
        for item in await store.list_users()
        if str(item.get("username") or "")
    )
    return {"items": items, "users": users}


@router.post("/grants")
async def add_grant(
    payload: FrpGrantIn,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """给某个用户放行一个目标 IP / 网段。"""
    target_user = str(payload.username or "").strip()
    if not target_user:
        raise HTTPException(status_code=400, detail="请选择要授权的用户")
    if not await store.get_user(target_user):
        raise HTTPException(status_code=404, detail=f"用户 {target_user} 不存在")

    try:
        value = frpguard.parse_grant(payload.value)
    except frpguard.PolicyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    grants = await frp.load_grants()
    entries = list(grants.get(target_user, []))
    if value not in entries:
        entries.append(value)
        grants[target_user] = entries
        await frp.save_grants(grants)
    await security.audit(
        request, user, "frp.grant.add", f"frp/grant/{target_user}",
        "success", f"value={value}",
    )
    return {"username": target_user, "entries": entries}


@router.delete("/grants")
async def delete_grant(
    username: str,
    value: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_ADMIN)),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """撤销某个用户的一条授权（已存在的规则不会被自动删除）。"""
    target_user = str(username or "").strip()
    wanted = str(value or "").strip()
    grants = await frp.load_grants()
    entries = [item for item in grants.get(target_user, []) if item != wanted]
    if entries:
        grants[target_user] = entries
    else:
        grants.pop(target_user, None)
    await frp.save_grants(grants)
    await security.audit(
        request, user, "frp.grant.remove", f"frp/grant/{target_user}",
        "success", f"value={wanted}",
    )
    return {"username": target_user, "entries": entries}


# ===========================================================================
# 状态 / 日志 / 合并渲染 —— 所有 frp.view 用户都能用
# ===========================================================================
@router.get("/effective")
async def get_effective(
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_VIEW)),
) -> Dict[str, Any]:
    """当前生效的合并配置（服务端 + 规则），不包含 token 明文。

    多服务端下按台分组返回（``servers``），顶层 ``config`` 保留第一台，兼容
    旧前端。非 admin 只下发自己名下的规则 —— 合并视图原本会带上所有人的代理
    明细（内网 IP / 端口 / 公网端口），等于绕过规则列表的归属过滤。
    """
    await frp.migrate_legacy()
    servers = _servers_for_user(await _load_servers(), user)
    rules = await _load_rules()
    username = _visible_username(user)
    # 先标注再合并：失效规则的隧道不该出现在「我现在实际暴露了什么」里
    scoped = await frp.annotate_rules(_scope_rules(rules, username))
    # 渲染名按全部规则算（见 frp.proxy_names）：与 frpc 里真正生效的名字一致
    names = frp.proxy_names(rules)
    groups: List[Dict[str, Any]] = []
    total = 0
    for server in servers:
        scoped_server = frp.rules_for_server(scoped, str(server.get("id")))
        cfg = frp.effective_config(server, scoped_server, names=names)
        safe = dict(cfg)
        safe["token"] = ""
        total += len(scoped_server)
        groups.append(
            {
                "id": str(server.get("id")),
                "name": frp.server_label(server),
                "config": safe,
                "token_set": bool(server.get("token")),
                "rule_count": len(scoped_server),
                "running": frp.is_running(str(server.get("id"))),
            }
        )
    # 没有服务端配置时，顶层的旧口径 config 仍返回「所有可见规则」的合并视图：
    # 这也是升级前一版的行为（配置为空但规则可以先建），旧前端与兼容端点都靠它。
    legacy = (
        frp.effective_config(frp.normalise_server(None), scoped, names=names)
        if not groups
        else groups[0]["config"]
    )
    return {
        "config": legacy,
        "servers": groups,
        "token_set": bool(servers[0].get("token")) if servers else False,
        "rule_count": total,
        "scope": "all" if username is None else "own",
        # 全局条数只对 admin 有意义，不下发给普通用户
        **({"total_rule_count": len(rules)} if username is None else {}),
    }


@router.get("/status")
async def get_status(
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_VIEW)),
) -> Dict[str, Any]:
    """进程级状态：是否在跑 / frpc 是否可用 / 每台服务端的连接目标。

    刻意不下发 ``binary``（安装路径是实现细节）。``server_addr`` / ``server_port``
    对所有能看 frp 的用户下发：界面上的运行时列表会把它显示成只读的「连接
    目标」，排障时要能核对 frpc 连的是哪台 frps。
    ``proxy_count`` 只统计当前用户可见的规则，不暴露全局规则数量。
    """
    return await _status_payload(user)


@router.get("/logs")
async def get_logs(
    server_id: Optional[str] = Query(default=None),
    # 进程日志**只给管理员**：frpc 的日志里有连接 frps 的地址、失败重试的真实
    # 原因、每条代理的起停顺序，等于把整套隧道的运行内情摊开。普通用户需要的是
    # 「我这条隧道通不通」，那由 /effective + /rules 回答；日志不在其中。
    # 原先这道门是 frp.view + 按规则名过滤行 —— 过滤是黑名单（认名字），
    # 换个代理名或换一套日志格式就会漏，不如直接不给。
    user: Dict[str, Any] = Depends(security.require_admin()),
) -> Dict[str, Any]:
    await frp.migrate_legacy()
    servers = await _load_servers()
    wanted = frp.normalise_server_id(server_id)
    server = next((s for s in servers if str(s.get("id")) == wanted), None)
    if server is None:
        server = servers[0] if servers else None
    if server is None:
        return {"logs": [], "server_id": "", "servers": []}
    rules = await _load_rules()
    return {
        "logs": _visible_logs(frp.read_logs(200, str(server.get("id"))), rules, None),
        "server_id": str(server.get("id")),
        "servers": [
            {"id": str(s.get("id")), "name": frp.server_label(s)} for s in servers
        ],
    }


# ===========================================================================
# 兼容期：旧 /api/frp/config 仍然返回合并视图，便于前端平滑过渡
# （建议下一个大版本删除）
# ===========================================================================
@router.get("/config")
async def legacy_config(
    user: Dict[str, Any] = Depends(security.require_permission(_PERM_VIEW)),
) -> Dict[str, Any]:
    """兼容旧前端：返回合并视图（服务端 + 进程），按当前用户可见范围过滤。"""
    await frp.migrate_legacy()
    servers = await _load_servers()
    server = servers[0] if servers else frp.normalise_server(None)
    rules = await _load_rules()
    username = _visible_username(user)
    scoped = await frp.annotate_rules(_scope_rules(rules, username))
    cfg = frp.effective_config(server, scoped, names=frp.proxy_names(rules))
    safe = dict(cfg)
    safe["token"] = ""
    is_admin = _is_admin(user)
    return {
        "config": safe,
        "token_set": bool(server.get("token")),
        # 旧前端会从这个合并视图里读日志；非管理员一律给空数组，语义与
        # /api/frp/logs（仅 admin）保持一致 —— 不能因为走兼容端点就绕过限制。
        "logs": (
            _visible_logs(frp.read_logs(150, str(server.get("id"))), rules, username)
            if is_admin
            else []
        ),
        **frp.status(cfg, str(server.get("id"))),
    }


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------
async def _restart_if_running() -> None:
    """frpc 在跑时改完规则立即重启（实现见 :func:`app.frp.restart_if_running`）。

    放在 frp 模块里是为了让「归属变更」也能复用同一段逻辑：改派会让某些规则
    失效，不重启的话那条隧道会一直跑到下一次手工重启为止。
    """
    await frp.restart_if_running()