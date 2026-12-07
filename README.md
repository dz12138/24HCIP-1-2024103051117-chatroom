# 实训项目一：Redis + MySQL 聊天室

> 技术栈：Python Flask + MySQL 8.0 + Redis 5.0+
> 架构：分层单体 + 旁路缓存（Cache-Aside）+ 热冷分层存储
> MySQL 是权威持久层，Redis 是可从 MySQL 重建的实时缓存与状态层

## 项目简介

50 人以内的内部聊天室：输入昵称即可进入，展示最近消息与在线人数；同一昵称 120 秒内不能重复发送相同内容；Redis 只保留最近 200 条热消息，更早的消息从 MySQL 翻查；服务或缓存重启后历史消息不丢。

## 架构类型

- **视图层**：Flask 路由与 Jinja2 模板，只做参数校验、Cookie 与渲染，不直接访问存储。
- **实时服务层**：Redis 负责昵称占位（SADD）、会话令牌（String+TTL）、热消息窗口（List）、刷屏限流（SET NX EX）、在线集合与活跃时间（Set/Hash）。
- **持久服务层**：MySQL 负责账号、消息归档（幂等键唯一）、审计、历史分页（主键游标）。
- **归档机制**：独立 worker 以 `BRPOPLPUSH` 可靠消费归档队列，`INSERT IGNORE` 幂等落库。

![系统架构图](docs/architecture.png)

详细说明见 `docs/architecture.md`。代码逐文件讲解与答辩常见问题见 `docs/code-guide.md`。

## 数据架构

- MySQL：`account`（昵称唯一）、`message`（幂等键唯一 + 时间索引 + 昵称序号复合索引）、`audit_log`（昵称+时间索引）。
- Redis 六类 Key：昵称集合、会话令牌、热消息窗口、在线集合、活跃时间哈希、刷屏标记，另有序号计数器与归档队列，完整登记见 `docs/storage-schema.md`。
- 六条数据流向与故障分支见 `docs/data-flow.md`，一致性与恢复策略见 `docs/consistency.md`。

## 目录结构

```
.
├── README.md
├── requirements.txt
├── .env.example
├── sql/init.sql              # 建库建表脚本
├── src/
│   ├── app.py                # Flask 视图层与 API
│   ├── config.py             # 配置与 Redis Key 常量
│   ├── archive_worker.py     # 归档 worker
│   ├── rebuild.py            # Redis 重建脚本
│   ├── reconcile.py          # 对账脚本
│   ├── services/
│   │   ├── persistence.py    # MySQL 持久服务层
│   │   └── realtime.py       # Redis 实时服务层
│   ├── templates/            # 登录、聊天、错误页
│   └── static/               # 样式与前端脚本
├── tests/
│   ├── concurrency_test.py   # 并发正确性（昵称唯一、限流准确）
│   └── bench_send.py         # 发送延迟 P50/P95 与热窗口容量
└── docs/                     # 架构、数据流、表与 Key、一致性
```

## 运行步骤

1. 启动 MySQL 8.0 与 Redis 5.0+。
2. 初始化数据库：

   ```bash
   mysql -u root -p < sql/init.sql
   ```

3. 创建虚拟环境并安装依赖：

   ```bash
   python -m venv .venv
   .venv\Scripts\activate        # Windows PowerShell
   pip install -r requirements.txt
   ```

4. 复制 `.env.example` 为 `.env` 并填写数据库口令：

   ```bash
   copy .env.example .env
   ```

5. 启动归档 worker（单独终端）：

   ```bash
   python -m src.archive_worker
   ```

6. 启动 Web 服务：

   ```bash
   python -m src.app
   ```

7. 浏览器访问 `http://127.0.0.1:5000`。

## 测试与验收命令

```bash
python -m tests.concurrency_test   # N1：10 并发昵称唯一、限流准确
python -m tests.bench_send 1000    # N2：发送 P50/P95，F7：热窗口 ≤200
python -m src.archive_worker --once  # 排空归档队列（便于对账）
python -m src.rebuild              # Redis 清空后重建
python -m src.reconcile            # 两库对账，期望差异为 0
```

## 功能验收对照表

| 编号 | 需求 | 实现位置 | 验收方法 |
| --- | --- | --- | --- |
| F1 | 昵称登录，1-32 字符，重复拒绝 | `app.py` login + `realtime.claim_nickname` | 并发 10 次登录同一昵称，仅 1 次成功，账号表 1 行 |
| F2 | 会话 30 分钟无操作过期 | `realtime.create_session/get_session` | 删除令牌后访问聊天页跳回登录页 |
| F3 | 进入聊天室显示最近 20 条 | `realtime.hot_messages` + `chat.html` | 造 30 条数据后检查首屏 |
| F4 | 单条 ≤500 字，120 秒重复内容拒绝并提示剩余秒数 | `app.py api_send` + `realtime.check_rate_limit` | 重复发送两次，第二次返回 429 与剩余秒数 |
| F5 | 在线人数与昵称列表，登出消失，10 分钟超时 | `realtime.heartbeat/online_users` | 双窗口验证进出与超时清理 |
| F6 | 历史每页 20 条，向前翻，最早页提示 | `persistence.get_history` + `chat.js` | 连续翻 3 页，不重不漏 |
| F7 | 热窗口 ≤200 条 | Lua 中 `LTRIM` | 发 300 条后窗口长度 ≤200，历史可查 |
| N1 | 并发下昵称唯一、限流准确 | SADD / SET NX EX | `python -m tests.concurrency_test` |
| N2 | 发送 P95 ≤100ms | 发送路径不落库 | `python -m tests.bench_send 1000` |
| N3 | 发送到入 MySQL ≤3 秒 | worker 批处理 | 对账脚本结合发送时间检查 |
| N4 | 清空 Redis 可重建且差异为 0 | `rebuild.py` / `reconcile.py` | 重建后对账输出差异 0 |

## Trae 使用说明

1. 在 Trae 中打开项目根目录，使用内置终端创建虚拟环境、安装依赖、启动服务与脚本。
2. 代码在 Trae 编辑器内编写，借助 AI 对话分析报错并修复，关键报错保留截图作为过程证据。
3. 版本管理使用 Trae 源代码管理面板完成暂存、提交与推送；提交信息遵循 `feat: / fix: / docs: / refactor: / test:` 前缀。
4. 推送使用 HTTPS + GitHub 个人访问令牌（PAT），令牌不写入仓库。

## 实测记录（本机）

环境：Windows + Python 3.13 + MySQL 8.0.44 + Redis 5.0.14.1

| 项 | 结果 |
| --- | --- |
| N1 昵称并发 | 10 并发抢占同一昵称，成功 1 次，账号表 1 行；10 并发发送相同内容，放行 1 次、拒绝 9 次 |
| N2 发送延迟 | 1000 条消息平均 0.40ms，P50 0.39ms，P95 0.59ms（独立 Redis 库压测） |
| F3 首屏 | 聊天页显示最近 20 条 |
| F6 历史分页 | 第 1 页 20 条（id 10-29），第 2 页 9 条（id 1-9），两页无重复 |
| F7 热窗口 | 发送 1000 条后 `chat:hot` 长度 200 |
| N3 落地时延 | 常驻 worker 下，发送到 MySQL 可查约 1.7 秒 |
| N4 可恢复性 | `rebuild` 后 `reconcile` 输出：昵称差异 0/0，热窗口缺失 0、多出 0，差异为 0 |

## 敏感信息与交付说明

- `.env` 已被 `.gitignore` 忽略，仓库只保留 `.env.example` 占位。
- 仓库结构包含 README、src、sql、docs、.gitignore 五部分。
- 提交历史不少于 6 次，均使用语义化前缀。
