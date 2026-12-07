# 表与 Key 清单

## 1. MySQL 表（`sql/init.sql`）

### account 账号表

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| id | INT PK AI | 自增主键 |
| nickname | VARCHAR(32) NOT NULL | 昵称 |
| create_time | DATETIME | 注册时间 |
| last_login_time | DATETIME | 最近登录时间 |
| status | TINYINT | 1 正常，0 禁用 |

约束：`UNIQUE KEY uk_nickname (nickname)`，昵称唯一性的最终裁决。

### message 消息表

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| id | BIGINT PK AI | 自增主键，历史分页游标 |
| msg_id | CHAR(32) NOT NULL | 幂等键，与 Redis 消息体共用 |
| nickname | VARCHAR(32) NOT NULL | 昵称（冗余，读历史不关联账号表） |
| seq | BIGINT NOT NULL | 该昵称的发送序号 |
| content | VARCHAR(500) NOT NULL | 消息内容 |
| send_time | DATETIME NOT NULL | 发送时间 |

约束：
- `UNIQUE KEY uk_msg_id (msg_id)`：重复归档被丢弃；
- `KEY idx_send_time (send_time)`：时间检索；
- `KEY idx_nickname_seq (nickname, seq)`：昵称加序号复合索引。

### audit_log 审计表

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| id | BIGINT PK AI | 自增主键 |
| nickname | VARCHAR(32) | 昵称 |
| action | VARCHAR(16) | login / logout |
| ip | VARCHAR(45) | 来源 IP |
| create_time | DATETIME | 发生时间 |

约束：`KEY idx_nickname_time (nickname, create_time)`。

## 2. Redis Key 登记表（统一前缀 `chat:`）

| Key | 类型 | 用途 | 过期策略 | 能否从 MySQL 重建 |
| --- | --- | --- | --- | --- |
| `chat:nicknames` | Set | 昵称原子去重占位 | 不过期 | 能，account 全量 |
| `chat:session:{token}` | String | 会话令牌 → 昵称 | 30 分钟滑动过期 | 不能，需重新登录 |
| `chat:hot` | List | 最近热消息（≤200） | 靠 `LTRIM` 控长，不设过期 | 能，message 最近 200 条 |
| `chat:online` | Set | 在线昵称集合 | 靠定时清理 | 不能，易失状态 |
| `chat:activity` | Hash | 昵称 → 最近活跃时间戳 | 靠定时清理（>10 分钟） | 不能，易失状态 |
| `chat:limit:{nickname}:{digest}` | String | 同一昵称重复内容判定 | 120 秒 | 不需要 |
| `chat:seq:{nickname}` | String | 昵称消息序号计数器 | 不过期 | 能，message 的 MAX(seq) |
| `chat:archive:queue` | List | 待归档消息队列 | 不设过期 | 不能，是待落库数据 |
| `chat:archive:processing` | List | worker 处理中消息 | 不设过期 | 不能，重启时退回队列 |

说明：前六项为需求要求的六类 Key；`seq` 与归档队列是为实现原子序号与可靠归档补充的 Key，一并登记。

## 3. 关联方式

- 跨库逻辑关联使用昵称（账号/占位）与 `msg_id`（消息幂等），不建外键、不做跨库 JOIN。
- message 表冗余 nickname，读历史不需要关联 account。
- 热消息与 MySQL 消息通过 `msg_id` 一一对应，用于重建与对账。
