"""Redis 实时服务层。

职责：昵称原子占位、会话令牌、热消息窗口、刷屏限流、在线状态与心跳。
约束：本层不做历史分页；Redis 是可从 MySQL 重建的加速层，不是唯一数据源。
"""

import hashlib
import json
import secrets
import time

import pymysql
import redis

# "判断 + 写入"必须原子：INCR 序号、写热窗口、裁剪、入归档队列一次完成
_PUSH_SCRIPT = """
local seq = redis.call('INCR', KEYS[3])
local msg = cjson.decode(ARGV[1])
msg['seq'] = seq
local payload = cjson.encode(msg)
redis.call('RPUSH', KEYS[2], payload)
redis.call('LTRIM', KEYS[2], -tonumber(ARGV[2]), -1)
redis.call('LPUSH', KEYS[1], payload)
return seq
"""


class RealtimeService:
    def __init__(self, config, persistence=None):
        self._cfg = config
        self._persistence = persistence
        self.r = redis.Redis(
            host=config.REDIS_HOST,
            port=config.REDIS_PORT,
            db=config.REDIS_DB,
            decode_responses=True,
            protocol=2,  # Redis 5.0 不支持 RESP3，显式使用 RESP2
            socket_connect_timeout=3,
        )
        self._push_script = self.r.register_script(_PUSH_SCRIPT)

    def ping(self):
        return self.r.ping()

    # ------------------------------------------------------------------
    # 昵称占位（SADD 原子去重）
    # ------------------------------------------------------------------
    def claim_nickname(self, nickname):
        return self.r.sadd(self._cfg.NICKNAME_SET_KEY, nickname) == 1

    def is_nickname_taken(self, nickname):
        return self.r.sismember(self._cfg.NICKNAME_SET_KEY, nickname)

    # ------------------------------------------------------------------
    # 会话令牌（String + TTL）
    # ------------------------------------------------------------------
    def _session_key(self, token):
        return self._cfg.SESSION_KEY_TMPL.format(token=token)

    def create_session(self, nickname):
        token = secrets.token_hex(16)
        self.r.set(
            self._session_key(token),
            nickname,
            ex=self._cfg.SESSION_EXPIRE_SEC,
        )
        return token

    def get_session(self, token):
        if not token:
            return None
        key = self._session_key(token)
        nickname = self.r.get(key)
        if nickname:
            # 滑动过期：有操作就续期 30 分钟
            self.r.expire(key, self._cfg.SESSION_EXPIRE_SEC)
        return nickname

    def delete_session(self, token):
        if token:
            self.r.delete(self._session_key(token))

    # ------------------------------------------------------------------
    # 在线状态与活跃时间
    # ------------------------------------------------------------------
    def heartbeat(self, nickname):
        now = int(time.time())
        pipe = self.r.pipeline()
        pipe.sadd(self._cfg.ONLINE_SET_KEY, nickname)
        pipe.hset(self._cfg.ACTIVITY_HASH_KEY, nickname, now)
        pipe.execute()
        self.cleanup_online()

    def cleanup_online(self):
        """清理超过 10 分钟无活动的用户，返回清理人数。"""
        now = int(time.time())
        stale = [
            nick
            for nick, ts in self.r.hgetall(self._cfg.ACTIVITY_HASH_KEY).items()
            if now - int(ts) > self._cfg.ONLINE_TIMEOUT_SEC
        ]
        if stale:
            self.r.srem(self._cfg.ONLINE_SET_KEY, *stale)
            self.r.hdel(self._cfg.ACTIVITY_HASH_KEY, *stale)
        return len(stale)

    def online_users(self):
        self.cleanup_online()
        return sorted(self.r.smembers(self._cfg.ONLINE_SET_KEY))

    def mark_offline(self, nickname):
        pipe = self.r.pipeline()
        pipe.srem(self._cfg.ONLINE_SET_KEY, nickname)
        pipe.hdel(self._cfg.ACTIVITY_HASH_KEY, nickname)
        pipe.execute()

    # ------------------------------------------------------------------
    # 刷屏限流（SET NX EX 原子判定）
    # ------------------------------------------------------------------
    def check_rate_limit(self, nickname, content):
        """同一昵称 120 秒内发送相同内容会被拒绝。

        返回 None 表示放行；返回剩余秒数表示被限流。
        """
        digest = hashlib.sha1(f"{nickname}\n{content}".encode("utf-8")).hexdigest()[:16]
        key = self._cfg.LIMIT_KEY_TMPL.format(nickname=nickname, digest=digest)
        if self.r.set(key, "1", nx=True, ex=self._cfg.MSG_LIMIT_SEC):
            return None
        ttl = self.r.ttl(key)
        return max(int(ttl), 1)

    # ------------------------------------------------------------------
    # 消息写入（Lua 保证序号、热窗口、归档队列原子一致）
    # ------------------------------------------------------------------
    def send_message(self, nickname, content):
        message = {
            "msg_id": secrets.token_hex(16),
            "nickname": nickname,
            "content": content,
            "send_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        seq = self._push_script(
            keys=[
                self._cfg.ARCHIVE_QUEUE_KEY,
                self._cfg.HOT_LIST_KEY,
                self._cfg.SEQ_KEY_TMPL.format(nickname=nickname),
            ],
            args=[json.dumps(message, ensure_ascii=False), self._cfg.CACHE_MAX_MSG],
        )
        message["seq"] = int(seq)
        return message

    # ------------------------------------------------------------------
    # 热消息读取（旁路缓存：为空时回源 MySQL 并只回填最近 200 条）
    # ------------------------------------------------------------------
    def hot_messages(self, limit):
        raw = self.r.lrange(self._cfg.HOT_LIST_KEY, -limit, -1)
        if raw:
            return [json.loads(item) for item in raw]
        return self.refill_hot(limit)

    def refill_hot(self, limit):
        if self._persistence is None:
            return []
        if not self._persistence.is_available():
            # MySQL 不可用时降级：热窗口为空也不回源，页面展示降级提示
            return []
        try:
            rows = self._persistence.recent_messages(self._cfg.CACHE_MAX_MSG)
        except pymysql.MySQLError:
            return []
        if not rows:
            return []
        pipe = self.r.pipeline()
        pipe.delete(self._cfg.HOT_LIST_KEY)
        for row in rows:
            pipe.rpush(self._cfg.HOT_LIST_KEY, json.dumps(row, ensure_ascii=False))
        pipe.ltrim(self._cfg.HOT_LIST_KEY, -self._cfg.CACHE_MAX_MSG, -1)
        pipe.execute()
        return rows[-limit:]
