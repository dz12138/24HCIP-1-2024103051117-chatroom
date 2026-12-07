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

启动：python -m src.archive_worker
单轮排空后退出（用于测试）：python -m src.archive_worker --once
"""

import argparse
import json
import time

import pymysql
import redis

from .config import Config
from .services.persistence import PersistenceService


class ArchiveWorker:
    def __init__(self, config=Config, persistence=None):
        self._cfg = config
        self.persistence = persistence or PersistenceService(config)
        self.redis = redis.Redis(
            host=config.REDIS_HOST,
            port=config.REDIS_PORT,
            db=config.REDIS_DB,
            decode_responses=True,
            protocol=2,  # Redis 5.0 不支持 RESP3，显式使用 RESP2
            socket_connect_timeout=3,
        )

    def requeue_processing(self):
        """把上次未处理完的消息退回队列头部。返回退回条数。"""
        count = 0
        while True:
            item = self.redis.rpoplpush(
                self._cfg.ARCHIVE_PROCESSING_KEY, self._cfg.ARCHIVE_QUEUE_KEY
            )
            if item is None:
                break
            count += 1
        return count

    def _flush(self, batch):
        """批量归档，成功返回 True。"""
        messages = []
        for item in batch:
            try:
                messages.append(json.loads(item))
            except json.JSONDecodeError:
                # 坏数据直接丢弃，避免阻塞队列
                self.redis.lrem(self._cfg.ARCHIVE_PROCESSING_KEY, 1, item)
        if not messages:
            return True

        try:
            inserted = self.persistence.archive_messages(messages)
        except pymysql.MySQLError as exc:
            print(f"[worker] MySQL 不可用，{len(messages)} 条消息退回队列：{exc}")
            for item in reversed(batch):
                self.redis.lpush(self._cfg.ARCHIVE_QUEUE_KEY, item)
                self.redis.lrem(self._cfg.ARCHIVE_PROCESSING_KEY, 1, item)
            return False

        for item in batch:
            self.redis.lrem(self._cfg.ARCHIVE_PROCESSING_KEY, 1, item)
        print(
            f"[worker] 批次 {len(messages)} 条，实际新插入 {inserted} 条，"
            f"重复 {len(messages) - inserted} 条"
        )
        return True

    def run(self, once=False):
        restored = self.requeue_processing()
        if restored:
            print(f"[worker] 已退回 {restored} 条处理中消息")

        batch = []
        while True:
            item = self.redis.brpoplpush(
                self._cfg.ARCHIVE_QUEUE_KEY,
                self._cfg.ARCHIVE_PROCESSING_KEY,
                timeout=2,
            )
            if item is not None:
                batch.append(item)

            # 队列为空时立即刷盘，缩短落地时延（N3）
            queue_empty = item is None or self.redis.llen(self._cfg.ARCHIVE_QUEUE_KEY) == 0
            if batch and (len(batch) >= self._cfg.ARCHIVE_BATCH or queue_empty):
                if not self._flush(batch):
                    time.sleep(5)
                batch = []

            if once and item is None:
                # 队列已空，排空后退出
                break


def main():
    parser = argparse.ArgumentParser(description="聊天室消息归档 worker")
    parser.add_argument("--once", action="store_true", help="排空队列后退出")
    args = parser.parse_args()

    print("[worker] 启动，按 Ctrl+C 退出")
    worker = ArchiveWorker()
    try:
        worker.run(once=args.once)
    except KeyboardInterrupt:
        print("\n[worker] 已停止")


if __name__ == "__main__":
    main()
