"""面板测试用的 MySQL 测试库准备与清理。

面板只使用 MySQL，用例不能指向业务库，因此这里统一准备一个**独立的测试库**：

* 库名默认取 ``<DB_NAME>_test``，可用环境变量 ``TEST_DB_NAME`` 覆盖；
* 用 ``pytest -n 4`` 并行时，每个 worker 自动切到 ``<DB_NAME>_test_a`` /
  ``_b`` … 这样的独立分片库（见 :func:`_worker_shard_letter`）—— 共用一份库会
  因为会话级排它锁退化成串行，还会互相清表；分片库需预先建好，没有时可退回
  单一的 ``<DB_NAME>_test``（自动串行）；
* 连接参数复用 ``backend/.env`` 里的 ``DB_*``（测试库与业务库同实例）；
* 账号没有建库权限时，要求测试库已由 DBA 建好，否则直接 skip（不会碰业务库）；
* 每个用例开始前 drop 掉面板的全部表，应用启动时会按建表语句重建。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import warnings
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pymysql
import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")
# 后端拒绝用 admin123 之类弱口令创建管理员（见 store.init_db），
# 测试建号也要走强口令；用例里的登录口令统一从 settings 取。
os.environ.setdefault("ADMIN_PASSWORD", "Unit-Test-Admin-Pa55w0rd!")
# 生产 .env 多半开着 FORCE_HTTPS，而 TestClient 的请求来自 testclient（非回环）
# 且 scheme 是 http —— 不关掉的话会被中间件整体 308，用例全挂。强制跳转自身的
# 逻辑由 tests/test_security_config.py 直接驱动中间件覆盖。
os.environ["FORCE_HTTPS"] = "0"
# 二次确认（step-up）会拦下删虚拟机、建账号等写操作：端到端用例只验证业务
# 逻辑，默认关掉；它本身的实现由 tests/test_hardening.py::TestStepUp 专门覆盖。
os.environ["STEP_UP_REQUIRED"] = "0"
# 本机证书部署目录有白名单（见 app.certs.local_deploy_dir）：生产默认只放开
# /etc、/var/www 这类位置，避免拿到 cert.manage 就能往 /root/.ssh 写文件。
# 用例普遍把证书部署进 tmp_path（/tmp/...），这里**只在测试进程里**把系统临时
# 目录追加进允许根，生产默认值不受影响。
os.environ.setdefault("PC_CERT_DEPLOY_ROOTS", tempfile.gettempdir())

from app import database  # noqa: E402
from app.config import settings  # noqa: E402

# 用例直接 POST 登录，不逐张解验证码（验证码自身的用例会临时打开）
settings.login_captcha = False
# 自助注册的邮箱验证码同理：默认关掉，否则每个注册用例都要先收一封邮件。
# 这层机制本身由 tests/test_register_email_code.py 显式打开后专门覆盖。
settings.register_email_code = False

# ------------------------------------------------------------------ 密码哈希提速
# bcrypt 算一次约 200~250ms，而它出现在**每条用例的必经路径**上：init_db 建管理员、
# 每张用例里的每次登录、TOTP 恢复码（一次 10 个）、改密。3000 条用例累计下来是
# 几十分钟的纯等待。测试进程里把 cost 降到 4（≈1ms）——校验语义完全不变，
# cost 写在哈希串里，verify 照旧认；生产不受影响（app.store 里仍是 passlib 默认 12）。
from passlib.context import CryptContext  # noqa: E402

from app import store as _store  # noqa: E402

_store.pwd_context = CryptContext(
    schemes=["bcrypt"],
    bcrypt__rounds=int(os.environ.get("TEST_BCRYPT_ROUNDS", "4")),
    deprecated="auto",
)

# 各模块的建表语句覆盖的表
#
# rate_limits / refresh_tokens 也必须清：它们保存登录失败计数与服务端会话，
# 留着的话上一个用例的锁定与会话会串到下一个用例（表现为「第一次登录就 429」）。
TABLES = (
    "users",
    "roles",
    # 租户与用户组：不清的话上一条用例建的租户 / 组会出现在下一条用例的列表里，
    # 「默认租户唯一」「组内成员为空」这类断言会误判；默认租户由 init_db 重建。
    # 表名带 panel_ 前缀（见 app.tenants），避免误删共用实例上的同名表。
    "panel_tenants",
    "user_groups",
    "user_group_members",
    # 按作用域覆盖的配置（租户 > 全局）
    "panel_scoped_settings",
    "audit_log",
    "settings",
    # 模板上下线：不清的话上一条用例下线的模板会跟到下一条用例，
    # 「默认全部可见」这类断言就会误判。
    "template_visibility",
    "resource_owner",
    # 运维代管（P2-7）：与归属同源，留着会让下一条用例里的账号「凭空代管」别人的机器
    "resource_steward",
    # 按人分配的额度配置。不清的话上一条用例给某人设的额度会跟到下一条用例，
    # 「默认继承角色」「重置后回到不限」这类断言就会命中上一轮的残留。
    # scope_quota 是现在的读取源，user_quota 只作旧表兼容，两张都要清。
    "scope_quota",
    "user_quota",
    # 租户用量报表订阅：不清的话上一条用例建的订阅会在下一条用例里投递
    "usage_reports",
    # 额度模板：不清的话上一条用例存的模板会出现在下一条用例的下拉里
    "quota_templates",
    "password_reset",
    "alert_history",
    "alert_active",
    "cert_deploy_log",
    "rate_limits",
    "refresh_tokens",
    # SSH 安全的「已知 IP」与登录历史也必须清：留着的话上一个用例登录过的 IP
    # 在下一个用例里变成「已知」，陌生 IP 告警就再也测不出来。
    "ssh_login",
    "ssh_known_ip",
    # 受管主机：不清的话上一条用例加的主机会出现在下一条用例的 fleet 汇总里。
    "ssh_hosts",
    # 主机登录审计的导入游标：不清的话上一条用例已经把游标推后了，
    # 下一条用例就会「一条都导不进来」。
    "host_audit_cursor",
    # 受保护备份登记：不清的话上一条用例登记的备份会出现在下一条用例的清单里，
    # 「删除受保护备份被拦截」这类用例就会误判。
    "protected_backups",
    # 监控历史：不清的话上一条用例插的采样点会被下一条用例的历史查询读到，
    # 「空库查历史应为空」「按归属过滤」这类断言就会误判。
    "metrics_history",
    # 站内通知：不清的话上一条用例产生的未读消息会让下一条用例的未读数断言偏大。
    "notifications",
    # 个人 API Token：不清的话上一条用例签发的令牌会出现在下一条用例的列表里，
    # 更糟的是「配额已满」「吊销后 active 归零」这类断言会跟着误判。
    "api_tokens",
    # 信任设备：不清的话上一条用例签发的信任记录会让下一条用例的
    # 「登录仍需第二步」直接失败（第二步被信任设备跳过），而那种失败
    # 看起来像鉴权出了洞，排查方向会完全跑偏。
    "trusted_devices",
    # 用户界面偏好：不清的话上一条用例存的仪表盘布局会出现在下一条用例里，
    # 「新用户默认没有任何偏好」这类断言就会误判。
    "user_prefs",
    # 巡检快照 / 客户机 IP 落库 / 巡检租约：不清的话上一条用例写进去的快照会被
    # 下一条用例读到，「读接口只读快照」这类断言就会命中旧数据而不是桩。
    "inspection_host_report",
    "inspection_history",
    "guest_ip",
    # 面板发起的操作态（创建中 / 启动中 / 重启中）：不清的话上一条用例登记的
    # 操作会被下一条用例的列表读到，「没有操作时不显示徽标」的断言就会误判。
    "guest_operation",
    # IP 地址池的分配登记：不清的话上一条用例占住的地址会让下一条用例
    # 「池里应该有空闲地址」的断言命中残留登记。
    "ip_allocation",
    "inspection_lease",
    # 节点可见性：不清的话上一条用例把某节点设成受限，下一条用例里它就「凭空
    # 消失」，建机与节点列表的断言会跟着误判。
    "node_scope",
    # 一键接入注册码：不清的话上一条用例签发的码会出现在下一条用例的列表里，
    # 「签一张就能用一次」这类断言会被旧行干扰。
    "connection_register_codes",
    # 注册邮箱验证码：不清的话上一条用例的码还留在库里，会顶掉下一条用例新发的
    # 那条（同一邮箱只保留最新一条），校验结果全乱。
    "email_verification_codes",
)


@contextmanager
def _exclusive_db_lock(database_name: str) -> Iterator[None]:
    """同一时刻只允许一个 pytest 进程使用同一个测试库。

    没有这把锁时，两个 pytest 同时跑（IDE 里点一次、终端里又跑一次；上一轮还在
    退出时又重跑一遍）会互相清库：A 刚 ``init_db`` 建好表，B 的 ``clean_mysql_db``
    把表 drop 掉，A 紧接着读 ``information_schema`` 拿到空集合 → 去 ALTER 已经
    建好的列 → 报 ``1060 Duplicate column name``，看起来像迁移代码写错了，实际
    是两个进程在抢同一份库。锁按库名取，所以不同库的测试仍然可以并行。

    非 POSIX 平台没有 ``fcntl``，退化成不加锁（Windows 上开发时单进程跑即可）。
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - 非 POSIX
        yield
        return

    path = Path(tempfile.gettempdir()) / f"pvecenter-test-{database_name}.lock"
    handle = open(path, "w")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def connect(database_name: str | None = None):
    """连到测试实例（``database_name`` 为空时不指定库，用于建库）。"""
    return pymysql.connect(
        host=settings.db_host,
        port=int(settings.db_port),
        user=settings.db_user,
        password=settings.db_password,
        database=database_name,
        charset="utf8mb4",
        autocommit=True,
    )


def _prepare_database(conn, name: str):
    """确保库存在且能连上，返回 ``(是否可用, 最后一次错误)``。

    ``CREATE DATABASE IF NOT EXISTS`` 失败不算致命：多数部署里测试账号没有建库
    权限，库是 DBA 预先建好的 —— 以「能不能真的连上」为准，而不是以 DDL 有没有
    成功为准。
    """
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f"CREATE DATABASE IF NOT EXISTS `{name}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    except pymysql.MySQLError:
        pass
    try:
        probe = connect(name)
    except pymysql.MySQLError as exc:
        return False, exc
    probe.close()
    return True, None


#: 进程启动时的库名。``mysql_test_db`` 会把 ``settings.db_name`` 改写成测试库，
#: 之后再调 :func:`test_database_name` 拿到的就是改过的值，默认名会拼成
#: ``<库名>_test_test`` —— 与 ``_assert_is_test_database`` 的期望永远对不上，
#: 于是没设 ``TEST_DB_NAME`` 的机器上所有要库的用例都在 fixture 阶段报错。
#: 因此「原始库名」在 import 时就固定下来。
_BASE_DB_NAME = str(settings.db_name or "")


#: 预置的分片库后缀。约定是把 ``<DB_NAME>_test_a`` … ``_h`` 这 8 份库建好即
#: 可跑最多 8 个 worker；测试账号通常没有 ``CREATE DATABASE`` 权限，所以默认
#: 直接复用这组（:func:`mysql_test_db` 里会先探测，不可用则退回单一库）。
_SHARD_LETTERS = "abcdefgh"


def _worker_shard_letter() -> str:
    """xdist 并行时给每个 worker 选一份独立的分片库后缀。

    ``PYTEST_XDIST_WORKER`` 形如 ``gw0`` / ``gw1``，串行运行时为空。

    为什么必须按 worker 分库：:func:`mysql_test_db` 会为**整场会话**占一把按库名
    取的排它锁（见 :func:`_exclusive_db_lock`）。所有 worker 用同一个库名时，
    第一个 worker 拿锁后一直占到自己跑完，其余 worker 只能干等 —— 并行退化成
    串行，而且它们仍在同一个库里互相 drop 表，会报出「Duplicate column name」
    这种看起来像迁移写错的假故障。

    worker 数超过分片数时按下标取模复用：复用的两个 worker 会撞同一把锁而
    **串行**执行 —— 慢，但不会同时清表，结果仍然正确。
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER", "").strip()
    if not worker:
        return ""
    index = 0
    if worker.startswith("gw"):
        try:
            index = max(int(worker[2:]), 0)
        except ValueError:
            index = 0
    return f"_{_SHARD_LETTERS[index % len(_SHARD_LETTERS)]}"


def test_database_name() -> str:
    return os.environ.get("TEST_DB_NAME", "").strip() or (
        f"{_BASE_DB_NAME}_test{_worker_shard_letter()}"
    )


def _assert_is_test_database(name: str) -> None:
    """拒绝在**非测试库**上执行清库。

    ``settings.db_name`` 只在 :func:`mysql_test_db` 这个 session fixture 里被改写成
    ``<库名>_test``。任何**绕过 pytest** 的调用（``python -c "from tests.conftest
    import drop_all_tables; drop_all_tables()"``、临时脚本、交互式排查）拿到的都还是
    生产库名，而 ``drop_all_tables`` 一路 ``DROP TABLE`` 下去 —— 那是不可撤销的。

    所以这道校验不能只写在 fixture 里：函数自己必须认得出「我现在连的是不是测试库」，
    在真正执行之前。
    """
    expected = test_database_name()
    if name == expected:
        return
    raise RuntimeError(
        f"拒绝清空 {name!r}：它不是测试库（应为 {expected!r}）。\n"
        f"settings.db_name 只在 pytest 的 session fixture 里被改写成测试库；"
        f"在 fixture 之外调用本函数，拿到的是**生产库**名。\n"
        f"确实要清空生产库请显式设置环境变量：TEST_DB_NAME={name}"
    )


def drop_all_tables() -> None:
    """清空测试库：删掉面板的所有表，让下一个用例从零开始。"""
    _assert_is_test_database(settings.db_name)
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            for table in TABLES:
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`")
    finally:
        conn.close()
    # 限流/锁定在进程内还有一层「已知被锁」缓存，清库时一并丢掉，
    # 否则上一个用例的锁定会跟着缓存活到下一个用例。
    from app import throttle

    throttle.clear_cache()


def existing_tables(conn) -> list[str]:
    """测试库里现有的基础表名（排序后返回，保证清库顺序可复现）。"""
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT table_name FROM information_schema.tables"
            " WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE'"
        )
        return sorted(str(row[0]) for row in cursor.fetchall())


def delete_all_rows() -> None:
    """把测试库恢复成「空表」状态：保留表结构，只删数据。

    为什么不再逐表 DROP：``DROP`` 之后的 ``CREATE TABLE`` 与补列迁移要重跑一遍，
    实测单条用例光「删表 + 重建 28~34 张表」就要 2s 上下，而库里 3000 条用例大多
    都要清库 —— 这一项是整轮测试最大的成本。``DELETE`` 是纯行操作，空表上几乎
    零成本（实测 28 张表 <15ms）。

    ``TRUNCATE`` 看着更「干净」，但它会重建表空间（实测每张 ~110ms，28 张 3s），
    比 DROP 还慢，所以这里用 DELETE。

    语义上的差异只有一处：表结构沿用上一轮 ``init_db`` 建好的那份，而不是每次
    现场重建。这恰好与线上「老库启动」一致 —— ``init_db`` 里补列 / 放宽列宽的
    迁移都必须幂等，这么跑等于每轮都在验证这一点。要真·空 schema（验证建表本身）
    的用例用 ``clean_mysql_db_full`` 或设 ``TEST_DB_FULL_RESET=1``。
    """
    _assert_is_test_database(settings.db_name)
    conn = connect(settings.db_name)
    try:
        names = existing_tables(conn)
        if not names:
            return
        with conn.cursor() as cursor:
            # 外键在测试库里不承载业务语义，关掉才能按任意顺序清；
            # 清完立刻打开，避免影响后续用例里对 FK 行为的断言。
            cursor.execute("SET FOREIGN_KEY_CHECKS=0")
            try:
                for name in names:
                    cursor.execute(f"DELETE FROM `{name}`")
            finally:
                cursor.execute("SET FOREIGN_KEY_CHECKS=1")
    finally:
        conn.close()
    # 与 drop_all_tables 同理：进程内的「已知被锁」缓存必须一起丢。
    from app import throttle

    throttle.clear_cache()


def delete_setting_sync(key: str) -> None:
    """同步删除一条 settings（测试里模拟「配置被别的进程改掉」用）。

    绕过 ``store.delete_setting`` 直接改库，所以必须手动丢掉进程内读缓存 ——
    否则「删了配置」这件事对当前进程要等一个 TTL 才可见。
    """
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM settings WHERE `key` = %s", (key,))
    finally:
        conn.close()
    from app import store as _store

    _store.clear_settings_cache()


@pytest.fixture(scope="session", autouse=True)
def mysql_test_db():
    """把面板指向测试库；连不上 MySQL 时跳过所有用例。"""
    if not settings.db_name:
        pytest.skip("未配置 MySQL（DB_NAME 为空），跳过需要数据库的用例")

    try:
        conn = connect()
    except pymysql.MySQLError as exc:  # pragma: no cover - 环境问题
        pytest.skip(f"连不上 MySQL {settings.db_host}:{settings.db_port}：{exc}")

    target = test_database_name()
    ok, error = _prepare_database(conn, target)
    if not ok:
        shared = f"{_BASE_DB_NAME}_test"
        if target != shared:
            # 分片库没预置、账号又没有建库权限：退回单一测试库。此时所有 worker
            # 抢同一把会话锁，并行退化成串行 —— 慢，但结果正确，不会互相清表。
            if _prepare_database(conn, shared)[0]:
                warnings.warn(
                    f"并行分片库 {target} 不可用（{error}），退回 {shared}；"
                    "本轮会退化为串行执行。",
                    stacklevel=2,
                )
                target = shared
                ok, error = True, None
    conn.close()

    if not ok:  # pragma: no cover - 环境问题
        pytest.skip(
            f"测试库 {target} 不可用（需要建库权限，或先手工创建）：{error}\n"
            f"并行运行时请让测试账号有建库权限，或预先建好 "
            f"{_BASE_DB_NAME}_test_a … _h 这几份分片库。"
        )

    # 固定下来：分片名是「算出来的」，如果这里不落到环境变量，
    # _assert_is_test_database 与后续 test_database_name() 会各自算一遍，
    # 一旦中途退回共享库，两边的期望值就对不上，清库会被误判成「在生产库上跑」。
    os.environ["TEST_DB_NAME"] = target
    settings.db_name = target
    database._mysql_pool = None
    # 整场会话持锁：清库 / 建表 / 断言都在这把锁之内，别的 pytest 进程只能排队。
    with _exclusive_db_lock(target):
        yield target
    database._mysql_pool = None


@pytest.fixture(autouse=True)
def reset_process_caches():
    """每个用例开始前清空进程内缓存。

    这些缓存不落库，却是**跨用例共享的全局状态**：``pvecache`` 里按连接分档的
    条目会被下一个用例原样命中，于是「换了一套假 PVE 数据」的断言读到的是上一条
    用例的结果（表现为「明明 monkeypatch 过了，返回值还是旧的」）。
    用例自己的 ``clean_mysql_db`` 也清一次，两条路径互不依赖。
    """
    _clear_process_caches()
    yield


@pytest.fixture()
def clean_mysql_db(mysql_test_db):
    """空库：清掉所有数据，交给应用启动时补建 / 补齐默认数据。

    默认走「保留表结构、只清数据」的快路径（见 :func:`delete_all_rows`）。
    需要**真·空 schema**（要验证建表 / 补列迁移本身）的用例改用
    ``clean_mysql_db_full``，或临时设环境变量 ``TEST_DB_FULL_RESET=1``
    全局退回原来的「删表重建」。
    """
    if _full_reset_requested():
        drop_all_tables()
    else:
        delete_all_rows()
    database._mysql_pool = None
    _clear_process_caches()
    yield
    database._mysql_pool = None


@pytest.fixture()
def clean_mysql_db_full(mysql_test_db):
    """真·空库：删表，下一次 ``init_db`` 会按当前 ``SCHEMA`` 完整重建。

    只给「验证建表 / 补列迁移本身」的用例用 —— 它比快路径慢一个数量级，
    但能让用例从 schema 不存在开始跑。
    """
    drop_all_tables()
    database._mysql_pool = None
    _clear_process_caches()
    yield
    database._mysql_pool = None


def _full_reset_requested() -> bool:
    """``TEST_DB_FULL_RESET=1`` 时全局退回「删表重建」（排查 schema 相关怪现象用）。"""
    return os.environ.get("TEST_DB_FULL_RESET", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _clear_process_caches() -> None:
    """清掉不落库的进程内缓存 —— 它们不随表清理，会跨用例串数据。

    * ``reportcache``：巡检报告的内存 TTL 缓存；
    * ``pvecache``：仪表盘 / 连接状态的只读缓存；
    * ``guestostype``：系统类型索引（单台 6 小时），不清的话上一个用例桩出来的
      ostype 会被下一个用例命中，「列表按名称兜底」这类断言就测不出来。
    """
    from app import (
        accesscontrol,
        guestostype,
        guest_ops,
        guest_qmp,
        pbs,
        pvecache,
        reportcache,
        scopedsettings,
        store,
    )

    reportcache._cache.clear()
    reportcache._locks.clear()
    reportcache._refresh_marks.clear()
    guestostype.clear()
    # 任务终态缓存（upid -> 已结束）：跨用例共用会让「任务仍在跑」的断言
    # 命中上一条用例桩出来的终态。
    guest_ops._FINISHED_CACHE.clear()
    # QMP 运行态按「连接|节点」缓存 15 秒：不清的话上一条用例桩出来的 io-error
    # 会被下一条用例的列表读到，断言看到的不是自己造的数据。
    guest_qmp.clear()
    pvecache.invalidate()
    # PBS 概览缓存同样是模块级全局：不清的话，上一个用例桩出来的“已配置”会在
    # 下一个用例里被直接命中，断言看到的不是自己造的数据。
    pbs.invalidate_overview()
    # settings 读缓存在清库后必须一起丢：否则「新库」里读到的还是上一个用例的值
    store.clear_settings_cache()
    # 按作用域覆盖的配置同理：它有自己的 5 秒 TTL 缓存，不清会让上一个用例写的
    # 租户覆盖在下一条用例里继续生效（表现为「换了库还读到旧值」）。
    scopedsettings.clear_scoped_cache()
    # 面板准入白名单的进程内快照：不清的话上一条用例保存的在线白名单会在
    # 下一条用例里继续拦人（429 / 444），像是莫名其妙的失败。
    accesscontrol.reset_cache()
    # 白名单 / 黑名单的环境变量解析缓存也一起清掉，避免前一条用例改过的
    # PANEL_ALLOW_CIDRS / PANEL_DENY_CIDRS 串到下一条用例。
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    # 全局 PVE 客户端是「按配置指纹缓存」的：``pve.get_client()`` 每隔 3 秒回读一次
    # 库里的连接配置，指纹变了就把 ``_client`` 重建成「按库里配置建的客户端」。
    # 而各用例的 ``api`` 夹具是**直接赋值** ``pve._client = ProxmoxClient(mock)``，
    # 并不会更新那枚指纹 —— 上一个用例如果写过连接配置、本条用例又清空了库，
    # 指纹必然对不上，于是本条用例的第一个请求把夹具塞进来的 mock 客户端换成了
    # 「空配置客户端」，接口返回 428（连接未配置）。表现为同一批用例时而红时而绿，
    # 且**与执行速度强相关**（3 秒窗口）。清库后把指纹与库对齐，夹具的赋值才作数。
    from app import pve as _pve

    try:
        _pve._config_revision = _pve._stored_revision()
    except Exception:  # noqa: BLE001 - 读不到库就跳过（跳过类用例不需要）
        pass
    _pve._revision_checked_at = time.monotonic()
    # 熔断状态是进程级全局：上一个用例桩出来的连续超时会把它打开，下一条用例
    # 的正常请求会被 503 快速失败（表现为「换了库还连不上」）。
    _pve.reset_breakers()
    # 连接池是绑在**事件循环**上的：每条用例各自一个循环（TestClient 的 portal /
    # asyncio.run），上一个用例建好的池在新循环里一用就抛 ``Event loop is closed``
    # （表现为接口 500，或被 pytest 记到当前用例上的 unraisable 错误）。
    # 每个用例开头统一作废，让它按需重建。这里不 close：旧连接属于已经关闭的循环，
    # close 同样会抛，交给 GC 处理（那条告警已在 pytest.ini 里单独放行）。
    database._mysql_pool = None
