"""漏网点扫描：找「会返回资源列表、却没有任何可见范围判断」的端点。

背景
----
多租户改造里最容易漏的不是「写错判定」，而是**新加一个列表接口时压根没写判定**。
这类洞在代码评审里很难靠眼睛发现（函数体往往只有三五行，看起来都差不多），
上线后表现为「某个页面上，普通用户能看到别人的机器 / 备份 / 任务」。

所以这里用静态扫描把它变成一条会红的规则：每个返回列表的端点，要么在自己的
调用链里引用过可见性函数，要么在 :data:`ALLOW` 里显式登记「设计上就是全局的」。

判定口径
--------
1. **候选端点**：``@router.get/post/...`` 装饰的函数，且返回注解含 ``List``/``list``。
2. **引用来源**（任一即算已覆盖）：

   * 函数体直接引用（``security.visible_owners(...)``、``ownership.*``、
     ``guestguard.*`` 等，见 :data:`SCOPE_NAMES`）；
   * 路由依赖注入：``Depends(require_vm_access(...))`` 这类守卫；
   * **委派**：函数体调用本模块的其它函数 / 本模块的辅助函数（递归三层），
     例如 ``list_vms -> collect_vms -> security.visible_owners``。

   只看函数体会把「依赖注入」和「委派给 helper」全判成漏网，那 90% 是误报，
   规则很快就没人看了。

用法
----
    .venv/bin/python backend/scripts/scan_scope_coverage.py        # 人读
    .venv/bin/python backend/scripts/scan_scope_coverage.py --quiet # 只输出结论

退出码：0 = 无漏网；1 = 有漏网。CI 与 ``tests/test_scope_coverage.py`` 都会跑它。
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Set, Tuple

ROUTERS_DIR = Path(__file__).resolve().parent.parent / "app" / "routers"

#: 出现任何一个就认为「这个端点感知了可见范围 / 归属」。
SCOPE_NAMES = {
    # 可见范围
    "visible_owner",
    "visible_owners",
    "scoped_username",
    "scoped_usernames",
    "scope_key",
    "visible_rules",
    "visible_active",
    "visible_sites",
    "visible_to",
    # 归属
    "ownership",
    "list_owned",
    "list_owned_multi",
    "list_owned_guests",
    "owners_map",
    "owners_map_for",
    "guest_owners_map",
    "get_owner",
    "get_owner_for",
    "vm_owner_from",
    "identity_index",
    "sees",
    # 对象级守卫 / 区域 / 租户 / 节点范围
    "guestguard",
    "require_guest_object",
    "require_guest_object_if_owned",
    "can_see_guest",
    "node_visibility",
    "hostscope",
    "task_scope",
    "region_in_scope",
    "ensure_region_allowed",
    "tenant_of",
    "is_tenant_admin",
    "ensure_same_tenant",
    "ensure_can_manage_account",
    "ensure_can_assign_role",
    "ensure_can_assign_in_tenant",
    "require_vm_access",
    "require_ct_access",
    "require_container_access",
    "assert_host_access",
}

#: 设计上就是全局的端点（每条都必须写清理由 —— 这个注释就是审计记录）。
ALLOW: Dict[Tuple[str, str], str] = {
    ("cluster.py", "cluster_resources"): "基础设施视图：节点 / 存储 / 网络 / SDN 没有归属维度",
    ("cluster.py", "connections_status"): "连接健康度：返回的是连接本身，不是客户机资源",
    ("cluster.py", "node_rrddata"): "节点级读数：节点可见性由 node_visibility 在别处收敛，本接口只给曲线",
    ("cluster.py", "node_network"): "节点网络：节点级基础设施，没有归属维度",
    ("cluster.py", "cluster_pools"): "资源池清单：集群级组织视图，池本身没有归属维度（池内成员由机器接口按归属裁剪）",
    ("config.py", "list_register_codes"): "注册码：管理员专属端点（require_permission 已收口）",
    ("config.py", "get_faq"): "FAQ 配置：全局文案，无归属",
    ("config.py", "put_faq"): "FAQ 配置：全局文案，无归属",
    ("config.py", "delete_faq"): "FAQ 配置：全局文案，无归属",
    ("firewall.py", "list_rules"): "单机 / 集群防火墙规则：单机侧由 require_*_access 依赖注入把关",
    ("firewall.py", "list_groups"): "防火墙安全组：集群级对象，只有管理员能写，读为全局定义",
    ("firewall.py", "list_group_rules"): "防火墙安全组规则：同上，集群级定义",
    ("firewall.py", "list_ipsets"): "防火墙 IP 集：集群级定义，同上",
    ("firewall.py", "list_templates"): "防火墙模板：集群级定义，同上",
    ("health.py", "node_disks_health"): "宿主机磁盘健康：节点级数据，可见性由 node_visibility 收口",
    ("health.py", "node_zfs_pools"): "宿主机 ZFS：节点级数据，同上",
    ("lxc.py", "list_container_templates"): "系统模板清单：模板对所有有权建机的人可见",
    ("lxc.py", "get_container_pending"): "单容器待生效配置：路由级 require_container_access 依赖注入",
    ("lxc.py", "get_container_rrddata"): "单容器读数：同上，依赖注入把关",
    ("network.py", "list_network"): "节点网络对象：节点级基础设施，没有归属维度",
    ("pbs.py", "list_config"): "PBS 配置：管理员专属，边界见 docs/归属与安全数据边界.md",
    ("pbs.py", "save_config"): "PBS 配置写入：管理员专属",
    ("pbs.py", "pause_connection"): "连接暂停：管理员专属",
    ("roles.py", "permission_catalog"): "权限目录：静态常量，无资源",
    ("roles.py", "list_roles"): "角色清单：按租户裁剪在 store.list_roles(tenant_id=...) 里做（全局角色对所有租户可见）",
    ("storages.py", "list_storages"): "存储池清单：集群级容量视图，存储本身没有归属维度",
    ("storages.py", "pbs_summary"): "PBS 概览：管理员视图，归档按归属在备份域裁剪",
    ("storages.py", "storage_content"): "存储内容：ISO / 模板为全局共享，备份归档在 backups 域按归属过滤",
    ("storages.py", "list_isos"): "ISO 清单：全局共享介质",
    ("tasks.py", "get_task_log"): "任务日志：由 task_scope 的 GuestScope 过滤（helper 内），本端点只做透传",
    ("templates.py", "list_templates"): "模板清单：模板对有权建机的人全局可见；导入镜像的归属过滤在 templates.py 内部",
    ("templates.py", "list_ct_system_templates"): "系统模板清单：同上",
    ("users.py", "list_regions"): "区域名清单：连接标签的投影，不含账号或资源数据",
    ("vms.py", "list_vms"): "委派：collect_vms 内部按 visible_owners 过滤",
    ("vms.py", "get_vm_pending"): "单机待生效配置：路由级 require_vm_access 依赖注入",
    ("vms.py", "get_vm_rrddata"): "单机读数：同上",
    ("vms.py", "get_agent_network"): "单机 guest agent 网络：同上",
    ("vms.py", "list_snapshots"): "委派：_filter_snapshots 内部按 visible_owners 过滤",
}

DEPT_ROOTS = ("get", "post", "put", "patch", "delete")
MAX_DEPTH = 3


def _names(node: ast.AST) -> Set[str]:
    out: Set[str] = set()
    for item in ast.walk(node):
        if isinstance(item, ast.Name):
            out.add(item.id)
        elif isinstance(item, ast.Attribute):
            out.add(item.attr)
    return out


def _is_route(decorator: ast.AST) -> bool:
    return (
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr in DEPT_ROOTS
    )


def _returns_list(node: ast.AST) -> bool:
    ann = node.returns
    if ann is None:
        return False
    text = ast.unparse(ann)
    return "List" in text or "list" in text


def scan(directory: Path = ROUTERS_DIR) -> List[str]:
    """返回漏网点清单（``文件:行 函数名``）；空列表 = 无漏网。"""
    findings: List[str] = []
    files = sorted(directory.glob("*.py"))
    for path in files:
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # 本模块的普通函数：用于识别「委派」（list_vms -> collect_vms -> ...）
        local_funcs = {
            node.name: node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not any(_is_route(d) for d in node.decorator_list)
        }
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any(_is_route(d) for d in node.decorator_list):
                continue
            if not _returns_list(node):
                continue
            if (path.name, node.name) in ALLOW:
                continue

            # 依赖注入（Depends(require_vm_access(...)) 之类）也算覆盖
            guarded = False
            for dec in node.decorator_list:
                for item in ast.walk(dec):
                    if isinstance(item, ast.Call) and _names(item) & {"Depends"}:
                        if _names(item) & SCOPE_NAMES:
                            guarded = True
            if guarded:
                continue
            if _covered(node, local_funcs, depth=0, seen=set()):
                continue
            findings.append(f"{path.name}:{node.lineno} {node.name}")
    return findings


def _covered(
    node: ast.AST, local_funcs: Dict[str, ast.AST], depth: int, seen: Set[str]
) -> bool:
    """函数体里是否（直接或经本模块 helper）引用过可见性函数。"""
    if _names(node) & SCOPE_NAMES:
        return True
    if depth >= MAX_DEPTH:
        return False
    called: Iterable[str] = {
        item.func.id
        for item in ast.walk(node)
        if isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
    }
    for name in called:
        if name in seen:
            continue
        target = local_funcs.get(name)
        if target is None:
            continue
        seen.add(name)
        if _covered(target, local_funcs, depth + 1, seen):
            return True
    return False


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="漏网点扫描（多租户可见范围）")
    parser.add_argument("--quiet", action="store_true", help="只输出结论")
    args = parser.parse_args(argv)

    findings = scan()
    if not args.quiet:
        print(f"扫描目录：{ROUTERS_DIR}")
        print(f"已登记的全局端点：{len(ALLOW)} 条（见 ALLOW 的注释）")
    if not findings:
        print("漏网点：0")
        return 0
    print(f"漏网点：{len(findings)}（每个都要么补可见性判断，要么在 ALLOW 里写明「设计上全局」）")
    for line in findings:
        print("  " + line)
    return 1


if __name__ == "__main__":
    sys.exit(main())
