"""并发正确性测试（N1）：昵称唯一与限流准确。

前置条件：MySQL、Redis 已启动，且已执行 sql/init.sql。
运行：python -m tests.concurrency_test
"""

import hashlib
import threading
import uuid

import pymysql

from src.config import Config
from src.services.persistence import PersistenceService
from src.services.realtime import RealtimeService


def count_account_rows(nickname):
    conn = pymysql.connect(
        host=Config.MYSQL_HOST,
        port=Config.MYSQL_PORT,
        user=Config.MYSQL_USER,
        password=Config.MYSQL_PASS,
        database=Config.MYSQL_DB,
        charset="utf8mb4",
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM account WHERE nickname = %s", (nickname,))
            return cur.fetchone()[0]
    finally:
        conn.close()


def cleanup(nickname, realtime, limit_key=None):
    realtime.r.srem(Config.NICKNAME_SET_KEY, nickname)
    if limit_key:
        realtime.r.delete(limit_key)
    conn = pymysql.connect(
        host=Config.MYSQL_HOST,
        port=Config.MYSQL_PORT,
        user=Config.MYSQL_USER,
        password=Config.MYSQL_PASS,
        database=Config.MYSQL_DB,
        charset="utf8mb4",
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM account WHERE nickname = %s", (nickname,))
    finally:
        conn.close()


def test_nickname_unique(realtime, persistence):
    nickname = "test_" + uuid.uuid4().hex[:8]
    successes = []
    lock = threading.Lock()

    def worker():
        if realtime.claim_nickname(nickname):
            with lock:
                successes.append(1)
            try:
                persistence.ensure_account(nickname)
            except pymysql.MySQLError as exc:
                print(f"  [警告] 账号落库失败：{exc}")

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    rows = count_account_rows(nickname)
    passed = len(successes) == 1 and rows == 1
    print(f"[昵称并发] 10 并发抢占，成功 {len(successes)} 次，账号表 {rows} 行 -> {'PASS' if passed else 'FAIL'}")
    cleanup(nickname, realtime)
    return passed


def test_rate_limit(realtime):
    nickname = "test_" + uuid.uuid4().hex[:8]
    content = "同一内容测试"
    results = []
    lock = threading.Lock()

    def worker():
        remaining = realtime.check_rate_limit(nickname, content)
        with lock:
            results.append(remaining)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    allowed = sum(1 for r in results if r is None)
    rejected = [r for r in results if r is not None]
    passed = allowed == 1 and len(rejected) == 9
    print(f"[限流并发] 10 并发发送相同内容，放行 {allowed} 次，拒绝 {len(rejected)} 次 -> {'PASS' if passed else 'FAIL'}")

    realtime.r.delete(
        Config.LIMIT_KEY_TMPL.format(
            nickname=nickname,
            digest=hashlib.sha1(f"{nickname}\n{content}".encode()).hexdigest()[:16],
        )
    )
    return passed


def main():
    persistence = PersistenceService(Config)
    realtime = RealtimeService(Config, persistence)
    print("开始并发测试...")

    results = []
    try:
        results.append(test_nickname_unique(realtime, persistence))
    except pymysql.MySQLError as exc:
        print(f"[昵称并发] 无法连接 MySQL，跳过：{exc}")
        results.append(False)

    try:
        results.append(test_rate_limit(realtime))
    except Exception as exc:  # noqa: BLE001
        print(f"[限流并发] 执行失败：{exc}")
        results.append(False)

    print("全部通过" if all(results) else "存在失败项")
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
