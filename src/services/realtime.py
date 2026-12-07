"""Redis 实时服务层。

职责：昵称原子占位、会话令牌、热消息窗口、刷屏限流、在线状态与心跳。
约束：本层不做历史分页；Redis 是可从 MySQL 重建的加速层，不是唯一数据源。

一句话理解这一层：凡是"要快"或者"必须原子"的功能都放在这里，
历史消息的长期存储交给 MySQL（persistence.py），Redis 只是加速缓存。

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

# 导入 hashlib：把"昵称 + 内容"算成一个短的 SHA1 摘要，当作限流标记的 key 的一部分
import hashlib
# 导入 json：Redis 只能存字符串，所以消息字典要先 json.dumps 成字符串再写进去
import json
# 导入 secrets：生成密码学安全的随机令牌，比 random 更适合做登录凭证/消息 id
import secrets
# 导入 time：取当前时间戳、格式化发送时间、判断在线用户是否超时
import time

# 导入 pymysql：本文件只用它来捕获 MySQL 异常（回源失败时做降级处理）
import pymysql
# 导入 redis：创建 Redis 客户端，跟 Redis 服务器通信
import redis

# 发消息的 Lua 脚本：一次 EVAL 完成 4 件事，保证 Redis 内部数据一致。
# 如果拆成多条命令，可能出现"序号已加但消息没写进去"的中间状态。
# 关键点：Redis 执行整个脚本期间不会插入别的客户端命令，所以这 4 步等于"一个原子动作"。
#
# KEYS[1] = chat:archive:queue  待归档队列
# KEYS[2] = chat:hot            热消息列表
# KEYS[3] = chat:seq:{nickname} 昵称序号计数器
# ARGV[1] = 消息 JSON 字符串（还不含 seq 字段）
# ARGV[2] = 热窗口上限 200
_PUSH_SCRIPT = """
-- 说明：下面只能写 Lua 的 -- 注释，不能写 Python 的井号注释，否则脚本会执行报错
-- 1. 序号自增：每个昵称的消息从 1 开始递增（INCR 是原子的，所以不会出现重号）
local seq = redis.call('INCR', KEYS[3])
-- 2. 把 seq 补进消息 JSON：先把 JSON 字符串解析成 Lua 表
local msg = cjson.decode(ARGV[1])
-- 给表加上 seq 字段，这样前端/数据库都能看到这条消息是该昵称的第几条
msg['seq'] = seq
-- 再把 Lua 表编码回 JSON 字符串，准备写入 Redis
local payload = cjson.encode(msg)
-- 3. 追加到热消息列表尾部，并裁剪成只保留最近 200 条
-- RPUSH：从右侧（尾部）插入，保证新消息在最后，LRANGE 取 -200,-1 就是最新的 200 条
redis.call('RPUSH', KEYS[2], payload)
-- LTRIM：只保留从倒数第 ARGV[2] 条到末尾（即最近 200 条），更早的直接丢弃，防止列表无限膨胀
redis.call('LTRIM', KEYS[2], -tonumber(ARGV[2]), -1)
-- 4. 同时放进归档队列，worker 之后会把它写进 MySQL
-- LPUSH：从左侧压入，worker 用 BRPOPLPUSH 从右侧取出（并暂存到 processing 列表），形成先进先出的队列
redis.call('LPUSH', KEYS[1], payload)
-- 把序号返回给 Python 端，Python 再把它回填到返回给前端的数据里
return seq
"""


class RealtimeService:
    def __init__(self, config, persistence=None):
        # 保存配置对象，后面通过 self._cfg.XXX 读取 key 名、超时秒数等常量
        self._cfg = config
        # 保存持久层对象（可能是 None）：热窗口空了需要回源 MySQL 时用它查历史消息
        self._persistence = persistence
        # 创建 Redis 客户端（一个连接池对象，后续命令都复用它）
        self.r = redis.Redis(
            # Redis 服务器主机地址，例如 127.0.0.1
            host=config.REDIS_HOST,
            # Redis 端口，默认 6379
            port=config.REDIS_PORT,
            # 使用的库编号，不同编号库互相隔离，方便区分不同环境
            db=config.REDIS_DB,
            # 让 Redis 直接返回 str 而不是 bytes，省去我们手动 decode 的麻烦
            decode_responses=True,
            # 使用 RESP2 协议：Redis 5.0 不支持 RESP3，显式指定可避免新版客户端报错
            protocol=2,  # Redis 5.0 不支持 RESP3，显式使用 RESP2
            # 连接超时 3 秒：Redis 挂了也不会让 Web 请求卡很久
            socket_connect_timeout=3,
        )
        # 把 Lua 脚本注册到客户端：注册一次，之后调用 self._push_script(...) 就等于执行 EVAL
        self._push_script = self.r.register_script(_PUSH_SCRIPT)

    def ping(self):
        # 向 Redis 发一个 PING，通了返回 True，用于健康检查/启动自检
        return self.r.ping()

    # ------------------------------------------------------------------
    # 昵称占位（SADD 原子去重）
    # ------------------------------------------------------------------
    def claim_nickname(self, nickname):
        """抢占昵称：SADD 返回 1 表示抢到，返回 0 表示已被占用。

        不要写成"先 sismember 再 sadd"：两条命令之间可能被其他请求插入，
        导致两个人都判断"没人用"然后都写入。SADD 本身就是原子操作。
        """
        # SADD 把昵称加进 Set：集合里没有才真正加入并返回 1，已存在则返回 0
        # 利用"返回值"当抢占结果，一步完成"判断 + 写入"，不存在并发空隙
        return self.r.sadd(self._cfg.NICKNAME_SET_KEY, nickname) == 1

    def is_nickname_taken(self, nickname):
        # SISMEMBER 只查询昵称在不在集合里：存在返回 True，不存在返回 False
        return self.r.sismember(self._cfg.NICKNAME_SET_KEY, nickname)

    # ------------------------------------------------------------------
    # 会话令牌（String + TTL）
    # ------------------------------------------------------------------
    def _session_key(self, token):
        # 用配置里的模板把 token 拼成完整 key，例如 chat:session:abc123
        return self._cfg.SESSION_KEY_TMPL.format(token=token)

    def create_session(self, nickname):
        """登录成功后签发随机会话令牌，令牌 -> 昵称 存 Redis 并设置 30 分钟过期。"""
        # 生成 16 字节（32 个十六进制字符）的随机令牌，猜不出来才安全
        token = secrets.token_hex(16)
        # 把 key=令牌、value=昵称 写进 Redis，并带上过期时间
        self.r.set(
            # key：chat:session:令牌
            self._session_key(token),
            # value：昵称，之后凭令牌就能反查出是谁
            nickname,
            # ex：过期秒数（30 分钟），到点 Redis 自动删除，天然实现"登录失效"
            ex=self._cfg.SESSION_EXPIRE_SEC,
        )
        # 把令牌返回给上层，上层会写进 Cookie 发给浏览器
        return token

    def get_session(self, token):
        """校验会话：查得到就顺手续期 30 分钟（滑动过期）。"""
        # 没带 token（例如用户没登录）直接返回 None，避免拿空 key 去查 Redis
        if not token:
            return None
        # 把 token 还原成 Redis 里的完整 key
        key = self._session_key(token)
        # 根据 key 取出昵称；取不到说明令牌不存在或已过期，返回 None
        nickname = self.r.get(key)
        # 只有真的查到了昵称（令牌有效）才续期
        if nickname:
            # 滑动过期：有操作就续期 30 分钟
            # 这样"一直在聊"的用户不会聊到一半被踢下线，而长时间不动的会自动失效
            self.r.expire(key, self._cfg.SESSION_EXPIRE_SEC)
        # 把昵称返回给上层，上层据此识别当前登录用户
        return nickname

    def delete_session(self, token):
        # 只有带了 token 才去删，避免删空 key
        if token:
            # 删除令牌 key，等价于"退出登录"：旧 Cookie 立刻失效
            self.r.delete(self._session_key(token))

    # ------------------------------------------------------------------
    # 在线状态与活跃时间
    # ------------------------------------------------------------------
    def heartbeat(self, nickname):
        # 取当前秒级时间戳，作为"最近活跃时间"
        now = int(time.time())
        # 用 pipeline 把两条命令打包，减少网络往返次数
        pipe = self.r.pipeline()
        # 把昵称加入在线集合（已存在就什么也不做）
        pipe.sadd(self._cfg.ONLINE_SET_KEY, nickname)
        # 在活跃 Hash 里记下这个昵称的最新活跃时间戳
        pipe.hset(self._cfg.ACTIVITY_HASH_KEY, nickname, now)
        # 一次性把打包的命令发给 Redis 并执行
        pipe.execute()
        # 顺手清理一下超时用户，保证在线列表尽量准确
        self.cleanup_online()

    def cleanup_online(self):
        """清理超过 10 分钟无活动的用户，返回清理人数。"""
        # 取当前时间戳，用来和活跃时间做差
        now = int(time.time())
        # 列表推导式：遍历"昵称->活跃时间"的 Hash，筛出已超时的昵称
        stale = [
            nick
            for nick, ts in self.r.hgetall(self._cfg.ACTIVITY_HASH_KEY).items()
            # 当前时间 - 活跃时间 > 超时阈值（如 600 秒）就认为掉线了
            if now - int(ts) > self._cfg.ONLINE_TIMEOUT_SEC
        ]
        # 只有确实找到超时用户才发删除命令，省一次没必要的网络请求
        if stale:
            # 从在线集合里批量移除这些昵称（*stale 把列表展开成多个参数）
            self.r.srem(self._cfg.ONLINE_SET_KEY, *stale)
            # 同时把这些昵称的活跃记录也删掉，避免 Hash 越堆越大
            self.r.hdel(self._cfg.ACTIVITY_HASH_KEY, *stale)
        # 返回本次清理了多少人
        return len(stale)

    def online_users(self):
        # 查询前先清理一次超时用户，避免把"已经掉线"的人展示成在线
        self.cleanup_online()
        # 取出在线集合的全部昵称；sorted 让返回顺序稳定，方便前端渲染和测试
        return sorted(self.r.smembers(self._cfg.ONLINE_SET_KEY))

    def mark_offline(self, nickname):
        # 同样用 pipeline 打包两条删除命令，减少往返
        pipe = self.r.pipeline()
        # 把昵称从在线集合移除
        pipe.srem(self._cfg.ONLINE_SET_KEY, nickname)
        # 把昵称的活跃时间记录也删掉
        pipe.hdel(self._cfg.ACTIVITY_HASH_KEY, nickname)
        # 执行打包好的命令
        pipe.execute()

    # ------------------------------------------------------------------
    # 刷屏限流（SET NX EX 原子判定）
    # ------------------------------------------------------------------
    def check_rate_limit(self, nickname, content):
        """同一昵称 120 秒内发送相同内容会被拒绝。

        返回 None 表示放行；返回剩余秒数表示被限流。
        """
        # 把"昵称 + 换行 + 内容"做 SHA1 取前 16 位，得到短摘要
        # 用摘要而不是原文做 key，好处是 key 长度固定、不暴露聊天内容
        digest = hashlib.sha1(f"{nickname}\n{content}".encode("utf-8")).hexdigest()[:16]
        # 按模板拼出限流 key：chat:limit:昵称:摘要
        # 同一人发同样内容，key 就相同；内容不同则 key 不同，互不影响
        key = self._cfg.LIMIT_KEY_TMPL.format(nickname=nickname, digest=digest)
        # SET NX EX 是这里的关键：
        # nx=True 表示"key 不存在才写入"（不存在说明 120 秒内没发过同样内容 -> 放行）
        # ex=120 表示写入后 120 秒自动过期，所以这是一个"自动到期的限流标记"
        # 因为 SET NX 是单条原子命令，所以两个并发请求里只会有一个返回成功，不会都放行
        if self.r.set(key, "1", nx=True, ex=self._cfg.MSG_LIMIT_SEC):
            # 写入成功 = 本次允许发送
            return None
        # 写入失败 = key 还在，说明还在限流期内，需要告诉用户还剩几秒
        ttl = self.r.ttl(key)
        # TTL 理论上 >0；万一瞬间过期返回 -1/-2，也用 max 兜底成至少 1 秒，避免前端显示 0 或负数
        return max(int(ttl), 1)

    # ------------------------------------------------------------------
    # 消息写入（Lua 保证序号、热窗口、归档队列原子一致）
    # ------------------------------------------------------------------
    def send_message(self, nickname, content):
        # 先组装消息字典，注意这里还没有 seq 字段（seq 由 Lua 里的 INCR 生成）
        message = {
            # 消息 id 用 16 字节随机串，配合 MySQL 唯一索引实现"重复归档自动丢弃"
            "msg_id": secrets.token_hex(16),
            # 发送者昵称
            "nickname": nickname,
            # 消息正文
            "content": content,
            # 发送时间格式化成"年-月-日 时:分:秒"，方便人看
            "send_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        # 调用注册好的 Lua 脚本：一次网络往返完成"取号 + 写热窗口 + 进归档队列"
        seq = self._push_script(
            # keys 列表要和脚本里的 KEYS[1]、KEYS[2]、KEYS[3] 一 一对应，顺序不能错
            keys=[
                # KEYS[1]：待归档队列
                self._cfg.ARCHIVE_QUEUE_KEY,
                # KEYS[2]：热消息列表
                self._cfg.HOT_LIST_KEY,
                # KEYS[3]：这个昵称专用的序号计数器
                self._cfg.SEQ_KEY_TMPL.format(nickname=nickname),
            ],
            # args 对应脚本里的 ARGV[1]、ARGV[2]
            # ensure_ascii=False 让中文原样保存，而不是变成 \uXXXX，方便排查问题
            args=[json.dumps(message, ensure_ascii=False), self._cfg.CACHE_MAX_MSG],
        )
        # 脚本返回的 seq 是 Redis 的整数（或字符串），转成 int 回填进消息
        message["seq"] = int(seq)
        # 把带 seq 的完整消息返回给上层，前端就能显示"第几条"
        return message

    # ------------------------------------------------------------------
    # 热消息读取（旁路缓存：为空时回源 MySQL 并只回填最近 200 条）
    # ------------------------------------------------------------------
    def hot_messages(self, limit):
        # 从热列表尾部取最近 limit 条（-limit 到 -1 表示倒数第 limit 条到末尾）
        raw = self.r.lrange(self._cfg.HOT_LIST_KEY, -limit, -1)
        # 命中缓存：列表不为空，直接把每一条 JSON 字符串解析成字典返回
        if raw:
            return [json.loads(item) for item in raw]
        # 未命中（例如 Redis 刚重启、热窗口被清空）：回源 MySQL 把最近消息补回来
        return self.refill_hot(limit)

    def refill_hot(self, limit):
        # 没配置持久层对象就没法回源，只能返回空列表
        if self._persistence is None:
            return []
        # MySQL 当前不可用（宕机/网络不通）也不硬查，直接降级
        if not self._persistence.is_available():
            # MySQL 不可用时降级：热窗口为空也不回源，页面展示降级提示
            return []
        # 用 try 包住查询：数据库报错不应该让整个 Web 请求 500
        try:
            # 找 MySQL 要最近 200 条消息（按时间升序返回）
            rows = self._persistence.recent_messages(self._cfg.CACHE_MAX_MSG)
        # 捕获所有 MySQL 相关异常，统一按"查不到"处理，实现优雅降级
        except pymysql.MySQLError:
            return []
        # MySQL 里也没数据（比如全新部署），直接返回空
        if not rows:
            return []
        # 准备回填：用 pipeline 把多条写命令打包，减少网络往返
        pipe = self.r.pipeline()
        # 先删掉旧的热列表，保证回填后不会有残留的脏数据
        pipe.delete(self._cfg.HOT_LIST_KEY)
        # 逐条把 MySQL 的行转成 JSON 字符串，按顺序推进热列表
        for row in rows:
            pipe.rpush(self._cfg.HOT_LIST_KEY, json.dumps(row, ensure_ascii=False))
        # 再裁一次，确保列表长度不超过上限 200
        pipe.ltrim(self._cfg.HOT_LIST_KEY, -self._cfg.CACHE_MAX_MSG, -1)
        # 一次性执行上面所有命令
        pipe.execute()
        # rows 是升序的，只把最后 limit 条（最新的）返回给调用方
        return rows[-limit:]
