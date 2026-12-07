"""发送接口延迟测试（N2）与热窗口容量校验（F7）。

测试目标：
1. N2：单条消息从"写入 Redis"到"返回"的耗时，P95 应 <= 100ms；
2. F7：连续发很多条后，Redis 热窗口长度不能超过 200（LTRIM 生效）。

只压测 Redis 实时写入链路（与 /api/send 调用一致），不依赖归档 worker。
因为 worker 是否在跑不影响发送速度——这正是"写后异步落库"的意义：
发消息只写 Redis，所以哪怕 MySQL 很慢，聊天也不会卡。

统计方法：
- 每条消息用 time.perf_counter() 记录开始/结束，算出单条毫秒耗时；
- 总耗时用 time.time()，算吞吐（条/秒）；
- 把所有单条耗时排序后取分位数：P50 是中位数，P95 表示 95% 的请求都比它快。

前置条件：Redis 已启动。
运行：python -m tests.bench_send [消息条数]
"""

# 导入 statistics：直接算平均值
import statistics
# 导入 sys：读取命令行参数（消息条数）
import sys
# 导入 time：perf_counter 精确计时，time 算总耗时
import time
# 导入 uuid：生成随机昵称和随机消息内容，避免限流干扰压测
import uuid

# 导入项目配置：热窗口 key 和上限
from src.config import Config
# 导入实时层：复用真实的 send_message 逻辑
from src.services.realtime import RealtimeService


def percentile(values, pct):
    # 先排序，分位数必须基于有序数据
    ordered = sorted(values)
    # 空列表没有分位数，返回 0 避免报错
    if not ordered:
        return 0.0
    # 用"长度 * 百分比"定位下标；min 防止下标越界（pct=1 时可能等于长度）
    index = min(int(len(ordered) * pct), len(ordered) - 1)
    # 返回对应位置的值
    return ordered[index]


def main():
    # 从命令行取消息条数；没传就默认 1000 条
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 1000
    # 创建实时层对象（只需要 Redis，不传持久层）
    realtime = RealtimeService(Config)
    # 生成压测专用昵称，每次运行都不同（不同昵称的 seq 互不影响）
    nickname = "bench_" + uuid.uuid4().hex[:8]

    # 预热
    # 先发 10 条，让 Redis 连接、Lua 脚本加载等初始化工作提前完成，
    # 避免把它们算进后面的正式计时，导致数据忽高忽低
    for _ in range(10):
        # 内容带随机串，避免被"重复内容限流"拦住
        realtime.send_message(nickname, "warmup-" + uuid.uuid4().hex)

    # 保存每条消息的耗时（毫秒）
    costs = []
    # 记录整轮压测的墙钟开始时间，用来算总吞吐
    start_wall = time.time()
    # 正式压测：连续发 total 条
    for i in range(total):
        # perf_counter 精度最高，适合测单次调用耗时
        begin = time.perf_counter()
        # 调用真实发送逻辑：Lua 脚本原子完成序号、热窗口、归档队列写入
        realtime.send_message(nickname, f"压测消息 {i} {uuid.uuid4().hex[:8]}")
        # 结束时间减开始时间，乘 1000 换算成毫秒后存起来
        costs.append((time.perf_counter() - begin) * 1000)
    # 整轮总耗时（秒）
    elapsed = time.time() - start_wall

    # 读取热窗口当前长度，检查是否被 LTRIM 控制在 200 以内
    hot_len = realtime.r.llen(Config.HOT_LIST_KEY)
    # 计算平均单条耗时
    avg = statistics.mean(costs)
    # 计算 P50（中位数）
    p50 = percentile(costs, 0.50)
    # 计算 P95（95% 的请求都快于这个值）
    p95 = percentile(costs, 0.95)
    # 打印吞吐：总条数 / 总秒数
    print(f"发送 {total} 条，总耗时 {elapsed:.2f}s，吞吐 {total / elapsed:.0f} 条/秒")
    # 打印单条延迟统计
    print(f"单条耗时：平均 {avg:.2f}ms，P50 {p50:.2f}ms，P95 {p95:.2f}ms")
    # 打印热窗口长度和上限
    print(f"热窗口长度 {hot_len}（上限 {Config.CACHE_MAX_MSG}）")
    # F7：热窗口超限说明 LTRIM 没起作用，直接判失败
    if hot_len > Config.CACHE_MAX_MSG:
        # 打印失败原因
        print("F7 容量控制：FAIL")
        # 以退出码 1 结束，方便脚本判断
        raise SystemExit(1)
    # 容量校验通过
    print("F7 容量控制：PASS")
    # N2：P95 小于等于 100ms 才算达标
    if p95 <= 100:
        # 达标
        print("N2 P95 <= 100ms：PASS")
    else:
        # 不达标时提示可能是归档 worker 在抢 Redis/MySQL 资源
        print("N2 P95 <= 100ms：FAIL（建议在无归档 worker 干扰的环境复测）")


# 直接运行本文件时执行 main
if __name__ == "__main__":
    main()
