"""Redis 实时服务层。

职责：昵称原子占位、会话令牌、热消息窗口、刷屏限流、在线状态与心跳。
约束：本层不做历史分页；Redis 是可从 MySQL 重建的加速层，不是唯一数据源。

用到的 Redis 结构（统一前缀 chat:，详见 docs/storage-schema.md）：
- Set    chat:nicknames          昵称占位，SADD 原子去重
- String chat:session:{token}    会话令牌 -> 昵称，30 分钟滑动过期
- List   chat:hot                最近消息，RPUSH 写入 + LTRIM 只留 200 条
- Set    chat:online             在线昵称集合
- Hash   chat:activity           昵称 -> 最近活跃时间戳（秒）
- String chat:limit:{nick}:{hash} 刷屏限流标记，SET NX EX 120
- String chat:seq:{nickname}     该昵称的消息序号，INCR 自增
- List   chat:archive:queue      待归档消息队列（由 worker 消费）
- List   chat:archive:processing 处理中消息（防止进程被杀丢消息）

面试/答辩常问：为什么用 Redis 做这些？
答：这些数据要么要求毫秒级读写（热消息、在线状态），要么必须原子
（昵称占位、限流标记）。Redis 单线程执行命令，天然没有并发竞态。
"""

import hashlib
import json
import secrets
import time

import pymysql
import redis

# 发消息的 Lua 脚本：一次 EVAL 完成 4 件事，保证 Redis 内部数据一致。
# 如果拆成多条命令，可能出现"序号已加但消息没写进去"的中间状态。
#
# KEYS[1] = chat:archive:queue  待归档队列
# KEYS[2] = chat:hot            热消息列表
# KEYS[3] = chat:seq:{nickname} 昵称序号计数器
# ARGV[1] = 消息 JSON 字符串（还不含 seq 字段）
# ARGV[2] = 热窗口上限 200
_PUSH_SCRIPT = """
-- 1. 序号自增：每个昵称的消息从 1 开始递增
local seq = redis.call('INCR', KEYS[3])
-- 2. 把 seq 补进消息 JSON
local msg = cjson.decode(ARGV[1])
msg['seq'] = seq
local payload = cjson.encode(msg)
-- 3. 追加到热消息列表尾部，并裁剪成只保留最近 200 条
redis.call('RPUSH', KEYS[2], payload)
redis.call('LTRIM', KEYS[2], -tonumber(ARGV[2]), -1)
-- 4. 同时放进归档队列，worker 之后会把它写进 MySQL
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
        """抢占昵称：SADD 返回 1 表示抢到，返回 0 表示已被占用。

        不要写成"先 sismember 再 sadd"：两条命令之间可能被其他请求插入，
        导致两个人都判断"没人用"然后都写入。SADD 本身就是原子操作。
        """
        return self.r.sadd(self._cfg.NICKNAME_SET_KEY, nickname) == 1

    def is_nickname_taken(self, nickname):
        return self.r.sismember(self._cfg.NICKNAME_SET_KEY, nickname)

    # ------------------------------------------------------------------
    # 会话令牌（String + TTL）
    # ------------------------------------------------------------------
    def _session_key(self, token):
        return self._cfg.SESSION_KEY_TMPL.format(token=token)

    def create_session(self, nickname):
        """登录成功后签发随机会话令牌，令牌 -> 昵称 存 Redis 并设置 30 分钟过期。"""
        token = secrets.token_hex(16)
        self.r.set(
            self._session_key(token),
            nickname,
            ex=self._cfg.SESSION_EXPIRE_SEC,
        )
        return token

    def get_session(self, token):
        """校验会话：查得到就顺手续期 30 分钟（滑动过期）。"""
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
