"""Flask 应用入口（视图层）。

视图层只做参数校验、Cookie 读写与渲染，所有存储操作都经由服务层完成。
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
        return realtime.get_session(request.cookies.get("chat_token"))

    def login_required(view):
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
        # SADD 原子占位：并发登录同一昵称只有 1 个请求能成功
        if not realtime.claim_nickname(nickname):
            return (
                render_template(
                    "login.html",
                    error="昵称已被占用，请换一个",
                    max_len=config.MAX_NICK_LEN,
                ),
                409,
            )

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
