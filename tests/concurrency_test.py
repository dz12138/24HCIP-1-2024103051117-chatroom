"""并发正确性测试（N1）：昵称唯一与限流准确。

要验证的两件事：
1. 10 个线程同时抢同一个昵称，最终只能有 1 个成功，MySQL 里也只应该有 1 行；
2. 10 个线程同时发"完全相同的内容"，只能放行 1 次，其余 9 次被限流。

怎么模拟 10 个并发？
用 threading.Thread 创建 10 个线程，每个线程执行同一个函数（worker），
然后统一 start 让它们几乎同时开跑，最后 join 等所有线程结束再统计结果。
共享的计数列表用 threading.Lock 保护，避免"读到旧值再写回"丢计数。

并发测试的意义：单线程测试谁都能过，但真实场景是多个用户同时点登录/发消息。
只有让 10 个线程真正抢同一个资源，才能验证 Redis 的 SADD / SET NX 是否原子。

前置条件：MySQL、Redis 已启动，且已执行 sql/init.sql。
运行：python -m tests.concurrency_test
"""

# 导入 hashlib：限流 key 里的 digest 用 sha1 计算，清理时要算出一模一样的 key
import hashlib
# 导入 threading：创建多线程，模拟 10 个用户同时操作
import threading
# 导入 uuid：生成随机昵称，避免多次运行互相干扰
import uuid

# 导入 pymysql：直接连 MySQL，验证账号表最终有几行
import pymysql

# 导入项目配置：数据库连接参数
from src.config import Config
# 导入持久层：把抢到昵称的账号落库
from src.services.persistence import PersistenceService
# 导入实时层：抢占昵称、限流判定
from src.services.realtime import RealtimeService


def count_account_rows(nickname):
    # 单独建一个 MySQL 连接，只做"数行数"这一件事
    conn = pymysql.connect(
        host=Config.MYSQL_HOST,          # MySQL 地址
        port=Config.MYSQL_PORT,          # MySQL 端口
        user=Config.MYSQL_USER,          # 用户名
        password=Config.MYSQL_PASS,      # 密码
        database=Config.MYSQL_DB,        # 库名
        charset="utf8mb4",               # 字符集，支持中文
        autocommit=True,                 # 自动提交，查询后不用手动 commit
    )
    try:
        # with 语句自动管理游标，用完自动关闭
        with conn.cursor() as cur:
            # 统计指定昵称在 account 表里有几行
            cur.execute("SELECT COUNT(*) FROM account WHERE nickname = %s", (nickname,))
            # fetchone() 返回一行，[0] 就是 COUNT(*) 的结果
            return cur.fetchone()[0]
    finally:
        # 不管查询成功还是异常，最后都关闭连接，避免连接泄漏
        conn.close()


def cleanup(nickname, realtime, limit_key=None):
    # 从 Redis 昵称集合删掉测试昵称，避免污染正式数据
    realtime.r.srem(Config.NICKNAME_SET_KEY, nickname)
    # 如果传了限流 key，也一并删掉
    if limit_key:
        realtime.r.delete(limit_key)
    # 再连 MySQL 删除测试账号
    conn = pymysql.connect(
        host=Config.MYSQL_HOST,          # MySQL 地址
        port=Config.MYSQL_PORT,          # MySQL 端口
        user=Config.MYSQL_USER,          # 用户名
        password=Config.MYSQL_PASS,      # 密码
        database=Config.MYSQL_DB,        # 库名
        charset="utf8mb4",               # 字符集
        autocommit=True,                 # 自动提交
    )
    try:
        # 游标用完自动关闭
        with conn.cursor() as cur:
            # 删除该测试昵称对应的账号记录
            cur.execute("DELETE FROM account WHERE nickname = %s", (nickname,))
    finally:
        # 保证连接一定关闭
        conn.close()


def test_nickname_unique(realtime, persistence):
    # 用 "test_" 前缀 + 8 位随机串，保证每次跑的昵称都不同
    nickname = "test_" + uuid.uuid4().hex[:8]
    # 记录"抢昵称成功"的次数（多个线程会同时往里写，所以要用锁）
    successes = []
    # 创建互斥锁，保护 successes 的写入
    lock = threading.Lock()

    # 每个线程要执行的函数
    def worker():
        # claim_nickname 底层是 SADD，返回 True 表示这个线程抢到了昵称
        if realtime.claim_nickname(nickname):
            # 加锁再写，避免两个线程同时 append 导致计数错乱
            with lock:
                # 记录一次成功
                successes.append(1)
            try:
                # 抢到昵称后把账号写进 MySQL（ON DUPLICATE KEY 保证不会重复）
                persistence.ensure_account(nickname)
            except pymysql.MySQLError as exc:
                # 落库失败不影响"昵称唯一"这项判定，只打印警告
                print(f"  [警告] 账号落库失败：{exc}")

    # 创建 10 个线程，全部执行上面的 worker
    threads = [threading.Thread(target=worker) for _ in range(10)]
    # 依次启动线程（启动很快，10 个线程几乎同时开始抢）
    for t in threads:
        t.start()
    # 等待所有线程执行完毕，再继续统计结果
    for t in threads:
        t.join()

    # 去 MySQL 数一下这个昵称最终有几行
    rows = count_account_rows(nickname)
    # 判定标准：成功次数恰好 1 次，并且 MySQL 里恰好 1 行
    passed = len(successes) == 1 and rows == 1
    # 打印测试结果（PASS/FAIL）
    print(f"[昵称并发] 10 并发抢占，成功 {len(successes)} 次，账号表 {rows} 行 -> {'PASS' if passed else 'FAIL'}")
    # 清理测试数据，保持环境干净
    cleanup(nickname, realtime)
    # 返回本项是否通过
    return passed


def test_rate_limit(realtime):
    # 同样生成一个随机测试昵称
    nickname = "test_" + uuid.uuid4().hex[:8]
    # 固定内容，10 个线程发的内容完全一样，才能触发"重复内容限流"
    content = "同一内容测试"
    # 收集每个线程的限流返回值：None 表示放行，数字表示还要等几秒
    results = []
    # 互斥锁，保护 results 的写入
    lock = threading.Lock()

    # 每个线程要执行的函数
    def worker():
        # 调用限流检查：底层是 SET NX EX，只有第一个线程能设置成功
        remaining = realtime.check_rate_limit(nickname, content)
        # 加锁后把结果写进共享列表
        with lock:
            # None 或剩余秒数
            results.append(remaining)

    # 创建 10 个线程
    threads = [threading.Thread(target=worker) for _ in range(10)]
    # 启动所有线程
    for t in threads:
        t.start()
    # 等待全部结束
    for t in threads:
        t.join()

    # 统计放行次数（返回 None 的次数）
    allowed = sum(1 for r in results if r is None)
    # 收集被拒绝的结果（非 None 的都是被限流的）
    rejected = [r for r in results if r is not None]
    # 判定标准：恰好放行 1 次，其余 9 次被拒绝
    passed = allowed == 1 and len(rejected) == 9
    # 打印测试结果
    print(f"[限流并发] 10 并发发送相同内容，放行 {allowed} 次，拒绝 {len(rejected)} 次 -> {'PASS' if passed else 'FAIL'}")

    # 清理限流 key：digest 的算法必须和 realtime.check_rate_limit 里完全一致
    realtime.r.delete(
        Config.LIMIT_KEY_TMPL.format(
            nickname=nickname,   # key 模板里的昵称占位
            # 用 sha1 算 digest，取前 16 位十六进制
            digest=hashlib.sha1(f"{nickname}\n{content}".encode()).hexdigest()[:16],
        )
    )
    # 返回本项是否通过
    return passed


def main():
    # 创建持久层对象
    persistence = PersistenceService(Config)
    # 创建实时层对象，并把持久层传进去
    realtime = RealtimeService(Config, persistence)
    # 开始提示
    print("开始并发测试...")

    # 收集两项测试的结果
    results = []
    try:
        # 执行昵称唯一性测试
        results.append(test_nickname_unique(realtime, persistence))
    except pymysql.MySQLError as exc:
        # MySQL 连不上就跳过这一项，并标记为失败
        print(f"[昵称并发] 无法连接 MySQL，跳过：{exc}")
        # 记录失败，最后退出码会是 1
        results.append(False)

    try:
        # 执行限流并发测试
        results.append(test_rate_limit(realtime))
    except Exception as exc:  # noqa: BLE001
        # 任何异常都只记录、不中断，方便把两项都跑完
        print(f"[限流并发] 执行失败：{exc}")
        # 记录失败
        results.append(False)

    # 两项都通过才打印"全部通过"
    print("全部通过" if all(results) else "存在失败项")
    # 全部通过退出码 0，否则 1（方便 CI 判断）
    raise SystemExit(0 if all(results) else 1)


# 直接运行本文件时执行 main
if __name__ == "__main__":
    main()
