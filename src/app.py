"""Flask 应用入口（视图层）。

这个文件只做三件事：
1. 接收 HTTP 请求，校验参数（昵称长度、消息长度、before_id 类型）；
2. 读写 Cookie 里的会话令牌（真正的登录态存在 Redis 中）；
3. 调用服务层并把结果渲染成 HTML 或 JSON。

视图层刻意不出现 redis / pymysql 的读写代码，这是指导书 A1 约束：
所有存储访问都必须经过 services 目录下的两个服务类，方便分层讲解与测试。

一次"发送消息"的完整调用链：
浏览器 POST /api/send
  -> app.api_send()                 本文件：校验登录、长度
  -> RealtimeService.check_rate_limit()   Redis：SET NX EX 120 原子限流
  -> RealtimeService.send_message()        Redis：Lua 脚本原子写入
  -> 返回 JSON，等待归档 worker 异步落 MySQL

启动：python -m src.app
"""

import functools  # 标准库：用 functools.wraps 保留被装饰函数的原名和文档，方便排查问题
import os  # 标准库：读取环境变量 FLASK_DEBUG，决定是否开启热重载

import pymysql  # MySQL 驱动：本文件只用它来捕获 pymysql.MySQLError，做降级处理
import redis  # Redis 驱动：本文件只用它来捕获 redis.exceptions.ConnectionError
from flask import (  # 从 Flask 导入本文件需要的各个组件，下面逐行说明用途
    Flask,  # Flask 主类，在 create_app 里用它创建应用对象
    g,  # 请求级"临时储物柜"：一次请求内共享数据，请求结束自动清空
    jsonify,  # 把 Python 字典/列表转成 JSON 格式的 HTTP 响应
    make_response,  # 把返回值包装成 Response 对象，才能去设置 Cookie
    redirect,  # 生成 302 重定向响应
    render_template,  # 渲染 templates 目录下的 Jinja2 模板
    request,  # 当前请求对象：取表单、URL 参数、Cookie、客户端 IP 都靠它
    url_for,  # 根据视图函数名反查 URL，比手写路径更不容易出错
)

from .config import Config  # 项目配置类：数据库地址、过期时间等常量都在里面
from .services.persistence import PersistenceService  # 服务层：封装所有 MySQL 读写
from .services.realtime import RealtimeService  # 服务层：封装所有 Redis 读写


def create_app(config=Config):
    """应用工厂：创建并配置 Flask 应用，注册路由、装饰器和错误处理。

    参数 config 默认是 Config 类；测试时可以传入自定义配置类，
    这样每个测试都能拿到互不干扰的应用实例。
    """
    # 创建 Flask 实例；template_folder/static_folder 指定相对 src 目录的模板与静态文件位置
    app = Flask(__name__, template_folder="templates", static_folder="static")
    # 把密钥写进 Flask 配置，Cookie / session 签名需要用到它
    app.config["SECRET_KEY"] = config.SECRET_KEY

    # 实例化持久化服务（MySQL），之后所有落库操作都走它
    persistence = PersistenceService(config)
    # 实例化实时服务（Redis）；传入 persistence 是因为消息写完 Redis 后要交给它归档
    realtime = RealtimeService(config, persistence)
    # 把两个服务登记到应用扩展里，其他代码可通过 app.extensions 拿到同一实例
    app.extensions["persistence"] = persistence
    # 同上，登记实时服务
    app.extensions["realtime"] = realtime

    def current_nickname():
        """从 Cookie 取出令牌，再到 Redis 查对应昵称。

        Redis 中的 key 是 chat:session:{token}，value 是昵称，30 分钟滑动过期。
        查不到（过期/被删）就返回 None，表示未登录。
        """
        # 先从 Cookie 读 chat_token（没有 Cookie 时 get 返回 None），
        # 再交给 Redis 反查昵称；查不到会话会返回 None
        return realtime.get_session(request.cookies.get("chat_token"))

    def login_required(view):
        """登录校验装饰器：页面接口跳转登录页，JSON 接口返回 401。

        使用 g.nickname 暂存当前用户，视图函数里直接读 g.nickname 即可，
        避免每个接口都重复解析 Cookie。
        """

        # functools.wraps 保留原函数的名字和文档字符串，报错时看到的是原函数名
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            # 每次请求都重新确认登录态（Redis 里的会话可能已被删除或已过期）
            nickname = current_nickname()
            # 拿不到昵称，说明未登录或会话过期
            if not nickname:
                # 以 /api/ 开头的是给前端 fetch 调用的接口，返回 401 JSON 更合适
                if request.path.startswith("/api/"):
                    return jsonify({"error": "未登录或会话已过期"}), 401
                # 普通页面直接跳登录页，用户感受更自然
                return redirect(url_for("login"))
            # 把昵称存进 g，视图函数里直接 g.nickname 就取得到，不必再查一次 Redis
            g.nickname = nickname
            # 登录校验通过，执行真正的视图函数并把结果返回
            return view(*args, **kwargs)

        # 返回包装后的函数，它会替换原函数被注册到路由上
        return wrapped

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------
    # 根路径 "/"：只做分流，已登录进聊天室，未登录去登录页
    @app.route("/")
    def index():
        # 三元表达式：根据登录态决定跳转目标
        return redirect(url_for("chat") if current_nickname() else url_for("login"))

    # 登录页：GET 用来展示表单，POST 用来提交昵称
    @app.route("/login", methods=["GET", "POST"])
    def login():
        # GET 请求只是打开页面看看
        if request.method == "GET":
            # 已经登录过就没必要再看登录页，直接进聊天室
            if current_nickname():
                return redirect(url_for("chat"))
            # 渲染登录模板；error=None 表示首屏不显示错误，max_len 供前端限制输入长度
            return render_template("login.html", error=None, max_len=config.MAX_NICK_LEN)

        # POST 分支：取表单里的 nickname；or "" 防止取到 None，strip 去掉首尾空格
        nickname = (request.form.get("nickname") or "").strip()
        # 校验长度：既不能为空，也不能超过配置的上限
        if not (1 <= len(nickname) <= config.MAX_NICK_LEN):
            # 长度不合法：带错误提示重新渲染登录页，并返回 400 状态码
            return (
                # render_template 会把 error 变量显示成页面上的红字提示
                render_template(
                    "login.html",
                    # 用 f-string 把配置里的上限拼进提示语，改了配置提示会自动跟着变
                    error=f"昵称长度需为 1-{config.MAX_NICK_LEN} 个字符",
                    max_len=config.MAX_NICK_LEN,
                ),
                # 400 是 HTTP "请求参数错误" 的状态码
                400,
            )
        # 关键点：用 Redis SADD 做"判断 + 写入"的原子操作。
        # SADD 返回 1 表示这个昵称刚才不存在、由当前请求抢到；
        # 返回 0 表示已被别人占用。并发 10 个请求同时登录同一昵称，
        # Redis 单线程执行命令，只会有一个请求拿到 1，其余全部失败，
        # 从根源上避免了"先查再写"的竞态条件。
        # claim_nickname 内部就是 SADD，返回 False 代表昵称被别人抢走了
        if not realtime.claim_nickname(nickname):
            # 409 是 HTTP "资源冲突" 状态码，正好对应"昵称已被占用"
            return (
                render_template(
                    "login.html",
                    error="昵称已被占用，请换一个",
                    max_len=config.MAX_NICK_LEN,
                ),
                # 返回 409 让前端（或调试工具）能区分"参数错"和"冲突"
                409,
            )

        # 昵称抢占成功后，再落 MySQL 账号表与审计表。
        # 就算 MySQL 挂了也不影响进入聊天室（降级放行），只是这几条
        # 账号/审计数据要等 MySQL 恢复后补写，页面会显示降级横幅。
        # try 包住"可能失败的 MySQL 操作"，失败也不影响后面的主流程
        try:
            # 确保账号表里有这个昵称（没有就插入一条）
            persistence.ensure_account(nickname)
            # 写一条登录审计；remote_addr 是客户端 IP，可能为空所以用 "" 兜底
            persistence.write_audit(nickname, "login", request.remote_addr or "")
        except pymysql.MySQLError:
            # MySQL 不可用时降级放行，页面会展示降级提示
            pass

        # 在 Redis 里创建会话，返回一个随机令牌，稍后浏览器会把它存进 Cookie
        token = realtime.create_session(nickname)
        # 记录一次心跳，让这个昵称立刻出现在在线列表里
        realtime.heartbeat(nickname)

        # 先构造一个"跳转到聊天室"的响应，再往这个响应上挂 Cookie
        response = make_response(redirect(url_for("chat")))
        # 设置会话 Cookie：名称 chat_token，值就是上面拿到的令牌
        response.set_cookie(
            "chat_token",
            token,
            # max_age 让浏览器端 Cookie 也按配置时长过期，和 Redis 里的会话保持一致
            max_age=config.SESSION_EXPIRE_SEC,
            # httponly=True 禁止前端 JS 读取这个 Cookie，降低 XSS 偷令牌的风险
            httponly=True,
            # samesite=Lax 缓解 CSRF：跨站请求默认不会带上这个 Cookie
            samesite="Lax",
        )
        # 把带好 Cookie 的响应返回给浏览器
        return response

    # 退出登录：只允许 POST，避免被链接预取之类的 GET 请求误触发
    @app.route("/logout", methods=["POST"])
    def logout():
        # 先从 Cookie 里取出令牌
        token = request.cookies.get("chat_token")
        # 用令牌反查昵称，后面要拿它来标记离线
        nickname = realtime.get_session(token)
        # 不管查没查到昵称，都先把 Redis 里的会话删掉
        realtime.delete_session(token)
        # 只有确实存在这个用户，才需要标记离线、写退出审计
        if nickname:
            # 从在线集合里移除该昵称
            realtime.mark_offline(nickname)
            # 写退出审计；MySQL 挂了也不能影响用户退出
            try:
                persistence.write_audit(nickname, "logout", request.remote_addr or "")
            except pymysql.MySQLError:
                # 审计失败静默跳过，保证退出流程继续
                pass
        # 构造跳回登录页的响应
        response = make_response(redirect(url_for("login")))
        # 通知浏览器删除 chat_token 这个 Cookie
        response.delete_cookie("chat_token")
        # 返回响应，完成退出
        return response

    # 聊天室主页面，必须登录才能访问
    @app.route("/chat")
    @login_required
    def chat():
        # 打开页面也算一次活跃，顺手刷新这个人的活跃时间
        realtime.heartbeat(g.nickname)
        # 渲染聊天室模板，并把首屏需要的数据一次性传进去
        return render_template(
            "chat.html",
            # 当前登录昵称，模板里显示"我是谁"要用
            nickname=g.nickname,
            # 最近 N 条热消息，直接读 Redis 列表
            messages=realtime.hot_messages(config.HOT_PAGE_SIZE),
            # 当前在线用户昵称列表
            online_users=realtime.online_users(),
            # degraded=True 时模板会显示"MySQL 不可用"的降级横幅
            degraded=not persistence.is_available(),
            # 把单条消息长度上限告诉前端，用于输入框校验
            msg_max_len=config.MSG_MAX_LEN,
        )

    # ------------------------------------------------------------------
    # API：发送、轮询、历史分页、心跳
    # ------------------------------------------------------------------
    # 发送消息接口，前端用 fetch 以 POST 方式提交 JSON
    @app.route("/api/send", methods=["POST"])
    @login_required
    def api_send():
        # silent=True：请求体不是合法 JSON 时返回 None 而不是抛异常，这里再兜底成空字典
        data = request.get_json(silent=True) or {}
        # 取出 content 字段；or "" 处理字段缺失，strip 去掉首尾空白
        content = (data.get("content") or "").strip()
        # 空内容（包括只剩空格）直接拒绝
        if not content:
            return jsonify({"error": "消息不能为空"}), 400
        # 超长消息同样拒绝，避免刷爆 Redis 和 MySQL
        if len(content) > config.MSG_MAX_LEN:
            return jsonify({"error": f"单条消息不能超过 {config.MSG_MAX_LEN} 字"}), 400

        # 限流：同一个昵称 120 秒内发送相同内容会被拒绝。
        # 内部用 SET key 1 NX EX 120，把"判断是否重复"和"写入标记"
        # 合并成一条 Redis 命令，避免并发下两个请求同时通过判断。
        # 返回 None 表示放行；返回整数表示还要等待的秒数。
        remaining = realtime.check_rate_limit(g.nickname, content)
        # 只要返回值不是 None，就说明命中了重复消息限流
        if remaining is not None:
            # 429 是 HTTP "请求过于频繁" 状态码，前端据此提示用户等待
            return (
                # 把错误文案和剩余秒数一起返回，前端可以显示倒计时
                jsonify(
                    {
                        "error": f"请勿重复发送相同内容，{remaining} 秒后可再试",
                        "remaining_sec": remaining,
                    }
                ),
                # 状态码 429 告诉调用方"是被限流了，不是代码报错"
                429,
            )

        # 发送消息只写 Redis，不直接写 MySQL：
        # Lua 脚本会一次性完成 序号+1、写热消息列表、裁剪 200 条、加入归档队列，
        # 全部成功才返回，保证 Redis 内部数据一致。MySQL 由 worker 异步落库。
        # 发消息前先刷新活跃时间，保证自己一直显示"在线"
        realtime.heartbeat(g.nickname)
        # 真正把消息写进 Redis，返回组装好的消息字典（含 msg_id 等字段）
        message = realtime.send_message(g.nickname, content)
        # 成功时返回 ok 标记和完整消息，前端拿到后立刻渲染出气泡
        return jsonify({"ok": True, "message": message})

    # 轮询接口：前端定时调用它刷新"最近消息 + 在线人数"
    @app.route("/api/messages/recent")
    @login_required
    def api_recent():
        # 读 Redis 里的热消息列表
        messages = realtime.hot_messages(config.HOT_PAGE_SIZE)
        # 读 Redis 在线集合里的昵称
        online = realtime.online_users()
        # 一次性返回消息、在线昵称和在线人数，减少前端请求次数
        return jsonify(
            {"messages": messages, "online_users": online, "online_count": len(online)}
        )

    # 历史消息分页接口：从 MySQL 按"游标"往前翻，不做页码跳转，避免新消息插入导致错位
    @app.route("/api/messages/history")
    @login_required
    def api_history():
        # before_id 是上一页最旧那条消息的 MySQL 主键；第一次翻页时为空
        before = request.args.get("before_id")
        # 先取出 Redis 热窗口里所有 msg_id，稍后用它换算出 MySQL 的查询锚点
        # 列表推导式读法：for 遍历最近 20 条热消息，if 过滤掉没有 msg_id 的脏数据
        hot_ids = [
            item.get("msg_id")
            for item in realtime.hot_messages(config.HOT_PAGE_SIZE)
            if item.get("msg_id")
        ]
        # 下面这段要处理"字符串转数字"和"查库"两类异常，所以分别用 try 包住
        try:
            # before 为 None 说明是第一次翻页
            if before is None:
                # 首次翻页：以热窗口中最旧一条的 MySQL 主键为锚点，避免与首屏重复
                anchor = persistence.oldest_id_for_msg_ids(hot_ids)
                # 热窗口里没有消息（比如刚重启）时，退化为从"最大 id + 1"往前查
                if anchor is None:
                    anchor = persistence.max_message_id() + 1
            # 不是第一次翻页：把前端传回来的字符串转成整数
            else:
                anchor = int(before)
        # int() 转换失败，通常是前端传了 "abc" 这类非数字
        except ValueError:
            return jsonify({"error": "before_id 参数不合法"}), 400
        # 查询锚点时 MySQL 出错（连接失败、SQL 异常等）
        except pymysql.MySQLError:
            return jsonify({"error": "MySQL 不可用，历史消息暂时无法查询"}), 503

        # 真正按锚点取上一页数据；has_more 表示是否还能继续往前翻
        try:
            messages, has_more = persistence.get_history(anchor, config.PAGE_SIZE)
        # 查库失败返回 503，前端可据此提示"暂时无法加载历史"
        except pymysql.MySQLError:
            return jsonify({"error": "MySQL 不可用，历史消息暂时无法查询"}), 503
        # 正常返回这一页消息，以及"是否还有更多"的标志
        return jsonify({"messages": messages, "has_more": has_more})

    # 心跳接口：前端每隔一段时间 POST 一次，告诉服务器"我还在线"
    @app.route("/api/heartbeat", methods=["POST"])
    @login_required
    def api_heartbeat():
        # 刷新 Redis 里这个人的活跃时间戳
        realtime.heartbeat(g.nickname)
        # 顺便回传最新在线人数，前端可直接更新页面上的数字
        return jsonify({"ok": True, "online_count": len(realtime.online_users())})

    # ------------------------------------------------------------------
    # 故障友好提示
    # ------------------------------------------------------------------
    # 捕获 Redis 连不上的情况：给用户一个能看懂的页面，而不是一堆报错堆栈
    @app.errorhandler(redis.exceptions.ConnectionError)
    def handle_redis_down(_error):
        # 503 表示"服务暂时不可用"，比 500 更准确地说明是依赖服务挂了
        return render_template("error.html", message="Redis 不可用，请启动 Redis 服务后重试。"), 503

    # 捕获 MySQL 相关错误（连接失败、SQL 出错等）统一提示
    @app.errorhandler(pymysql.MySQLError)
    def handle_mysql_down(_error):
        # 同样返回 503，并渲染友好的错误页面
        return render_template("error.html", message="MySQL 不可用，请启动 MySQL 服务后重试。"), 503

    # 工厂函数最后把配置好的 app 交出去
    return app


# 模块被导入时立刻创建一个应用实例，"flask run" 或 gunicorn 会直接使用这个变量
app = create_app()


# 只有直接运行 python -m src.app 才进入这里；被 import 时不会执行
if __name__ == "__main__":
    # 需要热重载时设置环境变量 FLASK_DEBUG=1
    # host=0.0.0.0 让同局域网的手机/同学也能访问；debug 由环境变量控制，默认关闭
    app.run(host="0.0.0.0", port=5000, debug=os.getenv("FLASK_DEBUG") == "1")
