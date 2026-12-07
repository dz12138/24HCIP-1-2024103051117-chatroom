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

import functools
import os

import pymysql
import redis
from flask import (
    Flask,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)

from .config import Config
from .services.persistence import PersistenceService
from .services.realtime import RealtimeService


def create_app(config=Config):
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config["SECRET_KEY"] = config.SECRET_KEY

    persistence = PersistenceService(config)
    realtime = RealtimeService(config, persistence)
    app.extensions["persistence"] = persistence
    app.extensions["realtime"] = realtime

    def current_nickname():
        """从 Cookie 取出令牌，再到 Redis 查对应昵称。

        Redis 中的 key 是 chat:session:{token}，value 是昵称，30 分钟滑动过期。
        查不到（过期/被删）就返回 None，表示未登录。
        """
        return realtime.get_session(request.cookies.get("chat_token"))

    def login_required(view):
        """登录校验装饰器：页面接口跳转登录页，JSON 接口返回 401。

        使用 g.nickname 暂存当前用户，视图函数里直接读 g.nickname 即可，
        避免每个接口都重复解析 Cookie。
        """

        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            nickname = current_nickname()
            if not nickname:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "未登录或会话已过期"}), 401
                return redirect(url_for("login"))
            g.nickname = nickname
            return view(*args, **kwargs)

        return wrapped

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------
    @app.route("/")
    def index():
        return redirect(url_for("chat") if current_nickname() else url_for("login"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            if current_nickname():
                return redirect(url_for("chat"))
            return render_template("login.html", error=None, max_len=config.MAX_NICK_LEN)

        nickname = (request.form.get("nickname") or "").strip()
        if not (1 <= len(nickname) <= config.MAX_NICK_LEN):
            return (
                render_template(
                    "login.html",
                    error=f"昵称长度需为 1-{config.MAX_NICK_LEN} 个字符",
                    max_len=config.MAX_NICK_LEN,
                ),
                400,
            )
        # 关键点：用 Redis SADD 做"判断 + 写入"的原子操作。
        # SADD 返回 1 表示这个昵称刚才不存在、由当前请求抢到；
        # 返回 0 表示已被别人占用。并发 10 个请求同时登录同一昵称，
        # Redis 单线程执行命令，只会有一个请求拿到 1，其余全部失败，
        # 从根源上避免了"先查再写"的竞态条件。
        if not realtime.claim_nickname(nickname):
            return (
                render_template(
                    "login.html",
                    error="昵称已被占用，请换一个",
                    max_len=config.MAX_NICK_LEN,
                ),
                409,
            )

        # 昵称抢占成功后，再落 MySQL 账号表与审计表。
        # 就算 MySQL 挂了也不影响进入聊天室（降级放行），只是这几条
        # 账号/审计数据要等 MySQL 恢复后补写，页面会显示降级横幅。
        try:
            persistence.ensure_account(nickname)
            persistence.write_audit(nickname, "login", request.remote_addr or "")
        except pymysql.MySQLError:
            # MySQL 不可用时降级放行，页面会展示降级提示
            pass

        token = realtime.create_session(nickname)
        realtime.heartbeat(nickname)

        response = make_response(redirect(url_for("chat")))
        response.set_cookie(
            "chat_token",
            token,
            max_age=config.SESSION_EXPIRE_SEC,
            httponly=True,
            samesite="Lax",
        )
        return response

    @app.route("/logout", methods=["POST"])
    def logout():
        token = request.cookies.get("chat_token")
        nickname = realtime.get_session(token)
        realtime.delete_session(token)
        if nickname:
            realtime.mark_offline(nickname)
            try:
                persistence.write_audit(nickname, "logout", request.remote_addr or "")
            except pymysql.MySQLError:
                pass
        response = make_response(redirect(url_for("login")))
        response.delete_cookie("chat_token")
        return response

    @app.route("/chat")
    @login_required
    def chat():
        realtime.heartbeat(g.nickname)
        return render_template(
            "chat.html",
            nickname=g.nickname,
            messages=realtime.hot_messages(config.HOT_PAGE_SIZE),
            online_users=realtime.online_users(),
            degraded=not persistence.is_available(),
            msg_max_len=config.MSG_MAX_LEN,
        )

    # ------------------------------------------------------------------
    # API：发送、轮询、历史分页、心跳
    # ------------------------------------------------------------------
    @app.route("/api/send", methods=["POST"])
    @login_required
    def api_send():
        data = request.get_json(silent=True) or {}
        content = (data.get("content") or "").strip()
        if not content:
            return jsonify({"error": "消息不能为空"}), 400
        if len(content) > config.MSG_MAX_LEN:
            return jsonify({"error": f"单条消息不能超过 {config.MSG_MAX_LEN} 字"}), 400

        # 限流：同一个昵称 120 秒内发送相同内容会被拒绝。
        # 内部用 SET key 1 NX EX 120，把"判断是否重复"和"写入标记"
        # 合并成一条 Redis 命令，避免并发下两个请求同时通过判断。
        # 返回 None 表示放行；返回整数表示还要等待的秒数。
        remaining = realtime.check_rate_limit(g.nickname, content)
        if remaining is not None:
            return (
                jsonify(
                    {
                        "error": f"请勿重复发送相同内容，{remaining} 秒后可再试",
                        "remaining_sec": remaining,
                    }
                ),
                429,
            )

        # 发送消息只写 Redis，不直接写 MySQL：
        # Lua 脚本会一次性完成 序号+1、写热消息列表、裁剪 200 条、加入归档队列，
        # 全部成功才返回，保证 Redis 内部数据一致。MySQL 由 worker 异步落库。
        realtime.heartbeat(g.nickname)
        message = realtime.send_message(g.nickname, content)
        return jsonify({"ok": True, "message": message})

    @app.route("/api/messages/recent")
    @login_required
    def api_recent():
        messages = realtime.hot_messages(config.HOT_PAGE_SIZE)
        online = realtime.online_users()
        return jsonify(
            {"messages": messages, "online_users": online, "online_count": len(online)}
        )

    @app.route("/api/messages/history")
    @login_required
    def api_history():
        before = request.args.get("before_id")
        hot_ids = [
            item.get("msg_id")
            for item in realtime.hot_messages(config.HOT_PAGE_SIZE)
            if item.get("msg_id")
        ]
        try:
            if before is None:
                # 首次翻页：以热窗口中最旧一条的 MySQL 主键为锚点，避免与首屏重复
                anchor = persistence.oldest_id_for_msg_ids(hot_ids)
                if anchor is None:
                    anchor = persistence.max_message_id() + 1
            else:
                anchor = int(before)
        except ValueError:
            return jsonify({"error": "before_id 参数不合法"}), 400
        except pymysql.MySQLError:
            return jsonify({"error": "MySQL 不可用，历史消息暂时无法查询"}), 503

        try:
            messages, has_more = persistence.get_history(anchor, config.PAGE_SIZE)
        except pymysql.MySQLError:
            return jsonify({"error": "MySQL 不可用，历史消息暂时无法查询"}), 503
        return jsonify({"messages": messages, "has_more": has_more})

    @app.route("/api/heartbeat", methods=["POST"])
    @login_required
    def api_heartbeat():
        realtime.heartbeat(g.nickname)
        return jsonify({"ok": True, "online_count": len(realtime.online_users())})

    # ------------------------------------------------------------------
    # 故障友好提示
    # ------------------------------------------------------------------
    @app.errorhandler(redis.exceptions.ConnectionError)
    def handle_redis_down(_error):
        return render_template("error.html", message="Redis 不可用，请启动 Redis 服务后重试。"), 503

    @app.errorhandler(pymysql.MySQLError)
    def handle_mysql_down(_error):
        return render_template("error.html", message="MySQL 不可用，请启动 MySQL 服务后重试。"), 503

    return app


app = create_app()


if __name__ == "__main__":
    # 需要热重载时设置环境变量 FLASK_DEBUG=1
    app.run(host="0.0.0.0", port=5000, debug=os.getenv("FLASK_DEBUG") == "1")
