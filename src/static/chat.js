/**
 * 聊天页前端逻辑（原生 JS，无框架）。
 *
 * 页面数据从哪来：
 * - 首屏 20 条由 Flask 模板 chat.html 直接渲染，JS 启动时把它们记进 rendered 集合；
 * - 之后每 3 秒请求 /api/messages/recent，只追加 rendered 里没有的新消息（按 msg_id 去重）；
 * - 点"加载更早消息"请求 /api/messages/history?before_id=xxx，把旧消息插到最前面；
 * - 每 60 秒 POST /api/heartbeat 维持在线状态（10 分钟无心跳会被判定离线）；
 * - 发送用 fetch POST /api/send，失败时用 toast 显示错误（例如 429 限流提示）。
 */
(function () {
  "use strict";

  const messagesEl = document.getElementById("messages");
  const form = document.getElementById("send-form");
  const textarea = document.getElementById("content");
  const charCount = document.getElementById("char-count");
  const toast = document.getElementById("toast");
  const loadOlderBtn = document.getElementById("load-older");
  const onlineCount = document.getElementById("online-count");
  const onlineCountSide = document.getElementById("online-count-side");
  const onlineList = document.getElementById("online-list");

  const rendered = new Set();
  let oldestHistoryId = null;
  let historyExhausted = false;
  let toastTimer = null;

  messagesEl.querySelectorAll(".msg[data-msg-id]").forEach(function (el) {
    rendered.add(el.dataset.msgId);
  });

  function nearBottom() {
    return messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 80;
  }

  function scrollToBottom() {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function removeEmpty() {
    const empty = messagesEl.querySelector(".empty");
    if (empty) empty.remove();
  }

  function createMessageEl(message, history) {
    const wrap = document.createElement("div");
    wrap.className = "msg" + (history ? " msg-history" : "");
    wrap.dataset.msgId = message.msg_id;

    const meta = document.createElement("div");
    meta.className = "msg-meta";

    const nick = document.createElement("span");
    nick.className = "nick";
    nick.textContent = message.nickname;

    const time = document.createElement("span");
    time.className = "time";
    time.textContent = (message.send_time || "").slice(11, 19);

    const content = document.createElement("div");
    content.className = "msg-content";
    content.textContent = message.content;

    meta.append(nick, time);
    wrap.append(meta, content);
    return wrap;
  }

  function appendMessages(messages, history) {
    const atBottom = nearBottom();
    let added = false;
    messages.forEach(function (message) {
      if (!message || !message.msg_id || rendered.has(message.msg_id)) return;
      messagesEl.appendChild(createMessageEl(message, history));
      rendered.add(message.msg_id);
      added = true;
    });
    if (added) {
      removeEmpty();
      if (atBottom) scrollToBottom();
    }
  }

  function updateOnline(users, count) {
    if (typeof count === "number") {
      if (onlineCount) onlineCount.textContent = count;
      if (onlineCountSide) onlineCountSide.textContent = count;
    }
    if (Array.isArray(users) && onlineList) {
      onlineList.textContent = "";
      users.forEach(function (user) {
        const li = document.createElement("li");
        li.textContent = user;
        onlineList.appendChild(li);
      });
    }
  }

  function showToast(text, isError) {
    if (!toast) return;
    toast.textContent = text;
    toast.classList.toggle("error", !!isError);
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toast.hidden = true;
    }, 3000);
  }

  async function poll() {
    try {
      const res = await fetch("/api/messages/recent", { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const data = await res.json();
      appendMessages(data.messages || [], false);
      updateOnline(data.online_users, data.online_count);
    } catch (error) {
      /* 网络异常时静默重试 */
    }
  }

  async function loadOlder() {
    if (historyExhausted) return;
    loadOlderBtn.disabled = true;
    const previousHeight = messagesEl.scrollHeight;
    try {
      const url =
        oldestHistoryId === null
          ? "/api/messages/history"
          : "/api/messages/history?before_id=" + encodeURIComponent(oldestHistoryId);
      const res = await fetch(url, { headers: { Accept: "application/json" } });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.error || "历史消息加载失败");
        return;
      }
      const rows = data.messages || [];
      if (rows.length) {
        const fragment = document.createDocumentFragment();
        rows.forEach(function (message) {
          if (rendered.has(message.msg_id)) return;
          fragment.appendChild(createMessageEl(message, true));
          rendered.add(message.msg_id);
        });
        messagesEl.insertBefore(fragment, messagesEl.firstChild);
        removeEmpty();
        oldestHistoryId = rows[0].id;
        messagesEl.scrollTop = messagesEl.scrollHeight - previousHeight;
      }
      if (!data.has_more) {
        historyExhausted = true;
        loadOlderBtn.textContent = "已经是最早一页";
        loadOlderBtn.disabled = true;
      }
    } catch (error) {
      showToast("网络异常，请稍后重试");
    } finally {
      if (!historyExhausted) loadOlderBtn.disabled = false;
    }
  }

  async function sendMessage(event) {
    event.preventDefault();
    const content = textarea.value.trim();
    if (!content) return;

    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      const res = await fetch("/api/send", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ content: content }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.error || "发送失败");
        if (res.status === 401) location.href = "/login";
        return;
      }
      textarea.value = "";
      updateCount();
      appendMessages([data.message], false);
      scrollToBottom();
      poll();
    } catch (error) {
      showToast("网络异常，请稍后重试");
    } finally {
      button.disabled = false;
      textarea.focus();
    }
  }

  function updateCount() {
    if (charCount) charCount.textContent = textarea.value.length + "/" + textarea.maxLength;
  }

  textarea.addEventListener("input", updateCount);
  textarea.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  form.addEventListener("submit", sendMessage);
  loadOlderBtn.addEventListener("click", loadOlder);

  setInterval(poll, 3000);
  setInterval(function () {
    fetch("/api/heartbeat", { method: "POST" })
      .then(function (res) {
        return res.ok ? res.json() : null;
      })
      .then(function (data) {
        if (data) updateOnline(null, data.online_count);
      })
      .catch(function () {});
  }, 60000);

  poll();
  scrollToBottom();
})();
