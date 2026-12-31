"""名称（主机名）校验与规范化。

PVE 对虚拟机的 ``name`` 与容器的 ``hostname`` 都按 DNS 名称校验。这里覆盖
本地预校验的两件事：能不能用，以及不能用时给出的示例是否正确 —— 用户不该
再看到 ``value does not look like a valid DNS name``。

    ../.venv/bin/python -m pytest tests/test_guestname.py -v
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import guestname  # noqa: E402


class TestIsValid:
    @pytest.mark.parametrize(
        "value",
        ["web-01", "Web01", "api.example.com", "a", "a" * 63, "123"],
    )
    def test_accepts_dns_names(self, value: str) -> None:
        assert guestname.is_valid(value)

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "   ",
            "codebuddy cli",      # 空格
            "my_vm",              # 下划线
            "-leading",           # 以连字符开头
            "trailing-",          # 以连字符结尾
            "a..b",               # 连续点号
            ".start",             # 以点号开头
            "end.",               # 以点号结尾
            "中文名",             # 非 ASCII
            "a" * 64,             # 超过 63 个字符
        ],
    )
    def test_rejects_non_dns_names(self, value: str) -> None:
        assert not guestname.is_valid(value)


class TestSuggest:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("codebuddy cli", "codebuddy-cli"),
            ("my_vm!", "my-vm"),
            ("  Web-01  ", "Web-01"),
            ("-bad-", "bad"),
            ("a..b", "a.b"),
        ],
    )
    def test_normalizes_to_a_usable_name(self, value: str, expected: str) -> None:
        assert guestname.suggest(value) == expected

    def test_falls_back_when_everything_is_illegal(self) -> None:
        assert guestname.suggest("###", fallback="vm-100") == "vm-100"

    def test_suggestion_is_always_valid(self) -> None:
        for value in ["codebuddy cli", "###", "a" * 100, "....", "x_y-z"]:
            assert guestname.is_valid(guestname.suggest(value, fallback="vm-1"))


class TestValidate:
    def test_returns_trimmed_name(self) -> None:
        assert guestname.validate(" web-01 ", label="VM name") == "web-01"

    def test_error_message_explains_rules_and_suggests(self) -> None:
        with pytest.raises(ValueError) as caught:
            guestname.validate("codebuddy cli", label="VM name", fallback="vm-100")
        message = str(caught.value)
        assert "codebuddy cli" in message
        assert "codebuddy-cli" in message
        assert "63" in message


class TestVmAndCtHelpers:
    def test_validate_vm_trims_and_accepts(self) -> None:
        assert guestname.validate_vm(" web-01 ", vmid=105) == "web-01"

    def test_validate_vm_suggests_with_vmid_fallback(self) -> None:
        with pytest.raises(ValueError) as caught:
            guestname.validate_vm("###", vmid=105)
        assert "vm-105" in str(caught.value)

    def test_validate_ct_suggests_with_ct_fallback(self) -> None:
        with pytest.raises(ValueError) as caught:
            guestname.validate_ct("###", vmid=110)
        message = str(caught.value)
        assert "ct-110" in message
        assert "valid DNS name" not in message
