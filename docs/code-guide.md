# 代码讲解与答辩手册

本文按"请求怎么走 → 每个文件干什么 → 关键代码为什么这样写 → 答辩怎么答"的顺序整理，配合源码阅读。

## 1. 一分钟看懂整体架构

```
浏览器
  │  HTTP
  ▼
src/app.py（视图层：只管参数校验、Cookie、渲染）
  │
  ├──► src/services/realtime.py（Redis 实时层：会话、热消息、限流、在线）
  │         │
  │         ▼
  │      Redis
  │
  └──► src/services/persistence.py（MySQL 持久层：账号、历史、审计）
            │
            ▼
          MySQL

src/archive_worker.py（后台进程）
  从 Redis 归档队列取消息 ──► 批量幂等写入 MySQL
```

一句话：**MySQL 是权威数据，Redis 是可重建的加速层，worker 负责把 Redis 的新消息异步搬到 MySQL。**

## 2. 文件职责

| 文件 | 作用 | 答辩时怎么说 |
| --- | --- | --- |
| `src/app.py` | 所有路由：页面 + JSON 接口 | "视图层不碰数据库，只调服务层" |
| `src/config.py` | 读 `.env`，定义所有 Redis key 前缀和业务常量 | "配置集中管理，key 统一 `chat:` 前缀" |
| `src/services/realtime.py` | 昵称占位、会话、热消息、限流、在线、Lua 发消息 | "实时状态的读写全在这里" |
| `src/services/persistence.py` | 账号、归档、审计、历史游标分页 | "冷数据与最终落库在这里" |
| `src/archive_worker.py` | 后台消费归档队列 | "写后异步落库，可靠消费" |
| `src/rebuild.py` | Redis 清空后从 MySQL 重建 | "证明 Redis 不是唯一数据源" |
| `src/reconcile.py` | 两库对账，只报告不修复 | "差异为 0 的验收工具" |
| `src/templates/*.html` | 登录页、聊天页、错误页 | "Jinja2 模板自动转义，防 XSS" |
| `src/static/chat.js` | 轮询新消息、发送、翻历史、心跳 | "原生 JS，按 msg_id 去重" |
| `tests/concurrency_test.py` | 并发正确性测试 | "验证 N1：昵称唯一、限流准确" |
| `tests/bench_send.py` | 发送延迟测试 | "验证 N2：P95 与热窗口容量" |
| `docs/*.md` | 架构、数据流、表与 key、一致性 | 报告素材 |

## 3. 三条核心链路（必须会讲）

### 链路一：登录（`app.py` 的 `login()`）

1. 视图层校验昵称长度 1-32。
2. `realtime.claim_nickname()` 执行 **`SADD chat:nicknames 昵称`**。
   - 返回 1：抢到了，继续；
   - 返回 0：已被占用，返回 409。
   - 为什么不用"先查再写"？两条命令之间会有并发窗口，10 个人可能同时判断"没人用"。SADD 是单条原子命令。
3. 抢到后 `persistence.ensure_account()` 写 MySQL（`ON DUPLICATE KEY UPDATE`），并写登录审计。
4. `realtime.create_session()` 生成随机 token，存 `chat:session:{token}`，30 分钟过期。
5. Cookie 只放 token（HttpOnly），重定向 `/chat`。

MySQL 挂了怎么办：第 3 步捕获异常但不阻断，仍然发 token 进聊天室，页面显示降级横幅。

### 链路二：发消息 + 归档（`app.py` 的 `api_send()` + `realtime.send_message()` + worker）

1. 登录校验、内容非空、长度 ≤500。
2. **限流** `check_rate_limit()`：`SET chat:limit:{昵称}:{内容哈希} 1 NX EX 120`
   - NX 表示不存在才写入；写入成功说明是 120 秒内第一次发这条内容，放行；
   - 写入失败说明重复，`TTL` 取剩余秒数返回给前端。
3. **发消息** 执行 Lua 脚本，一次原子完成：
   - `INCR chat:seq:{昵称}` 得到序号；
   - `RPUSH chat:hot` 写入热窗口；
   - `LTRIM -200 -1` 只留最近 200 条；
   - `LPUSH chat:archive:queue` 进入归档队列。
4. 接口立即返回成功，**不等待 MySQL**。
5. 后台 worker 用 `BRPOPLPUSH(queue → processing)` 取消息，批量 `INSERT IGNORE` 写 MySQL，成功后从 processing 删除。

为什么要 Lua：如果分 4 条命令执行，进程可能在中间挂掉，出现"序号加了但消息没写"的脏状态。Lua 在 Redis 内一次执行完，要么全成功要么全不生效。

### 链路三：读消息与历史分页

- 读热消息：`LRANGE chat:hot -20 -1`，为空时回源 MySQL 最近 200 条回填（只回填 200，不灌全量）。
- 读历史：`GET /api/messages/history?before_id=id`，SQL 是
  `SELECT ... WHERE id < before_id ORDER BY id DESC LIMIT 21`。
  - 多查 1 条判断 `has_more`；
  - 结果反转成升序返回给前端；
  - 游标分页不会因为新消息插入而重复或漏数据。
- 首次翻页没有 `before_id`：取当前热窗口最旧一条的 MySQL 主键作为锚点，避免和首屏重复。

## 4. 六个关键设计（答辩高频）

| 设计 | 代码位置 | 一句话解释 |
| --- | --- | --- |
| SADD 原子占位 | `realtime.claim_nickname` | 昵称唯一，并发只有 1 人成功 |
| SET NX EX 限流 | `realtime.check_rate_limit` | 判断+写标记合成一条命令，120 秒内重复内容被拒 |
| Lua 原子写消息 | `realtime._PUSH_SCRIPT` | 序号、热窗口、裁剪、归档队列一次完成 |
| LTRIM 控容量 | Lua 脚本内 | 内存只保留最近 200 条 |
| BRPOPLPUSH + INSERT IGNORE | `archive_worker.py` | 不丢消息、不重复入库 |
| 主键游标分页 | `persistence.get_history` | 深分页不随数据量变慢，不重不漏 |

## 5. 常见答辩问题与参考回答

**Q1：为什么不能只用 Redis？**
A：三个原因。① 唯一性：Redis 的 Set 没有持久化唯一约束，重启/清空后昵称可能被抢；MySQL 唯一索引才是最终裁决。② 历史翻查：历史消息无上限，全放内存成本太高，必须 MySQL 分页查。③ 可靠性：Redis 的持久化有丢失窗口，聊天记录不能丢。

**Q2：Redis 被清空了怎么办？**
A：运行 `python -m src.rebuild`，从 MySQL 重建昵称集合、最近 200 条热消息、昵称序号；再运行 `python -m src.reconcile`，对账差异应为 0。会话、在线状态属于易失数据，重建不了，重新登录即可。

**Q3：MySQL 挂了会怎样？**
A：登录降级放行，发送照常（只写 Redis），热消息与在线正常，历史分页返回 503。页面有降级横幅。MySQL 恢复后 worker 自动消费积压，消息不会丢。

**Q4：消息会不会重复入库？**
A：不会。每条消息在 Redis 里就有唯一 `msg_id`，MySQL 有 `uk_msg_id` 唯一索引，worker 用 `INSERT IGNORE`，重复投递直接被丢弃。重试、进程重启都幂等。

**Q5：worker 进程被杀，消息会丢吗？**
A：不会。`BRPOPLPUSH` 把消息从 queue 移到 processing，处理成功才删除；worker 启动时先把 processing 里的残留退回 queue。只有 Redis 本身丢失数据且尚未归档的那部分会丢，丢失窗口在 `docs/consistency.md` 有量化说明。

**Q6：会话怎么实现的？为什么 Cookie 不存昵称？**
A：Cookie 只存随机 token，Redis 存 token→昵称，30 分钟滑动过期。改 Cookie 也伪造不出有效 token；服务端可随时让会话失效（删 key）。

**Q7：在线人数怎么算？10 分钟离线怎么实现？**
A：心跳时 `SADD chat:online` + `HSET chat:activity 昵称 时间戳`；每次心跳顺带扫描 activity，超过 600 秒的从两个结构里删掉。在线状态是易失数据，Redis 重启后归零。

**Q8：为什么用轮询不用 WebSocket？**
A：课设要求是 Flask 分层单体，轮询 3 秒实现简单、可演示；代价是实时性略差、有少量无效请求。改进方向是 WebSocket/SSE，但不改变后端存储设计。

**Q9：热消息为什么正好 200 条？为什么不是全量？**
A：200 条覆盖最近会话，绝大多数请求命中 Redis；更早的消息走 MySQL 游标分页。`LTRIM` 保证内存上限固定，发送量再大也不会无限增长（F7 验收点）。

**Q10：并发登录怎么保证只有一个成功？**
A：`SADD` 是 Redis 单条原子命令，10 个并发只有 1 个返回 1；测试脚本 `tests/concurrency_test.py` 实测成功 1 次、账号表 1 行。

**Q11：历史分页为什么不用 `LIMIT offset, size`？**
A：offset 越大扫描越多，且翻页期间有新消息插入会导致重复/遗漏。游标 `id < before_id` 永远走主键索引，稳定不重不漏。

**Q12：你们的两库怎么关联？为什么不做外键/跨库 JOIN？**
A：MySQL 内部用昵称和账号逻辑关联，消息表冗余昵称，读历史不用 JOIN；Redis 与 MySQL 用 `msg_id`、昵称对应，不建外键、不做跨库事务，靠"MySQL 权威 + Redis 可重建 + 对账脚本"保证最终一致。

## 6. 现场演示脚本（3 个功能）

1. **并发昵称唯一**
   ```powershell
   python -m tests.concurrency_test
   ```
2. **发送限流**：页面连续发两条相同内容，第二条提示"请勿重复发送相同内容，XX 秒后可再试"。
3. **可恢复性**
   ```powershell
   python -m src.rebuild
   python -m src.reconcile   # 期望"差异为 0"
   ```

## 7. 建议的读代码顺序

1. `src/config.py`：知道有哪些 key 和常量；
2. `src/services/realtime.py`：Redis 实时层（重点看 Lua 和三个原子操作）；
3. `src/services/persistence.py`：MySQL 层（重点看 INSERT IGNORE 和游标分页）；
4. `src/app.py`：路由如何把两者串起来；
5. `src/archive_worker.py`：异步落库与可靠性；
6. `sql/init.sql` + `docs/storage-schema.md`：表结构与 key 清单；
7. `src/rebuild.py`、`src/reconcile.py`：验收工具。
