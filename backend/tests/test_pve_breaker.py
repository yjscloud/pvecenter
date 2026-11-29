"""PVE 连接熔断（P2-2）。

只测状态机：真实传输失败由 pve 客户端整体策略覆盖，这里把「连续失败到阈值
就快速失败、一次成功立刻恢复」钉死，避免以后把 4xx 也算进失败把正常连接熔断。
"""
from __future__ import annotations

from app import pve
from app.config import settings


def _key() -> str:
    return "https://pve-test.invalid:8006"


def test_breaker_opens_after_threshold_and_recovers(monkeypatch) -> None:
    pve.reset_breakers()
    monkeypatch.setattr(settings, "pve_breaker_failures", 2)
    monkeypatch.setattr(settings, "pve_breaker_window", 60)
    monkeypatch.setattr(settings, "pve_breaker_cooldown", 60)

    key = _key()
    assert pve.breaker_open(key) is False
    pve.breaker_failure(key)
    assert pve.breaker_open(key) is False
    pve.breaker_failure(key)
    assert pve.breaker_open(key) is True

    # 任何一次成功都立刻恢复：熔断只挡「连续失败」，不惩罚恢复中的连接
    pve.breaker_success(key)
    assert pve.breaker_open(key) is False


def test_failures_outside_window_do_not_accumulate(monkeypatch) -> None:
    pve.reset_breakers()
    monkeypatch.setattr(settings, "pve_breaker_failures", 2)
    monkeypatch.setattr(settings, "pve_breaker_window", 1)
    monkeypatch.setattr(settings, "pve_breaker_cooldown", 60)

    key = _key()
    pve.breaker_failure(key)
    state = pve._BREAKERS[key]
    # 把第一次失败挪到窗口之外，下一次失败应从 1 重新计数而不是直接熔断
    state["first"] = state["first"] - 5
    pve.breaker_failure(key)
    assert pve.breaker_open(key) is False


def test_reset_clears_everything(monkeypatch) -> None:
    pve.reset_breakers()
    monkeypatch.setattr(settings, "pve_breaker_failures", 1)
    monkeypatch.setattr(settings, "pve_breaker_cooldown", 60)
    pve.breaker_failure("https://a")
    assert pve.breaker_open("https://a") is True
    pve.reset_breakers()
    assert pve.breaker_open("https://a") is False
