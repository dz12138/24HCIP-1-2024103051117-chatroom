# 六条数据流向

每条路径说明：触发动作 → 经过组件 → 读写的存储 → 失败分支。

## 路径 1：登录

- 触发：用户在登录页提交昵称。
- 流程：视图层校验长度 → `RealtimeService.claim_nickname()` 执行 `SADD chat:nicknames` 原子占位 → 成功者调用 `PersistenceService.ensure_account()` 落账号表并写登录审计 → `create_session()` 生成随机令牌写入 `chat:session:{token}`（TTL 30 分钟）→ Cookie 只存令牌（HttpOnly）→ 重定向聊天室。
- 失败分支：
  - `SADD` 返回 0：昵称已被占用，返回 409 提示，不落库。
  - MySQL 不可用：记录异常但**降级放行**，仍签发会话，聊天页展示降级横幅；账号与审计待 MySQL 恢复后由人工/脚本补齐（报告中说明）。
  - Redis 不可用：无法占位与会话，返回 503 友好页。

## 路径 2：发送消息

- 触发：聊天页发送表单（`POST /api/send`）。
- 流程：会话校验 → 长度校验（≤500）→ `check_rate_limit()` 用 `SET NX EX 120` 原子判定重复内容 → `send_message()` 通过 Lua 脚本一次性完成：昵称序号 `INCR chat:seq:{nickname}`、`RPUSH chat:hot`、`LTRIM` 保留 200 条、`LPUSH chat:archive:queue` → 立即返回成功。
- 失败分支：被限流返回 429 与剩余秒数；Redis 异常返回 503；MySQL 完全不参与本路径，因此 MySQL 停机不影响发送。

## 路径 3：读热消息

- 触发：进入聊天室或前端每 3 秒轮询 `/api/messages/recent`。
- 流程：`LRANGE chat:hot -20 -1` 取最近 20 条 → 返回 JSON 渲染。
- 失败分支：列表为空（如 Redis 刚重启）时视为未命中，回源 MySQL 取最近 200 条回填 `chat:hot`，只回填 200 条，不灌全量历史。

## 路径 4：读历史消息

- 触发：点击「加载更早消息」（`GET /api/messages/history?before_id=`）。
- 流程：首次请求以热窗口最旧一条的 MySQL 主键为锚点，避免与首屏重复 → `SELECT ... WHERE id < before_id ORDER BY id DESC LIMIT 21` → 返回 20 条与 `has_more`。
- 为什么不能走缓存：历史是冷数据、规模无上限，缓存全量会突破内存上限；热窗口只保留 200 条。
- 失败分支：MySQL 不可用返回 503 并提示历史暂不可查。

## 路径 5：在线用户与登出

- 触发：登录、轮询、心跳（前端每 60 秒）、登出。
- 流程：心跳 `SADD chat:online` + `HSET chat:activity` 写入当前时间戳，并顺带清理超过 10 分钟无活动的用户；在线列表读 `SMEMBERS`。
- 登出：删除会话令牌、`SREM chat:online`、`HDEL chat:activity`，写登出审计。
- 失败分支：在线状态属易失数据，Redis 重启后从零重建；不影响历史消息与账号。

## 路径 6：故障分支

| 故障 | 现象 | 降级与恢复 |
| --- | --- | --- |
| 停掉 MySQL | 可登录（降级）、可发消息、可看热消息；历史分页报 503；页面显示降级横幅 | 恢复 MySQL 后运行 `python -m src.archive_worker` 追平归档；`python -m src.reconcile` 校验 |
| 清空 Redis | 会话失效需重新登录；热消息为空、在线人数归零 | 运行 `python -m src.rebuild` 重建昵称集合、最近 200 条热消息与昵称序号；`python -m src.reconcile` 差异应为 0 |
| 归档 worker 停机 | 消息只进 Redis，MySQL 落后 | 重启 worker 自动消费积压；消息不会重复（幂等键唯一） |
| 发送后进程被杀 | 消息可能未进入归档队列 | 见 `docs/consistency.md` 的丢失窗口量化 |
