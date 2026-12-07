"""MySQL 持久服务层。

职责：账号落库、消息归档（幂等）、登录审计、历史消息游标分页。
约束：本层不参与毫秒级限流判定，视图层不直接调用本层。

对应三张表（建表语句见 sql/init.sql）：
- account    账号表，nickname 唯一索引是昵称唯一性的"最终裁决"；
- message    消息表，msg_id 唯一索引保证重复归档被丢弃；
             id 自增主键用于历史分页游标；idx_nickname_seq 是复合索引；
- audit_log  审计表，记录登录/登出、来源 IP、时间。

为什么历史分页用"主键游标"而不是 LIMIT offset？
offset 越大越慢（要扫描并丢弃前面所有行）且并发插入会导致"重复/遗漏"。
游标分页每次查询 WHERE id < 上一页最小 id，永远走主键索引，速度快且稳定。
"""

import time
from contextlib import contextmanager

import pymysql
from pymysql.cursors import DictCursor


class PersistenceService:
    def __init__(self, config):
        self._cfg = config
        self._available = None
        self._checked_at = 0.0

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------
    def _connect(self):
        return pymysql.connect(
            host=self._cfg.MYSQL_HOST,
            port=self._cfg.MYSQL_PORT,
            user=self._cfg.MYSQL_USER,
            password=self._cfg.MYSQL_PASS,
            database=self._cfg.MYSQL_DB,
            charset="utf8mb4",
            cursorclass=DictCursor,
            autocommit=False,
            connect_timeout=3,
            read_timeout=10,
        )

    @contextmanager
    def _cursor(self):
        """连接与事务的上下文管理器：正常结束提交，出异常回滚，最后关闭连接。

        每次操作新建连接、用完关闭，写法简单，适合课设/小规模项目。
        生产环境通常换成连接池。
        """
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def is_available(self, cache_sec=5):
        """探测 MySQL 是否可用，结果缓存若干秒，避免每个请求都建连接。"""
        now = time.monotonic()
        if self._available is not None and now - self._checked_at < cache_sec:
            return self._available
        try:
            conn = self._connect()
            conn.ping(reconnect=False)
            conn.close()
            self._available = True
        except pymysql.MySQLError:
            self._available = False
        self._checked_at = now
        return self._available

    # ------------------------------------------------------------------
    # 账号与审计
    # ------------------------------------------------------------------
    def ensure_account(self, nickname):
        """昵称已存在时只更新登录时间；昵称唯一约束由 MySQL 最终裁决。"""
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO account (nickname, last_login_time, status) "
                "VALUES (%s, NOW(), 1) "
                "ON DUPLICATE KEY UPDATE last_login_time = NOW(), status = 1",
                (nickname,),
            )

    def write_audit(self, nickname, action, ip):
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO audit_log (nickname, action, ip) VALUES (%s, %s, %s)",
                (nickname, action, ip or ""),
            )

    # ------------------------------------------------------------------
    # 消息归档
    # ------------------------------------------------------------------
    def archive_messages(self, messages):
        """批量幂等归档，返回实际新插入条数（重复 msg_id 被唯一索引丢弃）。

        INSERT IGNORE 的含义：撞上 uk_msg_id 唯一索引时不报错、直接跳过。
        这样 worker 重试、进程重启后重复消费同一批消息，结果都不会变。
        """
        if not messages:
            return 0
        rows = [
            (
                m["msg_id"],
                m["nickname"],
                int(m["seq"]),
                m["content"],
                m["send_time"],
            )
            for m in messages
        ]
        with self._cursor() as cur:
            cur.executemany(
                "INSERT IGNORE INTO message "
                "(msg_id, nickname, seq, content, send_time) "
                "VALUES (%s, %s, %s, %s, %s)",
                rows,
            )
            return cur.rowcount

    # ------------------------------------------------------------------
    # 历史查询（按主键游标分页）
    # ------------------------------------------------------------------
    _MSG_FIELDS = (
        "SELECT id, msg_id, nickname, seq, content, "
        "DATE_FORMAT(send_time, '%%Y-%%m-%%d %%H:%%i:%%s') AS send_time "
        "FROM message "
    )

    def recent_messages(self, limit):
        """读取最近 limit 条消息，按时间升序返回（用于 Redis 热窗口回填）。"""
        with self._cursor() as cur:
            cur.execute(
                self._MSG_FIELDS + "ORDER BY id DESC LIMIT %s",
                (limit,),
            )
            rows = list(cur.fetchall())
        rows.reverse()
        return rows

    def get_history(self, before_id, limit):
        """游标分页：查询 id < before_id 的最近 limit 条，升序返回。

        多查 1 条（limit+1）用来判断后面还有没有更早的数据，
        返回 has_more，前端据此决定按钮是否还能点。
        """
        with self._cursor() as cur:
            cur.execute(
                self._MSG_FIELDS + "WHERE id < %s ORDER BY id DESC LIMIT %s",
                (before_id, limit + 1),
            )
            rows = list(cur.fetchall())
        has_more = len(rows) > limit
        rows = rows[:limit]
        rows.reverse()
        return rows, has_more

    def oldest_id_for_msg_ids(self, msg_ids):
        """在给定 msg_id 集合中找出最小的 MySQL 主键，用作历史分页锚点。"""
        if not msg_ids:
            return None
        placeholders = ",".join(["%s"] * len(msg_ids))
        with self._cursor() as cur:
            cur.execute(
                f"SELECT MIN(id) AS min_id FROM message WHERE msg_id IN ({placeholders})",
                tuple(msg_ids),
            )
            row = cur.fetchone()
        return row["min_id"] if row and row["min_id"] is not None else None

    def max_message_id(self):
        with self._cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM message")
            return int(cur.fetchone()["max_id"])

    # ------------------------------------------------------------------
    # 重建 / 对账辅助
    # ------------------------------------------------------------------
    def all_nicknames(self):
        with self._cursor() as cur:
            cur.execute("SELECT nickname FROM account ORDER BY id")
            return [r["nickname"] for r in cur.fetchall()]

    def max_seq_by_nickname(self):
        with self._cursor() as cur:
            cur.execute(
                "SELECT nickname, MAX(seq) AS max_seq FROM message GROUP BY nickname"
            )
            return {r["nickname"]: int(r["max_seq"]) for r in cur.fetchall()}

    def max_archived_msg_ids(self, limit=200):
        with self._cursor() as cur:
            cur.execute(
                "SELECT msg_id FROM message ORDER BY id DESC LIMIT %s",
                (limit,),
            )
            return [r["msg_id"] for r in cur.fetchall()]

    def message_count(self):
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM message")
            return int(cur.fetchone()["c"])
