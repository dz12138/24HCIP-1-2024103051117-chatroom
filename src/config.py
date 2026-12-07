"""配置模块：把 MySQL、Redis、Flask 以及聊天室业务参数集中放在一个类里。

为什么单独抽一个文件？
- 数据库地址、端口、密码这类"会随环境变化"的值统一从环境变量读取，
  同一份代码拿去同学的电脑、老师的电脑或服务器上都能直接跑，不用改代码。
- 会话多久过期、消息最多缓存多少条这类业务常量集中写在这里，
  视图层和服务层只引用配置，不在代码里散落"魔法数字"，答辩时也容易讲清每个数字的含义。
"""

import os  # 标准库：用来读取环境变量（如 MYSQL_HOST），并给没配置的项提供默认值

from dotenv import load_dotenv  # 第三方库 python-dotenv：把 .env 文件里的键值对读进环境变量

# 加载 .env 文件
# 执行这一行后，项目根目录 .env 里写的 MYSQL_PASS=xxx 等才会变成环境变量，
# 下面的 os.getenv 才能取到。没有 .env 文件也不会报错，只是所有项都走默认值。
load_dotenv()


class Config:
    """配置类：所有配置项都以类属性的形式保存，其他模块直接用 Config.XXX 访问。

    这里不需要实例化对象，因为配置是全局只读的，用类属性访问最直观、最省事。
    """

    # MySQL（权威持久层）：聊天记录最终都要落到 MySQL，它是数据的"真相"存储地
    MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")  # 数据库主机地址，默认本机
    MYSQL_PORT = int(os.getenv("MYSQL_PORT", 3306))    # 端口；环境变量是字符串，所以用 int() 转成数字
    MYSQL_USER = os.getenv("MYSQL_USER", "root")       # 数据库用户名，默认 root
    MYSQL_PASS = os.getenv("MYSQL_PASS", "")           # 数据库密码，默认空字符串（本机开发常见）
    MYSQL_DB = os.getenv("MYSQL_DB", "chat_room")      # 要使用的库名，默认 chat_room

    # Redis（实时缓存与状态层）：热消息、在线状态、限流都靠它，因为内存读写比磁盘快得多
    REDIS_HOST = os.getenv("REDIS_HOST", "127.0.0.1")  # Redis 主机地址，默认本机
    REDIS_PORT = int(os.getenv("REDIS_PORT", 6379))    # Redis 默认端口 6379，转成整数方便传参
    REDIS_DB = int(os.getenv("REDIS_DB", 0))           # Redis 逻辑库编号，0 是默认库

    # Flask
    SECRET_KEY = os.getenv("SECRET_KEY", "trae-dev-secret-change-me")  # 会话签名密钥；默认值只能用于本地开发

    # Redis key 统一前缀，详见 docs/storage-schema.md
    # 为什么统一加前缀：同一个 Redis 库可能被别的程序共用，统一用 chat: 开头
    # 既不会和别人 key 冲突，也方便用 SCAN chat:* 一次性排查本项目的全部数据。
    KEY_PREFIX = "chat:"
    NICKNAME_SET_KEY = "chat:nicknames"          # 集合：昵称原子占位
    HOT_LIST_KEY = "chat:hot"                    # 列表：最近热消息
    ONLINE_SET_KEY = "chat:online"               # 集合：在线昵称
    ACTIVITY_HASH_KEY = "chat:activity"          # 哈希：昵称 -> 最近活跃时间
    SESSION_KEY_TMPL = "chat:session:{token}"    # 字符串：会话令牌 -> 昵称
    LIMIT_KEY_TMPL = "chat:limit:{nickname}:{digest}"  # 字符串：刷屏限流标记
    SEQ_KEY_TMPL = "chat:seq:{nickname}"         # 字符串：昵称消息序号

    # 归档队列（Redis 内部使用）
    # 这两条列表配合实现"可靠队列"：消息先待归档，被取走处理时挪到 processing，
    # 处理成功才真正删除，中途崩溃也能从 processing 里找回来补写。
    ARCHIVE_QUEUE_KEY = "chat:archive:queue"     # 列表：待归档消息
    ARCHIVE_PROCESSING_KEY = "chat:archive:processing"  # 列表：处理中消息

    # 业务配置
    SESSION_EXPIRE_SEC = 30 * 60   # 会话 30 分钟过期（30 分钟 * 60 秒）
    MSG_LIMIT_SEC = 120           # 重复消息限流 120s
    CACHE_MAX_MSG = 200           # Redis 最多缓存 200 条热消息
    PAGE_SIZE = 20                # 历史消息每页 20 条
    HOT_PAGE_SIZE = 20            # 首屏显示最近 20 条
    MAX_NICK_LEN = 32             # 昵称长度上限
    MSG_MAX_LEN = 500             # 单条消息长度上限
    ONLINE_TIMEOUT_SEC = 10 * 60  # 10 分钟无活动视为离线
    ARCHIVE_BATCH = 50            # 归档批大小
