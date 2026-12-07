"""对账脚本：比对 Redis 与 MySQL 的差异，只报告不修复。

校验项：
1. 昵称集合 vs account 表
2. 热消息窗口（最近 200 条）vs message 表最近 200 条
3. 热窗口长度是否超过上限

运行：python -m src.reconcile
退出码：0 表示差异为 0，1 表示存在差异。
"""

import json
import sys

from .config import Config
from .services.persistence import PersistenceService
from .services.realtime import RealtimeService


def main():
    cfg = Config
    persistence = PersistenceService(cfg)
    realtime = RealtimeService(cfg, persistence)
    r = realtime.r

    problems = 0
    pending = r.llen(cfg.ARCHIVE_QUEUE_KEY) + r.llen(cfg.ARCHIVE_PROCESSING_KEY)
    if pending:
        print(f"[提示] 归档队列还有 {pending} 条未落库，建议先运行 worker 再对账")

    # 1. 昵称集合
    redis_nicks = set(r.smembers(cfg.NICKNAME_SET_KEY))
    mysql_nicks = set(persistence.all_nicknames())
    only_redis = redis_nicks - mysql_nicks
    only_mysql = mysql_nicks - redis_nicks
    print(f"昵称集合：Redis {len(redis_nicks)} 个，MySQL {len(mysql_nicks)} 个")
    print(f"  仅 Redis 有 {len(only_redis)} 个：{sorted(only_redis)[:10]}")
    print(f"  仅 MySQL 有 {len(only_mysql)} 个：{sorted(only_mysql)[:10]}")
    problems += len(only_redis) + len(only_mysql)

    # 2. 热窗口消息
    hot_ids = [
        json.loads(item).get("msg_id")
        for item in r.lrange(cfg.HOT_LIST_KEY, 0, -1)
    ]
    mysql_ids = persistence.max_archived_msg_ids(cfg.CACHE_MAX_MSG)
    missing = set(mysql_ids) - set(hot_ids)
    extra = set(hot_ids) - set(mysql_ids)
    print(f"热窗口：Redis {len(hot_ids)} 条，MySQL 最近 {len(mysql_ids)} 条")
    print(f"  热窗口缺少 {len(missing)} 条，多出 {len(extra)} 条")
    problems += len(missing) + len(extra)

    # 3. 容量约束
    hot_len = r.llen(cfg.HOT_LIST_KEY)
    if hot_len > cfg.CACHE_MAX_MSG:
        print(f"[错误] 热窗口长度 {hot_len} 超过上限 {cfg.CACHE_MAX_MSG}")
        problems += 1
    else:
        print(f"热窗口长度 {hot_len}，未超过上限 {cfg.CACHE_MAX_MSG}")

    if problems:
        print(f"对账结果：存在 {problems} 处差异")
        sys.exit(1)
    print("对账结果：差异为 0")


if __name__ == "__main__":
    main()
