"""发送接口延迟测试（N2）与热窗口容量校验（F7）。

只压测 Redis 实时写入链路（与 /api/send 调用一致），不依赖归档 worker。
前置条件：Redis 已启动。
运行：python -m tests.bench_send [消息条数]
"""

import statistics
import sys
import time
import uuid

from src.config import Config
from src.services.realtime import RealtimeService


def percentile(values, pct):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(int(len(ordered) * pct), len(ordered) - 1)
    return ordered[index]


def main():
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 1000
    realtime = RealtimeService(Config)
    nickname = "bench_" + uuid.uuid4().hex[:8]

    # 预热
    for _ in range(10):
        realtime.send_message(nickname, "warmup-" + uuid.uuid4().hex)

    costs = []
    start_wall = time.time()
    for i in range(total):
        begin = time.perf_counter()
        realtime.send_message(nickname, f"压测消息 {i} {uuid.uuid4().hex[:8]}")
        costs.append((time.perf_counter() - begin) * 1000)
    elapsed = time.time() - start_wall

    hot_len = realtime.r.llen(Config.HOT_LIST_KEY)
    avg = statistics.mean(costs)
    p50 = percentile(costs, 0.50)
    p95 = percentile(costs, 0.95)
    print(f"发送 {total} 条，总耗时 {elapsed:.2f}s，吞吐 {total / elapsed:.0f} 条/秒")
    print(f"单条耗时：平均 {avg:.2f}ms，P50 {p50:.2f}ms，P95 {p95:.2f}ms")
    print(f"热窗口长度 {hot_len}（上限 {Config.CACHE_MAX_MSG}）")
    if hot_len > Config.CACHE_MAX_MSG:
        print("F7 容量控制：FAIL")
        raise SystemExit(1)
    print("F7 容量控制：PASS")
    if p95 <= 100:
        print("N2 P95 <= 100ms：PASS")
    else:
        print("N2 P95 <= 100ms：FAIL（建议在无归档 worker 干扰的环境复测）")


if __name__ == "__main__":
    main()
