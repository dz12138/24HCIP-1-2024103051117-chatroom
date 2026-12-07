"""归档 worker：把 Redis 归档队列中的消息批量、幂等地写入 MySQL。

它在整个架构里的位置：
Flask 发消息只写 Redis（快），worker 在后台把 Redis 里的新消息搬到 MySQL（久）。
这就是"写后异步落库 Write-Behind"，发送接口的延迟不受 MySQL 影响。

可靠性设计（答辩重点）：
- 用 BRPOPLPUSH(queue -> processing) 取消息：消息不是直接删除，而是
  先转移到 processing 列表，处理成功后才从 processing 删除；
- 如果 worker 进程被强杀，消息还留在 processing 里，下次启动会先把它
  退回 queue，因此不会丢；
- 如果 MySQL 挂了，整批消息退回 queue，5 秒后重试；
- MySQL 用 INSERT IGNORE + msg_id 唯一索引，重复投递会被丢弃（幂等）。

为什么不用 BRPOP？
BRPOP 一取走就从 Redis 删掉了。如果刚取到消息、还没写进 MySQL，进程就被 kill，
这条消息就永久消失了。BRPOPLPUSH 是"原子地搬运"：消息要么还在 queue，
要么已经完整躺在 processing，不会出现"两边都没有"的空档。

processing 列表的作用：
它相当于"正在处理中"的暂存区。只有 MySQL 写成功后才把消息从 processing 删掉；
worker 启动时先把 processing 里残留的消息搬回 queue，从而做到"至少投递一次"。

启动：python -m src.archive_worker
单轮排空后退出（用于测试）：python -m src.archive_worker --once
"""

# 导入 argparse：解析命令行参数，比如 --once
import argparse
# 导入 json：Redis 里存的是 JSON 字符串，要解析成字典才能写进 MySQL
import json
# 导入 time：MySQL 出错时用它暂停 5 秒再重试
import time

# 导入 pymysql：专门用来捕获 MySQL 的连接/执行异常
import pymysql
# 导入 redis：连接 Redis，操作归档队列
import redis

# 从项目里导入配置类：数据库地址、key 名、批大小都放在 Config 里
from .config import Config
# 从项目里导入持久层：真正执行"批量 INSERT IGNORE 写 MySQL"的类
from .services.persistence import PersistenceService


class ArchiveWorker:
    def __init__(self, config=Config, persistence=None):
        # 保存配置类（默认用项目统一配置），后面用 self._cfg 读取各种参数
        self._cfg = config
        # 如果外部传了持久层对象就复用，没传就自己建一个（测试时可传假对象替换）
        self.persistence = persistence or PersistenceService(config)
        # 创建 Redis 客户端，worker 靠它消费归档队列
        self.redis = redis.Redis(
            host=config.REDIS_HOST,          # Redis 地址（.env 可配，默认 127.0.0.1）
            port=config.REDIS_PORT,          # Redis 端口（默认 6379）
            db=config.REDIS_DB,              # 选用的 Redis 库编号（默认 0）
            decode_responses=True,           # 读出来直接是 str，不用再手动 decode
            protocol=2,  # Redis 5.0 不支持 RESP3，显式使用 RESP2
            socket_connect_timeout=3,        # 连接超时 3 秒，防止 Redis 挂了把程序卡死
        )

    def requeue_processing(self):
        """把上次未处理完的消息退回队列头部。返回退回条数。"""
        # 计数器：记录这次一共退回了多少条消息
        count = 0
        # 循环搬运，直到 processing 列表被搬空为止
        while True:
            # RPOPLPUSH：从 processing 尾部弹出一条，同时压回 queue 头部
            # 用一条原子命令搬运，不会出现"弹出了却还没压回"的丢消息瞬间
            item = self.redis.rpoplpush(
                self._cfg.ARCHIVE_PROCESSING_KEY,   # 源列表：处理中队列
                self._cfg.ARCHIVE_QUEUE_KEY          # 目标列表：待归档队列
            )
            # 返回 None 说明 processing 已经空了，可以结束循环
            if item is None:
                break
            # 成功搬回一条，计数加一
            count += 1
        # 把退回条数交给调用方，方便打印日志
        return count

    def _flush(self, batch):
        """批量归档，成功返回 True。"""
        # 用来暂存"解析成功"的消息字典
        messages = []
        # 逐条解析这批原始 JSON 字符串
        for item in batch:
            try:
                # JSON 转成 Python 字典，追加进待入库列表
                messages.append(json.loads(item))
            except json.JSONDecodeError:
                # 坏数据直接丢弃，避免阻塞队列
                # 从 processing 中删掉这一条（1 表示只删 1 个，item 是要删的值）
                self.redis.lrem(self._cfg.ARCHIVE_PROCESSING_KEY, 1, item)
        # 整批都是坏数据时，相当于"处理完成"，直接返回成功
        if not messages:
            return True

        try:
            # 调用持久层批量写 MySQL；返回真正新插入的条数（重复的会被忽略）
            inserted = self.persistence.archive_messages(messages)
        except pymysql.MySQLError as exc:
            # MySQL 挂了：先把这批发到控制台，方便排查
            print(f"[worker] MySQL 不可用，{len(messages)} 条消息退回队列：{exc}")
            # 倒序遍历，把消息逐条压回 queue 头部，恢复成原来的顺序
            for item in reversed(batch):
                # LPUSH 压到 queue 头部（配合倒序，整体顺序不变）
                self.redis.lpush(self._cfg.ARCHIVE_QUEUE_KEY, item)
                # 同时从 processing 删掉，避免下次启动重复搬回
                self.redis.lrem(self._cfg.ARCHIVE_PROCESSING_KEY, 1, item)
            # 告诉调用方"这次失败"，调用方会 sleep 后再试
            return False

        # 写库成功，把这批消息从 processing 中逐条删除（确认"已处理完"）
        for item in batch:
            self.redis.lrem(self._cfg.ARCHIVE_PROCESSING_KEY, 1, item)
        # 打印本轮统计：总数、新插入数、因 msg_id 重复被忽略的条数
        print(
            f"[worker] 批次 {len(messages)} 条，实际新插入 {inserted} 条，"
            f"重复 {len(messages) - inserted} 条"
        )
        # 处理成功
        return True

    def run(self, once=False):
        # 启动先把上次残留的"处理中"消息搬回队列，防止崩溃导致丢消息
        restored = self.requeue_processing()
        # 如果有残留消息，打印出来让使用者知道
        if restored:
            print(f"[worker] 已退回 {restored} 条处理中消息")

        # 当前积攒的待刷盘消息，攒够一批或队列空了就统一写 MySQL
        batch = []
        # worker 主循环：不停从队列取消息
        while True:
            # BRPOPLPUSH：阻塞最多 2 秒从 queue 尾部取一条，并原子转移到 processing
            # timeout=2 让循环有"喘气"的机会，方便检查是否该刷盘、是否该退出
            item = self.redis.brpoplpush(
                self._cfg.ARCHIVE_QUEUE_KEY,        # 源列表：待归档队列
                self._cfg.ARCHIVE_PROCESSING_KEY,   # 目标列表：处理中队列
                timeout=2,
            )
            # 取到了消息就放进当前批次
            if item is not None:
                batch.append(item)

            # 队列为空时立即刷盘，缩短落地时延（N3）
            # 两种情况算"空了"：本次阻塞超时没取到，或者取到后队列刚好被取空
            queue_empty = item is None or self.redis.llen(self._cfg.ARCHIVE_QUEUE_KEY) == 0
            # 有消息，并且（攒够一批 或 队列已空）就触发一次刷盘
            if batch and (len(batch) >= self._cfg.ARCHIVE_BATCH or queue_empty):
                # 刷盘失败（通常是 MySQL 故障）就等 5 秒再继续，给数据库恢复时间
                if not self._flush(batch):
                    time.sleep(5)
                # 无论成功失败都清空本批次，失败的那批已经退回 queue 了
                batch = []

            # --once 模式：本次没取到消息说明队列已排空，可以退出
            if once and item is None:
                # 队列已空，排空后退出
                break


def main():
    # 创建命令行解析器，description 会显示在 --help 里
    parser = argparse.ArgumentParser(description="聊天室消息归档 worker")
    # 添加 --once 开关：带上它就跑一轮、排空后退出（测试用）
    parser.add_argument("--once", action="store_true", help="排空队列后退出")
    # 真正解析命令行参数
    args = parser.parse_args()

    # 启动提示
    print("[worker] 启动，按 Ctrl+C 退出")
    # 实例化 worker，开始工作
    worker = ArchiveWorker()
    try:
        # 进入主循环；--once 决定是否排空后退出
        worker.run(once=args.once)
    except KeyboardInterrupt:
        # 用户按 Ctrl+C 时优雅退出，不打印一大段报错
        print("\n[worker] 已停止")


# 只有直接运行本文件时才执行 main；被 import 时不会自动跑
if __name__ == "__main__":
    main()
