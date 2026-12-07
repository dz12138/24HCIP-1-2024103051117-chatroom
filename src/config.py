import os

from dotenv import load_dotenv

# 加载 .env 文件
load_dotenv()


class Config:
    # MySQL（权威持久层）
    MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
    MYSQL_PORT = int(os.getenv("MYSQL_PORT", 3306))
    MYSQL_USER = os.getenv("MYSQL_USER", "root")
    MYSQL_PASS = os.getenv("MYSQL_PASS", "")
    MYSQL_DB = os.getenv("MYSQL_DB", "chat_room")

    # Redis（实时缓存与状态层）
    REDIS_HOST = os.getenv("REDIS_HOST", "127.0.0.1")
    REDIS_PORT = int(os.getenv("REDIS_PORT", 6379))
    REDIS_DB = int(os.getenv("REDIS_DB", 0))

    # Flask
    SECRET_KEY = os.getenv("SECRET_KEY", "trae-dev-secret-change-me")

    # Redis key 统一前缀，详见 docs/storage-schema.md
    KEY_PREFIX = "chat:"
    NICKNAME_SET_KEY = "chat:nicknames"          # 集合：昵称原子占位
    HOT_LIST_KEY = "chat:hot"                    # 列表：最近热消息
    ONLINE_SET_KEY = "chat:online"               # 集合：在线昵称
    ACTIVITY_HASH_KEY = "chat:activity"          # 哈希：昵称 -> 最近活跃时间
    SESSION_KEY_TMPL = "chat:session:{token}"    # 字符串：会话令牌 -> 昵称
    LIMIT_KEY_TMPL = "chat:limit:{nickname}:{digest}"  # 字符串：刷屏限流标记
    SEQ_KEY_TMPL = "chat:seq:{nickname}"         # 字符串：昵称消息序号

    # 归档队列（Redis 内部使用）
    ARCHIVE_QUEUE_KEY = "chat:archive:queue"     # 列表：待归档消息
    ARCHIVE_PROCESSING_KEY = "chat:archive:processing"  # 列表：处理中消息

    # 业务配置
    SESSION_EXPIRE_SEC = 30 * 60   # 会话 30 分钟过期
    MSG_LIMIT_SEC = 120           # 重复消息限流 120s
    CACHE_MAX_MSG = 200           # Redis 最多缓存 200 条热消息
    PAGE_SIZE = 20                # 历史消息每页 20 条
    HOT_PAGE_SIZE = 20            # 首屏显示最近 20 条
    MAX_NICK_LEN = 32             # 昵称长度上限
    MSG_MAX_LEN = 500             # 单条消息长度上限
    ONLINE_TIMEOUT_SEC = 10 * 60  # 10 分钟无活动视为离线
    ARCHIVE_BATCH = 50            # 归档批大小
