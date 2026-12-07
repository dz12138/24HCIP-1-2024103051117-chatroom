"""Redis 重建脚本：从 MySQL 权威库重建可重建的 Redis 数据。

先记住一个原则：MySQL 是"权威数据源"，Redis 只是加速层。
Redis 里的很多数据丢了没关系，只要能从 MySQL 重新算出来即可。

重建内容（顺序很重要）：
1. chat:nicknames  昵称占位集合（来自 account 表）
2. chat:hot        热消息窗口最近 200 条（来自 message 表）
3. chat:seq:*      每个昵称的消息序号（来自 message 表 MAX(seq)）

为什么要按这个顺序？
- 先恢复昵称集合，保证登录/占位逻辑一开始就正确；
- 再恢复热消息窗口，保证首页能马上看到最近聊天；
- 最后恢复每个昵称的序号，防止新消息的 seq 从 1 重新开始，和 MySQL 里已有
  的 seq 冲突。三者互不依赖，但"序号最后写"最稳妥。

不重建（不可重建 / 易失状态）：会话令牌、在线集合、活跃时间、限流标记。
这些数据天然就是"临时的"，重启后重新登录、重新心跳即可，没必要也不应该重建。
归档队列与处理中队列也不清空，避免丢失尚未落库的消息。

运行：python -m src.rebuild
"""

# 导入 json：热消息在 Redis 里以 JSON 字符串形式存储，需要序列化
import json

# 导入配置类：拿到各 key 名、上限等参数
from .config import Config
# 导入持久层：从 MySQL 读账户、消息、最大序号
from .services.persistence import PersistenceService
# 导入实时层：拿到 Redis 连接来写数据
from .services.realtime import RealtimeService


def chunked(items, size=500):
    # 按固定大小切分列表，避免一次 SADD 传入过多参数（Redis 对单条命令参数有上限）
    for i in range(0, len(items), size):
        # 每次产出一段切片，例如 size=500 时依次产出 items[0:500]、items[500:1000] ...
        yield items[i : i + size]


def main():
    # 使用项目统一配置
    cfg = Config
    # 创建持久层对象，负责从 MySQL 读数据
    persistence = PersistenceService(cfg)
    # 创建实时层对象，内部持有 Redis 连接
    realtime = RealtimeService(cfg, persistence)
    # 直接复用实时层里的 Redis 连接，省得再建一个
    r = realtime.r

    # 1. 昵称集合
    # 从 account 表读出所有昵称（MySQL 是权威来源）
    nicknames = persistence.all_nicknames()
    # 先删除旧集合，避免残留 MySQL 里已经不存在的昵称
    r.delete(cfg.NICKNAME_SET_KEY)
    # 分批写入，防止昵称太多时单条 SADD 参数过长
    for chunk in chunked(nicknames):
        # *chunk 把列表展开成多个参数，一次性 SADD 一批
        r.sadd(cfg.NICKNAME_SET_KEY, *chunk)

    # 2. 热消息窗口（最近 200 条，按时间升序）
    # 从 message 表读最近 200 条，持久层内部已按时间升序返回
    rows = persistence.recent_messages(cfg.CACHE_MAX_MSG)
    # 先清空旧热窗口，避免新旧消息混在一起
    r.delete(cfg.HOT_LIST_KEY)
    # 只有查到消息才需要写入
    if rows:
        # 用 pipeline 把多条命令打包，一次网络往返发完，速度快很多
        pipe = r.pipeline()
        # 逐条把消息转成 JSON 字符串，追加到热消息列表尾部
        for row in rows:
            pipe.rpush(cfg.HOT_LIST_KEY, json.dumps(row, ensure_ascii=False))
        # 只保留最后 200 条（-200 表示倒数第 200 条，-1 表示最后一条）
        pipe.ltrim(cfg.HOT_LIST_KEY, -cfg.CACHE_MAX_MSG, -1)
        # 真正执行管道里的所有命令
        pipe.execute()

    # 3. 昵称消息序号
    # 从 message 表按昵称分组取 MAX(seq)，得到每个昵称当前的最大序号
    seq_map = persistence.max_seq_by_nickname()
    # 有数据才处理
    if seq_map:
        # 同样用管道批量写，减少往返次数
        pipe = r.pipeline()
        # 遍历"昵称 -> 最大序号"
        for nickname, max_seq in seq_map.items():
            # 把 seq 计数器写成 MySQL 里的最大值，下一条新消息就会接着递增
            pipe.set(cfg.SEQ_KEY_TMPL.format(nickname=nickname), max_seq)
        # 一次性提交所有 SET
        pipe.execute()

    # 读一下归档队列还剩多少条，仅用于提示（本脚本不会清空它）
    pending = r.llen(cfg.ARCHIVE_QUEUE_KEY)
    # 输出重建结果汇总
    print("重建完成：")
    # 重建了多少个昵称
    print(f"  昵称集合 {len(nicknames)} 个")
    # 回填了多少条热消息，以及配置的上限
    print(f"  热消息 {len(rows)} 条（上限 {cfg.CACHE_MAX_MSG}）")
    # 恢复了多少个昵称的序号
    print(f"  昵称序号 {len(seq_map)} 个")
    # 提醒还有多少消息没落库（这些不能重建，必须等 worker 处理）
    print(f"  归档队列待处理 {pending} 条（未清空）")


# 直接运行脚本时执行 main
if __name__ == "__main__":
    main()
