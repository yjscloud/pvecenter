"""虚拟机 / 容器名称（主机名）的校验与规范化。

PVE 把虚拟机的 ``name`` 与容器的 ``hostname`` 都按 DNS 名称校验，不合法时只回
一句 ``name: invalid format - value does not look like a valid DNS name`` ——
对用户来说既看不懂，也不知道该怎么改。

这里在**下发命令之前**先按同一套规则挡住，并给出一句能照着做的提示：说明允许
的字符、连字符的限制，以及一个把输入自动收拾干净的示例（``codebuddy cli`` →
``codebuddy-cli``）。路由层只需调用 :func:`validate` / :func:`invalid_message`。
"""
from __future__ import annotations

import re
from typing import Optional

from . import i18n

#: PVE 对 ``name`` / ``hostname`` 的长度上限（与前端输入框一致）。
MAX_LENGTH = 63

#: 单个标签（点号分段）的规则：字母或数字开头结尾，中间可带连字符。
_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")

#: 规范化时要替换掉的字符：空白、中文、下划线、引号等一切「不属于 DNS 名称」
#: 的字符统一折成一个连字符。
_ILLEGAL_RUN_RE = re.compile(r"[^A-Za-z0-9.-]+")


def is_valid(value: str) -> bool:
    """这段文本能不能直接当 PVE 的虚拟机名 / 容器主机名。"""
    text = str(value or "").strip()
    if not text or len(text) > MAX_LENGTH:
        return False
    if text.startswith(".") or text.endswith(".") or ".." in text:
        return False
    return all(_LABEL_RE.match(label) for label in text.split("."))


def suggest(value: str, fallback: str = "vm-100") -> str:
    """把用户输入尽量收拾成一个合法的 DNS 名称，供提示里举例。

    只做「能看懂、能直接用」的轻度规范化：空白与特殊字符换成连字符，连续的
    连字符 / 点号合并，去掉首尾的连字符与点号。全部字符都非法时回落到
    ``fallback``（通常是 ``vm-<vmid>`` / ``ct-<vmid>``）。
    """
    text = str(value or "").strip()
    text = _ILLEGAL_RUN_RE.sub("-", text)
    text = re.sub(r"-{2,}", "-", text)
    text = re.sub(r"-*\.-*", ".", text)
    text = re.sub(r"\.{2,}", ".", text)
    text = text[:MAX_LENGTH]

    labels = []
    for label in text.split("."):
        cleaned = label.strip("-")
        if cleaned:
            labels.append(cleaned)
    text = ".".join(labels).strip("-.")[:MAX_LENGTH].strip("-.")
    return text or fallback


def invalid_message(value: str, label: str, fallback: str = "vm-100") -> str:
    """统一口径的友好提示：规则 + 自动规范化示例。"""
    return i18n.t(
        "guest.nameInvalid",
        value=str(value or "").strip(),
        label=label,
        suggestion=suggest(value, fallback),
    )


def validate(value: str, *, label: str, fallback: str = "vm-100") -> str:
    """校验并返回去空白后的名称；不合法时抛 ``ValueError``（文案可直接展示）。"""
    text = str(value or "").strip()
    if is_valid(text):
        return text
    raise ValueError(invalid_message(text, label, fallback))


def _fallback(prefix: str, vmid: Optional[int]) -> str:
    return f"{prefix}-{int(vmid)}" if vmid else f"{prefix}-100"


def vm_name_error(value: str, vmid: Optional[int] = None) -> str:
    """虚拟机名称不合法时的统一提示（执行用户可照着改）。"""
    return invalid_message(
        value,
        i18n.pick("虚拟机名称", "VM name"),
        fallback=_fallback("vm", vmid),
    )


def validate_vm(value: str, vmid: Optional[int] = None) -> str:
    """创建 / 克隆 / 导入虚拟机的 ``name`` 校验；不合法抛 ``ValueError``。"""
    try:
        return validate(
            value,
            label=i18n.pick("虚拟机名称", "VM name"),
            fallback=_fallback("vm", vmid),
        )
    except ValueError:
        raise ValueError(vm_name_error(value, vmid)) from None


def ct_name_error(value: str, vmid: Optional[int] = None) -> str:
    """容器主机名不合法时的统一提示。"""
    return invalid_message(
        value,
        i18n.pick("容器主机名", "container hostname"),
        fallback=_fallback("ct", vmid),
    )


def validate_ct(value: str, vmid: Optional[int] = None) -> str:
    """创建 / 克隆容器的 ``hostname`` 校验；不合法抛 ``ValueError``。"""
    try:
        return validate(
            value,
            label=i18n.pick("容器主机名", "container hostname"),
            fallback=_fallback("ct", vmid),
        )
    except ValueError:
        raise ValueError(ct_name_error(value, vmid)) from None
