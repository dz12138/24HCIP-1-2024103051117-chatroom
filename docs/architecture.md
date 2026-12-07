# 架构说明

## 1. 架构类型

分层单体（Layered Monolith）+ 旁路缓存（Cache-Aside）+ 热冷分层存储（Hot-Cold Tiering）。

- MySQL 8.0：权威持久层，保存账号、消息、审计日志。
- Redis 5.0+：实时服务层，保存会话、热消息、在线状态、限流标记，是可从 MySQL 重建的加速层。

## 2. 架构图

```mermaid
flowchart LR
    Browser[浏览器] --> View[视图层 Flask 路由/模板]
    View --> Realtime[实时服务层]
    View --> Persist[持久服务层]
    Realtime --> Redis[(Redis 热区)]
    Persist --> MySQL[(MySQL 冷区)]
    Worker[归档 Worker] -->|BRPOPLPUSH 批量取| Redis
    Worker -->|INSERT IGNORE 幂等归档| MySQL
    Rebuild[重建脚本] -->|全量/限量回填| Redis
    Rebuild -->|读取权威数据| MySQL
    Reconcile[对账脚本] --> Redis
    Reconcile --> MySQL
```

架构图（PNG 版本，可直接用于报告与演示）：

![系统架构图](architecture.png)

## 3. 分层职责

| 层/组件 | 职责 | 禁止事项 |
| --- | --- | --- |
| 视图层 `src/app.py` + `templates/` | 页面渲染、Cookie 下发读取、表单校验、JSON API | 不直接连接 Redis/MySQL |
| 实时服务层 `src/services/realtime.py` | 昵称占位、令牌签发校验、热消息窗口、刷屏判定、在线集合与心跳 | 不落库、不做历史分页 |
| 持久服务层 `src/services/persistence.py` | 账号落库、消息归档、登录审计、历史分页 | 不参与毫秒级限流判定 |
| 归档机制 `src/archive_worker.py` | 批量、幂等把新增消息写入 MySQL | 不修改热窗口内容 |
| Redis 热区 | 当前会话、最近 200 条消息、在线状态、限流标记 | 不作唯一数据源 |
| MySQL 冷区 | 历史消息、账号、审计日志 | 不承担实时判定 |

## 4. 硬性约束落实

| 约束 | 实现位置 |
| --- | --- |
| A1 视图层不得出现存储客户端调用 | `src/app.py` 只调用服务层，模板与静态资源无存储调用 |
| A2 判断加写入必须单条命令 | 昵称 `SADD`；限流 `SET NX EX`；发消息用 Lua 脚本一次完成 `INCR + RPUSH + LTRIM + LPUSH` |
| A3 Redis 不得作为唯一数据源 | 热消息、昵称集合可从 MySQL 重建；会话/在线/限流允许丢失 |
| A4 为什么不能只用 Redis | 见 `docs/consistency.md` 第 5 节 |

## 5. 进程与端口

| 进程 | 启动命令 | 依赖 |
| --- | --- | --- |
| Flask 应用 | `python -m src.app` | Redis、MySQL |
| 归档 Worker | `python -m src.archive_worker` | Redis、MySQL |
| 重建脚本 | `python -m src.rebuild` | Redis、MySQL |
| 对账脚本 | `python -m src.reconcile` | Redis、MySQL |
