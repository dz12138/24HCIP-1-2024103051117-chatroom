"""Redis 重建脚本：从 MySQL 权威库重建可重建的 Redis 数据。

重建内容：
1. chat:nicknames  昵称占位集合（来自 account 表）
2. chat:hot        热消息窗口最近 200 条（来自 message 表）
3. chat:seq:*      每个昵称的消息序号（来自 message 表 MAX(seq)）

不重建（不可重建 / 易失状态）：会话令牌、在线集合、活跃时间、限流标记。
归档队列与处理中队列也不清空，避免丢失尚未落库的消息。

运行：python -m src.rebuild
"""

import json

from .config import Config
from .services.persistence import PersistenceService
from .services.realtime import RealtimeService


def chunked(items, size=500):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def main():
    cfg = Config
    persistence = PersistenceService(cfg)
    realtime = RealtimeService(cfg, persistence)
    r = realtime.r

    # 1. 昵称集合
    nicknames = persistence.all_nicknames()
    r.delete(cfg.NICKNAME_SET_KEY)
    for chunk in chunked(nicknames):
        r.sadd(cfg.NICKNAME_SET_KEY, *chunk)

    # 2. 热消息窗口（最近 200 条，按时间升序）
    rows = persistence.recent_messages(cfg.CACHE_MAX_MSG)
    r.delete(cfg.HOT_LIST_KEY)
    if rows:
        pipe = r.pipeline()
        for row in rows:
            pipe.rpush(cfg.HOT_LIST_KEY, json.dumps(row, ensure_ascii=False))
        pipe.ltrim(cfg.HOT_LIST_KEY, -cfg.CACHE_MAX_MSG, -1)
        pipe.execute()

    # 3. 昵称消息序号
    seq_map = persistence.max_seq_by_nickname()
    if seq_map:
        pipe = r.pipeline()
        for nickname, max_seq in seq_map.items():
            pipe.set(cfg.SEQ_KEY_TMPL.format(nickname=nickname), max_seq)
        pipe.execute()

    pending = r.llen(cfg.ARCHIVE_QUEUE_KEY)
    print("重建完成：")
    print(f"  昵称集合 {len(nicknames)} 个")
    print(f"  热消息 {len(rows)} 条（上限 {cfg.CACHE_MAX_MSG}）")
    print(f"  昵称序号 {len(seq_map)} 个")
    print(f"  归档队列待处理 {pending} 条（未清空）")


if __name__ == "__main__":
    main()
