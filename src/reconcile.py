"""对账脚本：比对 Redis 与 MySQL 的差异，只报告不修复。

为什么要对账？
Redis 是加速层，正常情况下应该和 MySQL 保持一致。但如果 worker 挂了、
消息还没落库、或者有人手工改了数据，两边就可能对不上。对账就是做一次
"体检"，把差异列出来，方便判断是否需要运行 rebuild 或 worker。

校验项：
1. 昵称集合 vs account 表
2. 热消息窗口（最近 200 条）vs message 表最近 200 条
3. 热窗口长度是否超过上限

这个脚本只读不写，不会修改任何数据（安全，可以随时跑）。

运行：python -m src.reconcile
退出码：0 表示差异为 0，1 表示存在差异。
"""

# 导入 json：热消息是 JSON 字符串，要解析出 msg_id
import json
# 导入 sys：用 sys.exit 设置进程退出码（0 通过 / 1 有差异）
import sys

# 导入配置类：拿 Redis key 名、热窗口上限
from .config import Config
# 导入持久层：从 MySQL 读权威数据
from .services.persistence import PersistenceService
# 导入实时层：拿 Redis 连接
from .services.realtime import RealtimeService


def main():
    # 使用项目统一配置
    cfg = Config
    # 持久层对象，用来读 MySQL
    persistence = PersistenceService(cfg)
    # 实时层对象，内部拿着 Redis 连接
    realtime = RealtimeService(cfg, persistence)
    # 复用实时层的 Redis 连接
    r = realtime.r

    # 差异计数器：最后用它决定退出码
    problems = 0
    # 统计还没落库的消息（待归档 + 处理中），这类消息会让热窗口和 MySQL 不一致
    pending = r.llen(cfg.ARCHIVE_QUEUE_KEY) + r.llen(cfg.ARCHIVE_PROCESSING_KEY)
    # 如果还有积压，先提醒一句，避免把"正常延迟"误判成"数据丢失"
    if pending:
        print(f"[提示] 归档队列还有 {pending} 条未落库，建议先运行 worker 再对账")

    # 1. 昵称集合
    # 从 Redis 读出昵称集合（转成 set 方便做差集）
    redis_nicks = set(r.smembers(cfg.NICKNAME_SET_KEY))
    # 从 MySQL 读出昵称集合
    mysql_nicks = set(persistence.all_nicknames())
    # 只在 Redis 有、MySQL 没有：通常是 MySQL 写入失败或有人手工加的
    only_redis = redis_nicks - mysql_nicks
    # 只在 MySQL 有、Redis 没有：通常是 Redis 丢了数据，需要重建
    only_mysql = mysql_nicks - redis_nicks
    # 打印两边各自的数量
    print(f"昵称集合：Redis {len(redis_nicks)} 个，MySQL {len(mysql_nicks)} 个")
    # 打印差异明细，最多展示 10 个，避免刷屏
    print(f"  仅 Redis 有 {len(only_redis)} 个：{sorted(only_redis)[:10]}")
    # 打印另一方向的差异明细
    print(f"  仅 MySQL 有 {len(only_mysql)} 个：{sorted(only_mysql)[:10]}")
    # 两个方向的差异都算问题，累加到总数
    problems += len(only_redis) + len(only_mysql)

    # 2. 热窗口消息
    # 读出 Redis 热窗口里的所有消息，解析 JSON 后取出 msg_id
    hot_ids = [
        json.loads(item).get("msg_id")   # 取 msg_id，取不到就返回 None
        for item in r.lrange(cfg.HOT_LIST_KEY, 0, -1)   # 0 到 -1 表示整个列表
    ]
    # 从 MySQL 读最近 200 条消息的 msg_id，作为对照标准
    mysql_ids = persistence.max_archived_msg_ids(cfg.CACHE_MAX_MSG)
    # MySQL 有但 Redis 热窗口没有：消息可能被 LTRIM 挤掉或 Redis 丢失
    missing = set(mysql_ids) - set(hot_ids)
    # Redis 热窗口有但 MySQL 没有：说明这些消息还没落库（worker 积压）
    extra = set(hot_ids) - set(mysql_ids)
    # 打印两边条数
    print(f"热窗口：Redis {len(hot_ids)} 条，MySQL 最近 {len(mysql_ids)} 条")
    # 打印缺失和多出的条数
    print(f"  热窗口缺少 {len(missing)} 条，多出 {len(extra)} 条")
    # 差异累加
    problems += len(missing) + len(extra)

    # 3. 容量约束
    # 读热窗口当前长度
    hot_len = r.llen(cfg.HOT_LIST_KEY)
    # 长度超过配置上限就是异常（说明 LTRIM 没生效或有人手工写入）
    if hot_len > cfg.CACHE_MAX_MSG:
        # 明确报错
        print(f"[错误] 热窗口长度 {hot_len} 超过上限 {cfg.CACHE_MAX_MSG}")
        # 长度超限本身也算一处问题
        problems += 1
    else:
        # 长度正常
        print(f"热窗口长度 {hot_len}，未超过上限 {cfg.CACHE_MAX_MSG}")

    # 只要有任何差异，就打印总数并以退出码 1 结束（方便脚本/CI 判断）
    if problems:
        print(f"对账结果：存在 {problems} 处差异")
        # 非 0 退出码表示"检查未通过"
        sys.exit(1)
    # 没有任何差异，正常退出
    print("对账结果：差异为 0")


# 直接运行脚本时执行 main
if __name__ == "__main__":
    main()
