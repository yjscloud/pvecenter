"""P0-16：漏网点扫描的回归测试。

两道断言缺一不可：
1. 真实路由目录扫出来必须是 0 —— 有漏网就红；
2. 扫描器本身必须**抓得住**漏网 —— 否则第 1 条随时可能因为规则失效而变成
   「永远绿」，那比没有这条测试更糟。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "scan_scope_coverage.py"


def _load():
    spec = importlib.util.spec_from_file_location("scan_scope_coverage", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


SCANNER = _load()


def test_no_missing_scope_in_routers():
    findings = SCANNER.scan()
    assert findings == [], (
        "以下端点会返回资源列表，但调用链里没有任何可见范围判断，"
        "也没有在 scripts/scan_scope_coverage.py 的 ALLOW 里登记理由：\n  "
        + "\n  ".join(findings)
    )


def _scan_source(tmp_path: Path, source: str):
    (tmp_path / "sample.py").write_text(source, encoding="utf-8")
    return SCANNER.scan(tmp_path)


def test_scanner_catches_unguarded_list_endpoint(tmp_path: Path):
    source = '''
from fastapi import APIRouter
from typing import List, Dict, Any

router = APIRouter()


@router.get("/things")
async def list_things() -> List[Dict[str, Any]]:
    return await fetch_all_things()
'''
    findings = _scan_source(tmp_path, source)
    assert findings and "list_things" in findings[0]


def test_scanner_accepts_delegated_guard(tmp_path: Path):
    """委派给本模块 helper 也算覆盖（list_vms -> collect_vms 那种写法）。"""
    source = '''
from fastapi import APIRouter
from typing import List, Dict, Any
from .. import security

router = APIRouter()


async def _collect(user) -> List[Dict[str, Any]]:
    scope = await security.visible_owners(user)
    return await rows(scope)


@router.get("/things")
async def list_things(user) -> List[Dict[str, Any]]:
    return await _collect(user)
'''
    assert _scan_source(tmp_path, source) == []


def test_scanner_accepts_dependency_injection(tmp_path: Path):
    """单资源端点靠路由级依赖注入把关，不该被当成漏网。"""
    source = '''
from fastapi import APIRouter, Depends
from typing import List, Dict, Any
from ..guestguard import require_vm_access

router = APIRouter()


@router.get("/things/{vmid}")
async def list_things(vmid: int, guest=Depends(require_vm_access)) -> List[Dict[str, Any]]:
    return await rows(guest)
'''
    assert _scan_source(tmp_path, source) == []


@pytest.mark.parametrize("allowed", [("vms.py", "list_vms")])
def test_allowlist_entries_are_documented(allowed):
    """白名单条目必须写明理由 —— 空理由等于没有审计记录。"""
    reason = SCANNER.ALLOW[allowed]
    assert reason and len(reason) >= 8
