"""MySQL 持久服务层。

职责：账号落库、消息归档（幂等）、登录审计、历史消息游标分页。
约束：本层不参与毫秒级限流判定，视图层不直接调用本层。

一句话理解这一层：Redis 里放的是"快但可能丢"的数据，
MySQL 里放的是"慢但不会丢"的最终数据；两边通过 worker 归档流程衔接。

对应三张表（建表语句见 sql/init.sql）：
- account    账号表，nickname 唯一索引是昵称唯一性的"最终裁决"；
- message    消息表，msg_id 唯一索引保证重复归档被丢弃；
             id 自增主键用于历史分页游标；idx_nickname_seq 是复合索引；
- audit_log  审计表，记录登录/登出、来源 IP、时间。

为什么历史分页用"主键游标"而不是 LIMIT offset？
offset 越大越慢（要扫描并丢弃前面所有行）且并发插入会导致"重复/遗漏"。
游标分页每次查询 WHERE id < 上一页最小 id，永远走主键索引，速度快且稳定。
"""

# 导入 time：用 time.monotonic() 计算"距离上次探测过了几秒"
import time
# 导入 contextmanager：把"建连接/提交/回滚/关连接"这套模板封装成 with 语句
from contextlib import contextmanager

# 导入 pymysql：MySQL 驱动，负责真正和数据库通信
import pymysql
# 导入 DictCursor：让查询结果变成字典（能用 row["nickname"] 取值），比元组下标更好读
from pymysql.cursors import DictCursor


class PersistenceService:
    def __init__(self, config):
        # 保存配置对象，后面通过 self._cfg.XXX 读取数据库地址、账号密码等
        self._cfg = config
        # 可用性缓存：None 表示"还没探测过"，True/False 表示上次探测结果
        self._available = None
        # 上次探测的时间点（time.monotonic() 的秒数），用于判断缓存是否过期
        self._checked_at = 0.0

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------
    def _connect(self):
        # 每次调用都新建一个数据库连接，返回给调用方使用
        return pymysql.connect(
            # MySQL 主机地址
            host=self._cfg.MYSQL_HOST,
            # MySQL 端口，默认 3306
            port=self._cfg.MYSQL_PORT,
            # 登录用户名
            user=self._cfg.MYSQL_USER,
            # 登录密码（不要写死在代码里，统一从配置读）
            password=self._cfg.MYSQL_PASS,
            # 要使用的数据库名
            database=self._cfg.MYSQL_DB,
            # 字符集用 utf8mb4：能存中文和 emoji，utf8 会存不下 emoji
            charset="utf8mb4",
            # 游标返回字典形式的结果行
            cursorclass=DictCursor,
            # 关闭自动提交：由下面的 _cursor() 统一决定什么时候 commit/rollback
            autocommit=False,
            # 连接超时 3 秒，数据库不可用时快速失败，不拖垮 Web 请求
            connect_timeout=3,
            # 读取超时 10 秒，避免慢查询一直挂着
            read_timeout=10,
        )

    @contextmanager
    def _cursor(self):
        """连接与事务的上下文管理器：正常结束提交，出异常回滚，最后关闭连接。

        每次操作新建连接、用完关闭，写法简单，适合课设/小规模项目。
        生产环境通常换成连接池。
        """
        # 先建立连接，后面的操作都基于它
        conn = self._connect()
        # try/finally 保证无论成功失败，连接最终都会被关闭
        try:
            # with 语句负责自动关闭游标；yield 把游标交给调用方使用
            with conn.cursor() as cur:
                yield cur
            # 能走到这一行说明 with 块里的 SQL 全部执行成功，提交事务
            conn.commit()
        # 只要 with 块里抛了异常，就进入这里
        except Exception:
            # 回滚未提交的修改，避免留下"改了一半"的脏数据
            conn.rollback()
            # 重新抛出异常，让上层知道这次操作失败了（不要吞掉错误）
            raise
        # 无论成功还是异常，最后都会执行
        finally:
            # 关闭连接，释放数据库资源
            conn.close()

    def is_available(self, cache_sec=5):
        """探测 MySQL 是否可用，结果缓存若干秒，避免每个请求都建连接。"""
        # 取单调递增时钟（不受系统改时间影响），用来算缓存是否还有效
        now = time.monotonic()
        # 如果之前探测过，且距离上次探测还没超过 cache_sec 秒，就直接用缓存结果
        if self._available is not None and now - self._checked_at < cache_sec:
            return self._available
        # 缓存过期（或第一次调用），真正去探一次
        try:
            # 建一条连接，能建成功基本说明数据库可用
            conn = self._connect()
            # ping 一下；reconnect=False 表示不要偷偷重连，探测就是要真实结果
            conn.ping(reconnect=False)
            # 探测完立刻关掉，不要占着连接
            conn.close()
            # 记录"可用"
            self._available = True
        # 建连接或 ping 时抛 MySQL 异常，说明不可用
        except pymysql.MySQLError:
            # 记录"不可用"，上层可以据此走降级逻辑
            self._available = False
        # 记下本次探测时间，供下次判断缓存是否过期
        self._checked_at = now
        # 返回可用性结果
        return self._available

    # ------------------------------------------------------------------
    # 账号与审计
    # ------------------------------------------------------------------
    def ensure_account(self, nickname):
        """昵称已存在时只更新登录时间；昵称唯一约束由 MySQL 最终裁决。"""
        # 借用上下文管理器：自动建连接、自动提交、自动关闭
        with self._cursor() as cur:
            # 执行"存在就更新、不存在就插入"的 SQL（UPSERT）
            cur.execute(
                # ON DUPLICATE KEY UPDATE：撞上 nickname 唯一索引时不报错，改为更新登录时间和状态
                # 这样无论第一次登录还是第 N 次登录，都用同一句 SQL 搞定
                "INSERT INTO account (nickname, last_login_time, status) "
                "VALUES (%s, NOW(), 1) "
                "ON DUPLICATE KEY UPDATE last_login_time = NOW(), status = 1",
                # 参数化传参：%s 由驱动安全转义，能防止 SQL 注入
                (nickname,),
            )

    def write_audit(self, nickname, action, ip):
        # 打开连接/游标，SQL 成功后会由 _cursor() 自动提交
        with self._cursor() as cur:
            # 往审计表插一条记录：谁、做了什么动作、从哪个 IP
            cur.execute(
                "INSERT INTO audit_log (nickname, action, ip) VALUES (%s, %s, %s)",
                # ip 可能为 None，这里用 "ip or ''" 兜底成空字符串，避免插入失败
                (nickname, action, ip or ""),
            )

    # ------------------------------------------------------------------
    # 消息归档
    # ------------------------------------------------------------------
    def archive_messages(self, messages):
        """批量幂等归档，返回实际新插入条数（重复 msg_id 被唯一索引丢弃）。

        INSERT IGNORE 的含义：撞上 uk_msg_id 唯一索引时不报错、直接跳过。
        这样 worker 重试、进程重启后重复消费同一批消息，结果都不会变。
        """
        # 空列表直接返回 0，省去一次无意义的数据库连接
        if not messages:
            return 0
        # 把"消息字典列表"转换成"按 SQL 列顺序排列的元组列表"
        rows = [
            (
                # 第 1 列：消息唯一 id（唯一索引会用它去重）
                m["msg_id"],
                # 第 2 列：发送者昵称
                m["nickname"],
                # 第 3 列：该昵称内的消息序号，Redis 里 INCR 出来的，转成 int
                int(m["seq"]),
                # 第 4 列：消息正文
                m["content"],
                # 第 5 列：发送时间字符串
                m["send_time"],
            )
            # 逐条遍历 worker 送过来的消息
            for m in messages
        ]
        # 打开连接/游标， executemany 结束后统一提交
        with self._cursor() as cur:
            # executemany：一条 SQL 模板批量插入多行，比循环单条插入快很多
            cur.executemany(
                # INSERT IGNORE：重复 msg_id 不报错、直接跳过，实现"幂等归档"
                "INSERT IGNORE INTO message "
                "(msg_id, nickname, seq, content, send_time) "
                "VALUES (%s, %s, %s, %s, %s)",
                # 上面准备好的多行数据
                rows,
            )
            # rowcount 是实际影响的行数；被 IGNORE 跳过的行不算在内，正好等于"新插入条数"
            return cur.rowcount

    # ------------------------------------------------------------------
    # 历史查询（按主键游标分页）
    # ------------------------------------------------------------------
    _MSG_FIELDS = (
        # 公共的 SELECT 片段，后面拼 ORDER BY / WHERE 复用，避免每处都重复写列名
        "SELECT id, msg_id, nickname, seq, content, "
        # send_time 用 DATE_FORMAT 转成字符串；SQL 里写 %% 是因为 pymysql 的参数占位也用 %，
        # 这里要输出真正的 % 就必须写成 %%
        "DATE_FORMAT(send_time, '%%Y-%%m-%%d %%H:%%i:%%s') AS send_time "
        # 从 message 表查
        "FROM message "
    )

    def recent_messages(self, limit):
        """读取最近 limit 条消息，按时间升序返回（用于 Redis 热窗口回填）。"""
        # 打开连接/游标，查询完自动关闭
        with self._cursor() as cur:
            # 用 id 倒序取最近 limit 条：id 越大越新，倒序取完再翻转更高效
            cur.execute(
                # 注意 SQL 末尾的空格，保证拼上 ORDER BY 后不会粘在一起
                self._MSG_FIELDS + "ORDER BY id DESC LIMIT %s",
                # limit 用参数传入，避免拼接字符串
                (limit,),
            )
            # fetchall 取出全部结果；list() 包一层，确保关闭游标后数据还在
            rows = list(cur.fetchall())
        # 上面是"新->旧"，翻过来变成"旧->新"，更符合聊天记录的展示顺序
        rows.reverse()
        # 返回升序结果
        return rows

    def get_history(self, before_id, limit):
        """游标分页：查询 id < before_id 的最近 limit 条，升序返回。

        多查 1 条（limit+1）用来判断后面还有没有更早的数据，
        返回 has_more，前端据此决定按钮是否还能点。
        """
        # 打开连接/游标
        with self._cursor() as cur:
            # 关键：WHERE id < before_id 只往回找更早的消息，永远不会因为新消息插入而错位
            # 这就是"主键游标分页"比 LIMIT offset 稳的地方
            cur.execute(
                self._MSG_FIELDS + "WHERE id < %s ORDER BY id DESC LIMIT %s",
                # 故意多查 1 条（limit + 1），多出来的那条就是"还有更早数据"的证据
                (before_id, limit + 1),
            )
            # 取出结果
            rows = list(cur.fetchall())
        # 查到的条数超过 limit，说明后面还有更早的消息
        has_more = len(rows) > limit
        # 把多查的那条切掉，只返回真正要展示的 limit 条
        rows = rows[:limit]
        # 从"新->旧"翻转成"旧->新"
        rows.reverse()
        # 返回本页数据 + 是否还有更早数据
        return rows, has_more

    def oldest_id_for_msg_ids(self, msg_ids):
        """在给定 msg_id 集合中找出最小的 MySQL 主键，用作历史分页锚点。"""
        # 集合为空就没必要查库，直接返回 None
        if not msg_ids:
            return None
        # IN 查询需要按个数生成占位符，例如 3 个 id -> "%s,%s,%s"
        placeholders = ",".join(["%s"] * len(msg_ids))
        # 打开连接/游标
        with self._cursor() as cur:
            # 查这批 msg_id 里最小的 id：比它还小的就是更早的历史，可作为游标
            # 注意这里是 f-string 拼的只有占位符部分，真正的值仍通过参数传入，不会 SQL 注入
            cur.execute(
                f"SELECT MIN(id) AS min_id FROM message WHERE msg_id IN ({placeholders})",
                # 把 msg_id 集合转成元组，对应上面的占位符
                tuple(msg_ids),
            )
            # 查询结果是单行（聚合函数），用 fetchone 取
            row = cur.fetchone()
        # 有结果就返回 min_id；没有结果或 min_id 为 NULL 时返回 None
        return row["min_id"] if row and row["min_id"] is not None else None

    def max_message_id(self):
        # 打开连接/游标
        with self._cursor() as cur:
            # 取当前最大主键；表为空时 MAX 返回 NULL，用 COALESCE 兜底成 0
            cur.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM message")
            # 取出单行结果，转成 int 返回（前端用它当"最新消息"锚点）
            return int(cur.fetchone()["max_id"])

    # ------------------------------------------------------------------
    # 重建 / 对账辅助
    # ------------------------------------------------------------------
    def all_nicknames(self):
        # 打开连接/游标
        with self._cursor() as cur:
            # 按注册先后顺序取出所有账号昵称
            cur.execute("SELECT nickname FROM account ORDER BY id")
            # 从每行字典里只取 nickname，组成列表返回（用于重建 Redis 昵称集合）
            return [r["nickname"] for r in cur.fetchall()]

    def max_seq_by_nickname(self):
        # 打开连接/游标
        with self._cursor() as cur:
            # 按昵称分组求最大 seq，得到"每个昵称已经发到第几条"
            cur.execute(
                "SELECT nickname, MAX(seq) AS max_seq FROM message GROUP BY nickname"
            )
            # 转成 昵称->最大序号 的字典；转 int 是防止驱动返回 Decimal 之类类型
            return {r["nickname"]: int(r["max_seq"]) for r in cur.fetchall()}

    def max_archived_msg_ids(self, limit=200):
        # 打开连接/游标
        with self._cursor() as cur:
            # 取最近归档的 limit 条消息的 msg_id（id 倒序就是按归档时间倒序）
            cur.execute(
                "SELECT msg_id FROM message ORDER BY id DESC LIMIT %s",
                # limit 作为参数传入
                (limit,),
            )
            # 只把 msg_id 抽出来组成列表返回（用于和 Redis 队列做对账）
            return [r["msg_id"] for r in cur.fetchall()]

    def message_count(self):
        # 打开连接/游标
        with self._cursor() as cur:
            # COUNT(*) 统计消息总条数
            cur.execute("SELECT COUNT(*) AS c FROM message")
            # 取出单行结果，转成 int 返回（健康检查/监控用）
            return int(cur.fetchone()["c"])
