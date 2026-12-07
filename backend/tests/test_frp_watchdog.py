"""内网穿透（frpc）的「停止后自动拉起」看护。

覆盖四条边界：

* 开关没开 / 进程还在跑 —— 都不该动手；
* 进程不在 —— 拉起一次，并把痕迹写进日志（用户要能看见它崩过）；
* 拉起失败 —— 要抛出去让调度器把作业标成 error，并且**退避**：配置填错时
  每个周期拉一次又崩一次，只会把日志刷爆、把真正的报错淹掉；
* 开关的持久化：手写的取值要能被读回来（面板重启后仍记得）。

不依赖 MySQL 与真实的 frpc 进程：``store`` 与 ``start`` 都打桩。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import frp  # noqa: E402


class _FakeStore:
    """内存版 settings，验证开关的写入 / 读回。"""

    def __init__(self) -> None:
        self.values: Dict[str, str] = {}

    async def get_setting(self, key: str, default=None):
        return self.values.get(key, default)

    async def set_setting(self, key: str, value: str) -> None:
        self.values[key] = value


@pytest.fixture
def fake(monkeypatch):
    store = _FakeStore()
    monkeypatch.setattr(frp.store, "get_setting", store.get_setting)
    monkeypatch.setattr(frp.store, "set_setting", store.set_setting)

    state: Dict[str, Any] = {"running": False, "starts": 0, "fail": False, "logs": []}
    monkeypatch.setattr(frp, "is_running", lambda: state["running"])
    async def _effective() -> Dict[str, Any]:
        return {"server_addr": "x", "proxies": [{}]}

    monkeypatch.setattr(frp, "effective", _effective)
    monkeypatch.setattr(
        frp, "start", lambda _cfg: _start(state),
    )
    monkeypatch.setattr(frp, "_log", lambda line: state["logs"].append(line))
    monkeypatch.setattr(frp, "_reap", lambda: None)
    # 每个用例都从「没失败过」开始，退避状态不跨用例。
    # 退避现在按服务端分开记（见 frp._failures_by_server），没有配置服务端时
    # 走的是 default 那条旧路径，所以清空这两个字典即可。
    frp._failures_by_server.clear()
    frp._next_attempt_by_server.clear()
    return state


def _start(state: Dict[str, Any]) -> None:
    state["starts"] += 1
    if state["fail"]:
        raise frp.FrpError("连不上服务端")
    state["running"] = True


class TestToggle:
    def test_round_trip(self, fake) -> None:
        assert asyncio.run(frp.auto_restart_enabled()) is False, "缺省应当关闭"
        asyncio.run(frp.set_auto_restart(True))
        assert asyncio.run(frp.auto_restart_enabled()) is True
        asyncio.run(frp.set_auto_restart(False))
        assert asyncio.run(frp.auto_restart_enabled()) is False

    def test_accepts_common_truthy_spellings(self, fake) -> None:
        """手写进去的值（运维直接改库）也要认。"""
        asyncio.run(frp.store.set_setting(frp.AUTOSTART_KEY, "true"))
        assert asyncio.run(frp.auto_restart_enabled()) is True
        asyncio.run(frp.store.set_setting(frp.AUTOSTART_KEY, "0"))
        assert asyncio.run(frp.auto_restart_enabled()) is False


class TestWatchdog:
    def test_does_nothing_when_disabled(self, fake) -> None:
        """开关没开就别碰进程 —— 用户手动停掉之后不该被拉起来。"""
        result = asyncio.run(frp.watchdog())
        assert result["action"] == "skipped"
        assert fake["starts"] == 0

    def test_does_nothing_while_running(self, fake) -> None:
        asyncio.run(frp.set_auto_restart(True))
        fake["running"] = True
        result = asyncio.run(frp.watchdog())
        assert result["action"] == "running"
        assert fake["starts"] == 0, "已经在跑就别再拉一个"

    def test_restarts_when_stopped(self, fake) -> None:
        asyncio.run(frp.set_auto_restart(True))
        result = asyncio.run(frp.watchdog())
        assert result["action"] == "restarted"
        assert fake["starts"] == 1
        # 拉起这件事要写进日志：否则用户只看到进程在跑，不知道它崩过
        assert any("自动拉起" in line for line in fake["logs"])

    def test_failure_backs_off(self, fake, monkeypatch) -> None:
        """拉不起来要记失败并退避，下一个周期先别急着再试。

        单台失败**不再整轮抛异常**：一个作业里排着多台服务端，抛出去会让排在
        后面、本来正常的那些完全轮不到。失败通过返回值里的 ``failed`` 报出来，
        调度器照旧能看到这一轮没成功。
        """
        asyncio.run(frp.set_auto_restart(True))
        fake["fail"] = True

        result = asyncio.run(frp.watchdog())
        assert result["action"] == "failed"
        assert result["servers"] == ["default"]
        assert fake["starts"] == 1

        # 立刻再跑一轮：应当命中退避，**不再**尝试
        result = asyncio.run(frp.watchdog())
        assert result["action"] == "backoff"
        assert fake["starts"] == 1, "退避期内不该重复拉起"
        assert any("失败" in line for line in fake["logs"])

    def test_success_resets_the_backoff(self, fake, monkeypatch) -> None:
        """先失败再成功：退避要复位，否则一次失败会把看护拖成长时间不干活。"""
        asyncio.run(frp.set_auto_restart(True))
        fake["fail"] = True
        asyncio.run(frp.watchdog())

        fake["fail"] = False
        frp._next_attempt_by_server.clear()  # 假装退避期已过
        result = asyncio.run(frp.watchdog())
        assert result["action"] == "restarted"
        assert fake["starts"] == 2

        # 复位之后：再停一次应当能立刻拉起，而不是卡在退避里
        fake["running"] = False
        result = asyncio.run(frp.watchdog())
        assert result["action"] == "restarted"
        assert fake["starts"] == 3


class TestLogSummary:
    """卡片上的「最近错误」只看**本次启动之后**。

    历史缺陷：日志是追加写的，几个月前那次配置写错报的 ``no route to host``
    会一直躺在文件里。抓「最后一条 [W]/[E]」就把一条早就解决的历史故障顶到
    卡片上，看着像当前还有问题。
    """

    @staticmethod
    def _write(tmp_path, monkeypatch, body: str):
        log_path = tmp_path / "frpc.log"
        log_path.write_text(body, encoding="utf-8")
        monkeypatch.setattr(
            frp,
            "_server_paths",
            lambda _sid: (tmp_path / "frpc.toml", log_path, tmp_path / "frpc.pid"),
        )
        return log_path

    def test_ignores_errors_before_the_last_start(self, tmp_path, monkeypatch) -> None:
        today = frp.time.strftime("%Y-%m-%d")
        self._write(
            tmp_path,
            monkeypatch,
            "\n".join(
                [
                    "=== 启动 2026-01-01 08:00:00 ===",
                    "2026-01-01 08:00:01.000 [W] [client/service.go:380] "
                    "connect to server error: dial tcp 10.0.0.9:7000: connect: no route to host",
                    "=== 启动 " + today + " 22:00:00 ===",
                    today + " 22:00:01.000 [I] [client/service.go:389] login to server success",
                ]
            ),
        )
        summary = frp.log_summary("default")
        assert summary["last_error"] == "", "上次启动的旧报错不该顶到卡片上"

    def test_reports_error_from_current_run(self, tmp_path, monkeypatch) -> None:
        today = frp.time.strftime("%Y-%m-%d")
        self._write(
            tmp_path,
            monkeypatch,
            "\n".join(
                [
                    "=== 启动 2026-01-01 08:00:00 ===",
                    "2026-01-01 08:00:01.000 [W] [client/service.go:380] connect to server error",
                    "=== 启动 " + today + " 22:00:00 ===",
                    today + " 22:00:01.000 [W] [client/control.go:172] "
                    "[abc] [admin_x] start error: proxy [admin_x] already exists",
                ]
            ),
        )
        summary = frp.log_summary("default")
        # 时间戳、级别、Go 源文件行号、run id 一律剥掉，只留能读懂的那一句
        assert summary["last_error"] == (
            "start error: proxy [admin_x] already exists"
        )

    def test_restarts_count_covers_the_whole_day(self, tmp_path, monkeypatch) -> None:
        """重启次数是全天累计，不受「本次启动」划界影响。"""
        today = frp.time.strftime("%Y-%m-%d")
        self._write(
            tmp_path,
            monkeypatch,
            "\n".join(
                [
                    today + " 09:00:00 [看护] 检测到 frpc 已停止，已自动拉起",
                    "=== 启动 " + today + " 22:00:00 ===",
                    today + " 22:00:05 [看护] 检测到 frpc 已停止，已自动拉起",
                    "2020-01-01 09:00:00 [看护] 检测到 frpc 已停止，已自动拉起",
                ]
            ),
        )
        summary = frp.log_summary("default")
        assert summary["restarts_today"] == 2, "只数今天，且跨启动累计"

    def test_clears_connection_error_after_relogin(self, tmp_path, monkeypatch) -> None:
        """一次网络抖动后 frpc 自己重连成功，就不该再顶着「当前故障」。

        现场：凌晨运营商重拨，03:00:49 报 ``network is unreachable``，
        03:00:54 ``login to server success`` —— 卡片却红了一整天。
        """
        today = frp.time.strftime("%Y-%m-%d")
        self._write(
            tmp_path,
            monkeypatch,
            "\n".join(
                [
                    "=== 启动 " + today + " 03:00:30 ===",
                    today + " 03:00:49.955 [W] [client/service.go:380] "
                    "connect to server error: dial tcp 42.194.184.49:7001: "
                    "connect: network is unreachable",
                    today + " 03:00:54.404 [I] [client/service.go:389] "
                    "login to server success, get run id [4119375eda0a5694]",
                ]
            ),
        )
        assert frp.log_summary("default")["last_error"] == ""

    def test_keeps_connection_error_that_never_recovered(
        self, tmp_path, monkeypatch
    ) -> None:
        today = frp.time.strftime("%Y-%m-%d")
        self._write(
            tmp_path,
            monkeypatch,
            "\n".join(
                [
                    "=== 启动 " + today + " 03:00:30 ===",
                    today + " 03:00:49.955 [W] [client/service.go:380] "
                    "connect to server error: dial tcp 10.0.0.9:7000: connect: no route to host",
                ]
            ),
        )
        assert "no route to host" in frp.log_summary("default")["last_error"]

    def test_other_proxy_success_does_not_clear_the_failed_one(
        self, tmp_path, monkeypatch
    ) -> None:
        """一个代理起不来，不能靠另一个代理的成功日志洗白。"""
        today = frp.time.strftime("%Y-%m-%d")
        self._write(
            tmp_path,
            monkeypatch,
            "\n".join(
                [
                    "=== 启动 " + today + " 03:00:30 ===",
                    today + " 03:00:31.000 [W] [client/control.go:172] [abc] "
                    "[tunnel-a] start error: proxy [tunnel-a] already exists",
                    today + " 03:00:31.200 [I] [client/control.go:174] [abc] "
                    "[tunnel-b] start proxy success",
                ]
            ),
        )
        assert frp.log_summary("default")["last_error"] == (
            "start error: proxy [tunnel-a] already exists"
        )

    def test_same_proxy_success_clears_its_own_error(
        self, tmp_path, monkeypatch
    ) -> None:
        today = frp.time.strftime("%Y-%m-%d")
        self._write(
            tmp_path,
            monkeypatch,
            "\n".join(
                [
                    "=== 启动 " + today + " 03:00:30 ===",
                    today + " 03:00:31.000 [W] [client/control.go:172] [abc] "
                    "[tunnel-a] start error: proxy [tunnel-a] already exists",
                    today + " 03:00:33.000 [I] [client/control.go:174] [abc] "
                    "[tunnel-a] start proxy success",
                ]
            ),
        )
        assert frp.log_summary("default")["last_error"] == ""

    def test_stale_error_is_ignored_while_process_runs(
        self, tmp_path, monkeypatch
    ) -> None:
        """进程在跑、报错却早就没人刷新：说明连接是通的，别拿旧账当现状。"""
        monkeypatch.setattr(frp, "is_running", lambda *_a, **_k: True)
        self._write(
            tmp_path,
            monkeypatch,
            "\n".join(
                [
                    "=== 启动 2020-01-01 08:00:00 ===",
                    "2020-01-01 08:00:01.000 [W] [client/service.go:380] "
                    "connect to server error: dial tcp 10.0.0.9:7000: connect: no route to host",
                ]
            ),
        )
        assert frp.log_summary("default")["last_error"] == ""

    def test_stale_error_is_kept_while_process_is_down(
        self, tmp_path, monkeypatch
    ) -> None:
        """进程没在跑时不套用时间窗口：这条报错正是它停下来的原因。"""
        monkeypatch.setattr(frp, "is_running", lambda *_a, **_k: False)
        self._write(
            tmp_path,
            monkeypatch,
            "\n".join(
                [
                    "=== 启动 2020-01-01 08:00:00 ===",
                    "2020-01-01 08:00:01.000 [W] [client/service.go:380] "
                    "connect to server error: dial tcp 10.0.0.9:7000: connect: no route to host",
                ]
            ),
        )
        assert "no route to host" in frp.log_summary("default")["last_error"]



class TestSingleProcessPerServer:
    """同一份配置上只能有一个 frpc。

    历史缺陷：``start`` 没有互斥，HTTP 处理、看护与「改规则后重启」并发进入时，
    每个调用都在 pid 文件写回之前通过 ``is_running`` 判定「没在跑」，于是同一个
    ``frpc.toml`` 被 Popen 了好几份。多个 frpc 连同一台 frps 会争抢同名代理，
    日志里只剩 ``proxy already exists``，看上去像隧道一直连不上。
    """

    def test_locks_are_per_server_and_stable(self) -> None:
        assert frp._lock_for("a") is frp._lock_for("a")
        assert frp._lock_for("a") is not frp._lock_for("b")

    def test_start_holds_the_lock_across_spawn(self, tmp_path, monkeypatch) -> None:
        """``start`` 必须真正持锁：同一台服务端同时只能有一个调用在「写配置 → Popen」。

        这直接验证互斥本身（而不是「两次调用都 spawn 了」—— 没有锁时那也是成立的）。
        并发进来的两个调用若各拿一把锁，计数会看到 2 个同时持锁者。
        """
        import threading

        config_path = tmp_path / "frpc.toml"
        monkeypatch.setattr(
            frp,
            "_server_paths",
            lambda _sid: (config_path, tmp_path / "frpc.log", tmp_path / "frpc.pid"),
        )
        monkeypatch.setattr(frp, "frpc_binary", lambda: "/bin/true")
        monkeypatch.setattr(frp, "_kill_strays", lambda *_a, **_k: 0)
        monkeypatch.setattr(frp.time, "sleep", lambda _s: None)

        class _CountingLock:
            """记录「当前有几个线程在锁内」，用来证明互斥真的生效。"""

            def __init__(self, lock) -> None:
                self._lock = lock
                self.inside = 0
                self.peak = 0
                self.acquired = 0
                self._guard = threading.Lock()

            def __enter__(self):
                self._lock.acquire()
                with self._guard:
                    self.inside += 1
                    self.acquired += 1
                    self.peak = max(self.peak, self.inside)
                return self

            def __exit__(self, *_exc) -> None:
                with self._guard:
                    self.inside -= 1
                self._lock.release()

        counted = _CountingLock(threading.RLock())
        monkeypatch.setattr(frp, "_lock_for", lambda _sid: counted)

        order: List[str] = []
        real_popen = frp.subprocess.Popen

        def fake_popen(*_args, **_kwargs):
            order.append("spawn")
            return real_popen(["/bin/sleep", "0.4"])

        monkeypatch.setattr(frp.subprocess, "Popen", fake_popen)
        cfg = {
            "server_addr": "x",
            "server_port": 7000,
            "token": "",
            "proxies": [
                {
                    "name": "a",
                    "type": "tcp",
                    "local_ip": "127.0.0.1",
                    "local_port": 80,
                    "remote_port": 40000,
                }
            ],
        }

        threads = [threading.Thread(target=lambda: frp.start(cfg, "s1")) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert counted.acquired == 3, "每次 start 都应当持锁"
        assert counted.peak == 1, "同一台服务端上不允许两个 start 同时进入临界区"
        assert order == ["spawn"] * 3, "三个调用各拉起一次（旧进程先被停掉）"
        assert (tmp_path / "frpc.pid").read_text().strip().isdigit()
        frp.stop("s1")


def _async_return(value: Any):
    """把常量包成 async 函数，给 ``monkeypatch.setattr`` 当替换品。"""

    async def _call(*_args, **_kwargs):
        return value

    return _call


class TestPerServerBackoff:
    """退避按服务端分开算。

    历史缺陷：``_failures`` / ``_next_attempt_at`` 是全局的，一台连不上 frps
    进入 15 分钟退避后，另一台本来正常的服务端也被同一个截止时间拦住 ——
    界面上就是「一台在跑、另一台怎么点都不起来」，而日志里除了那条失败的
    什么都看不到。
    """

    @staticmethod
    def _servers(monkeypatch, states):
        """两台服务端；``states`` 决定各自拉起来是成功还是失败。"""
        monkeypatch.setattr(
            frp,
            "load_servers",
            _async_return(
                [
                    {"id": "a", "name": "A", "server_addr": "a", "server_port": 7000,
                     "public_addr": "", "token": "", "open_to_all": True,
                     "allowed_users": [], "allowed_tenants": []},
                    {"id": "b", "name": "B", "server_addr": "b", "server_port": 7000,
                     "public_addr": "", "token": "", "open_to_all": True,
                     "allowed_users": [], "allowed_tenants": []},
                ]
            ),
        )
        monkeypatch.setattr(frp, "load_rules", _async_return([]))
        monkeypatch.setattr(frp, "annotate_rules", _async_return([]))
        monkeypatch.setattr(frp, "proxy_names", lambda _rules: {})
        monkeypatch.setattr(
            frp,
            "effective_config",
            lambda server, _rules, names=None: {
                "server_addr": server["server_addr"],
                "proxies": [{"name": server["id"]}],
            },
        )
        monkeypatch.setattr(frp, "is_running", lambda _sid: False)
        monkeypatch.setattr(frp, "_reap", lambda _sid=None: None)
        monkeypatch.setattr(frp, "_log", lambda *_a, **_k: None)

        started: List[str] = []

        def _start(_cfg, sid):
            started.append(sid)
            if states.get(sid):
                raise frp.FrpError("连不上服务端")

        monkeypatch.setattr(frp, "start", _start)
        frp._failures_by_server.clear()
        frp._next_attempt_by_server.clear()
        return started

    def test_one_failure_does_not_block_the_other(self, fake, monkeypatch) -> None:
        started = self._servers(monkeypatch, {"a": True, "b": False})
        asyncio.run(frp.set_auto_restart(True))

        result = asyncio.run(frp.watchdog())
        assert started == ["a", "b"], "失败的那台不该让后面的服务端轮不到"
        assert result["action"] == "restarted"
        assert result["servers"] == ["B"]
        assert result["failed"] == ["A"]
        # 只有失败的那台进退避
        assert "a" in frp._next_attempt_by_server
        assert "b" not in frp._next_attempt_by_server

    def test_retry_only_touches_the_failed_server(self, fake, monkeypatch) -> None:
        started = self._servers(monkeypatch, {"a": True, "b": False})
        asyncio.run(frp.set_auto_restart(True))
        asyncio.run(frp.watchdog())
        started.clear()

        # 第二轮：a 还在退避期，只该尝试 b（这一轮 b 也失败）
        asyncio.run(frp.watchdog())
        assert started == ["b"], "退避中的服务端不该被反复拉起，另一台仍要照常尝试"

    def test_all_running_returns_running(self, fake, monkeypatch) -> None:
        started = self._servers(monkeypatch, {})
        monkeypatch.setattr(frp, "is_running", lambda _sid: True)
        asyncio.run(frp.set_auto_restart(True))
        result = asyncio.run(frp.watchdog())
        assert result["action"] == "running"
        assert started == []
