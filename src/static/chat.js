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
// 整个文件包在一个"立即执行函数"（IIFE）里：
// 好处是里面的变量都变成函数私有的，不会污染全局，也不会和别的脚本互相干扰。
(function () {
  // 开启严格模式：让浏览器用更严格的规则检查代码（比如变量必须先声明再使用），能提前暴露低级错误。
  "use strict";

  // ---------- 第一步：把页面上要用到的元素都找出来，存成变量，后面反复使用 ----------

  // 消息列表区域：所有聊天气泡都放在这个 div 里
  const messagesEl = document.getElementById("messages");
  // 底部的发送表单（<form id="send-form">）
  const form = document.getElementById("send-form");
  // 输入框（textarea），用户打字的地方
  const textarea = document.getElementById("content");
  // 输入框下方的字数统计，例如 "5/500"
  const charCount = document.getElementById("char-count");
  // 轻提示气泡（toast），用来显示"发送失败""被限流"等短提示
  const toast = document.getElementById("toast");
  // "加载更早消息"按钮，点它去翻历史
  const loadOlderBtn = document.getElementById("load-older");
  // 顶部标题栏里的在线人数 <b id="online-count">
  const onlineCount = document.getElementById("online-count");
  // 右侧在线面板标题里的在线人数 <span id="online-count-side">
  const onlineCountSide = document.getElementById("online-count-side");
  // 右侧在线用户列表 <ul id="online-list">
  const onlineList = document.getElementById("online-list");

  // rendered 集合：记录"页面上已经显示过的消息 id"。
  // 轮询、翻历史、自己发消息都会往页面加消息，靠它做去重，保证同一条消息不会出现两遍。
  const rendered = new Set();
  // 记录当前页面上最早一条历史消息的数据库 id；
  // null 表示还没翻过历史。翻历史时把它当 before_id 传给服务端，表示"给我比它更早的"。
  let oldestHistoryId = null;
  // 标记历史是否已经翻到头（服务端说 has_more 为假就是 true），到头之后就不再请求
  let historyExhausted = false;
  // 保存 toast 的定时器编号，每次弹提示前先清掉它，避免上一条的计时把这一条提前关掉
  let toastTimer = null;

  // ---------- 第二步：记录首屏消息 ----------
  // 首屏消息不是 JS 请求来的，而是 Flask 用 Jinja2 在 chat.html 里直接渲染好的；
  // 这里把页面上已有的每条消息的 data-msg-id 读出来放进 rendered，
  // 这样轮询拉到的"最新消息"如果和首屏重复，就不会再插入一次。
  messagesEl.querySelectorAll(".msg[data-msg-id]").forEach(function (el) {
    rendered.add(el.dataset.msgId); // dataset.msgId 就是标签上 data-msg-id 的值
  });

  // ---------- 第三步：几个小工具函数 ----------

  // 判断用户当前是不是"贴着底部看"：
  // 列表总高度 - 已滚动距离 - 可见高度 < 80 像素，就认为在底部附近。
  // 用途：用户正在往上翻旧消息时，来了新消息不要强行把他拽回底部。
  function nearBottom() {
    return messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 80;
  }

  // 把消息列表直接滚到最底部（露出最新的一条）
  function scrollToBottom() {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  // 删掉"还没有消息，来发第一条吧"这句占位提示（一旦真的有消息了，它就没用了）
  function removeEmpty() {
    const empty = messagesEl.querySelector(".empty");
    // 只有占位提示真的存在时才删除，否则 remove() 会报错
    if (empty) empty.remove();
  }

  // 根据一条消息数据，造出一个聊天气泡的 DOM 节点。
  // message：服务端返回的消息对象（含 msg_id / nickname / send_time / content）；
  // history：true 表示这是翻历史插进来的旧消息，会多加一个 msg-history 类做样式区分。
  function createMessageEl(message, history) {
    // 外层容器，对应每条消息的 <div class="msg">
    const wrap = document.createElement("div");
    // 拼 class：普通消息是 "msg"，历史消息再加 " msg-history"
    wrap.className = "msg" + (history ? " msg-history" : "");
    // 把消息 id 写进 data-msg-id 属性，方便去重和定位
    wrap.dataset.msgId = message.msg_id;

    // 头部一行：放昵称和时间
    const meta = document.createElement("div");
    meta.className = "msg-meta";

    // 昵称 <span class="nick">
    const nick = document.createElement("span");
    nick.className = "nick";
    // 用 textContent 赋值（不是 innerHTML），用户输入什么就原样显示，不会被当成标签执行
    nick.textContent = message.nickname;

    // 时间 <span class="time">
    const time = document.createElement("span");
    time.className = "time";
    // send_time 形如 "2026-12-07 10:20:30"，slice(11, 19) 只截出 "10:20:30" 这一段；
    // 万一 send_time 是空的，就用空字符串兜底，避免报错
    time.textContent = (message.send_time || "").slice(11, 19);

    // 消息正文 <div class="msg-content">
    const content = document.createElement("div");
    content.className = "msg-content";
    // 同样用 textContent，用户打的内容原样显示，不存在 XSS 注入风险
    content.textContent = message.content;

    // 把昵称、时间塞进头部
    meta.append(nick, time);
    // 把头部和正文塞进外层气泡
    wrap.append(meta, content);
    // 返回组装好的节点，具体插到哪里由调用方决定
    return wrap;
  }

  // 把一批消息追加到列表末尾（用于轮询到的新消息，以及自己刚发出的消息）
  // messages：消息数组；history：是否按"历史消息"样式处理
  function appendMessages(messages, history) {
    // 插入之前先记一下：用户现在是不是在底部附近
    const atBottom = nearBottom();
    // 标记这一批里到底有没有真的新增消息，一条都没加就不用做滚动等动作
    let added = false;
    // 一条一条遍历
    messages.forEach(function (message) {
      // 空数据、没有 msg_id 的、或者 rendered 里已经有的（说明页面上已有），一律跳过
      if (!message || !message.msg_id || rendered.has(message.msg_id)) return;
      // 真正插入：造出节点放到消息列表的最后
      messagesEl.appendChild(createMessageEl(message, history));
      // 记进 rendered，下次再遇到同一个 id 就不会重复插入
      rendered.add(message.msg_id);
      // 标记"有新增"
      added = true;
    });
    // 确实有新增才继续往下处理
    if (added) {
      // 已经有消息了，把"还没有消息"的占位提示删掉
      removeEmpty();
      // 如果插入前用户就在底部（说明他正跟着最新消息看），就滚到底部展示新消息
      if (atBottom) scrollToBottom();
    }
  }

  // 更新"在线人数 / 在线用户列表"这两块界面
  // users：在线用户昵称数组；count：在线人数
  function updateOnline(users, count) {
    // 只有 count 真的是数字才更新人数（传 null / undefined 就跳过）
    if (typeof count === "number") {
      // 更新顶部标题栏的人数
      if (onlineCount) onlineCount.textContent = count;
      // 更新右侧面板标题的人数
      if (onlineCountSide) onlineCountSide.textContent = count;
    }
    // users 是数组、并且列表元素存在，才重建列表
    if (Array.isArray(users) && onlineList) {
      // 先清空旧列表（直接赋空字符串，比一个个删子节点简单）
      onlineList.textContent = "";
      // 一个用户造一个 <li>
      users.forEach(function (user) {
        // 创建一个列表项
        const li = document.createElement("li");
        // li 里显示昵称
        li.textContent = user;
        // 加到在线用户列表里
        onlineList.appendChild(li);
      });
    }
  }

  // 弹出小提示（toast），3 秒后自动消失
  // text：提示文字；isError：true 时加 error 类，显示成红色错误样式
  function showToast(text, isError) {
    // 页面上没有 toast 元素就直接返回，防止报错
    if (!toast) return;
    // 设置提示文字
    toast.textContent = text;
    // toggle：isError 为真时加上 error 类，为假时移除；!! 是把值强制转换成布尔值
    toast.classList.toggle("error", !!isError);
    // hidden = false 让提示显示出来
    toast.hidden = false;
    // 先清掉上一次的定时器，避免"上一条提示的 3 秒计时"把这一条提前关掉
    clearTimeout(toastTimer);
    // 重新计时：3000 毫秒（3 秒）后把提示隐藏
    toastTimer = setTimeout(function () {
      toast.hidden = true;
    }, 3000);
  }

  // 轮询：每 3 秒向服务端要一次"最近的消息"，顺便拿到最新的在线人数
  // 用 async / await 写，异步代码读起来像同步代码
  async function poll() {
    // 网络请求可能失败，用 try 包起来
    try {
      // 请求 GET /api/messages/recent，Accept 头告诉服务端"我希望返回 JSON"
      const res = await fetch("/api/messages/recent", { headers: { Accept: "application/json" } });
      // 服务端返回错误状态（比如 500）就这次先不处理，等下一次轮询
      if (!res.ok) return;
      // 把响应体解析成 JS 对象
      const data = await res.json();
      // 追加新消息：data.messages 可能不存在，用 [] 兜底；false 表示这是普通新消息
      appendMessages(data.messages || [], false);
      // 顺便用同一个响应更新在线用户列表和在线人数
      updateOnline(data.online_users, data.online_count);
    } catch (error) {
      /* 网络异常时静默重试 */
      // 上面这行的意思：轮询每 3 秒还会自动再来一次，所以这里故意什么都不做，不弹提示打扰用户
    }
  }

  // 加载更早的历史消息（分页往回翻）
  async function loadOlder() {
    // 已经翻到最早一页了就直接返回，不再发请求
    if (historyExhausted) return;
    // 请求期间先把按钮禁用，防止用户狂点造成重复请求
    loadOlderBtn.disabled = true;
    // 记下当前列表的总高度，稍后用来保证"用户眼前的画面不跳动"
    const previousHeight = messagesEl.scrollHeight;
    // 网络请求可能失败，用 try 包住
    try {
      // 拼请求地址：第一次翻历史时 oldestHistoryId 还是 null，就不带 before_id，服务端返回最近的一页；
      // 之后每次都带上"比这个 id 更早"的 before_id，一页一页往回翻。
      const url =
        oldestHistoryId === null
          ? "/api/messages/history"
          : "/api/messages/history?before_id=" + encodeURIComponent(oldestHistoryId);
      // 发请求拿历史消息
      const res = await fetch(url, { headers: { Accept: "application/json" } });
      // 把响应体解析成 JS 对象
      const data = await res.json();
      // 状态码不对：用服务端给的错误文字弹提示，没有就用默认文案，然后结束本次请求
      if (!res.ok) {
        showToast(data.error || "历史消息加载失败");
        return;
      }
      // 取出消息数组，没有就用空数组
      const rows = data.messages || [];
      // 真有数据才往页面上插
      if (rows.length) {
        // DocumentFragment 是"离线的临时小盒子"：先把多个节点放进去，最后一次性插入，
        // 这样只触发一次页面重排，性能更好，画面也不闪。
        const fragment = document.createDocumentFragment();
        // 逐条处理这一页消息
        rows.forEach(function (message) {
          // 已经在页面上显示过的（比如轮询已经拉过），跳过
          if (rendered.has(message.msg_id)) return;
          // 造节点，第二个参数 true 表示"这是历史消息"，样式上会做区分
          fragment.appendChild(createMessageEl(message, true));
          // 记进 rendered 去重
          rendered.add(message.msg_id);
        });
        // 一次性插到消息列表的最前面（旧消息在上，新消息在下）
        messagesEl.insertBefore(fragment, messagesEl.firstChild);
        // 已经有消息了，去掉"还没有消息"的占位提示
        removeEmpty();
        // rows[0] 是这一页最老的一条，记住它的数据库自增 id，下次翻页就用它当 before_id
        oldestHistoryId = rows[0].id;
        // 关键小技巧：插入旧消息后内容变高了，滚动位置要补上"变高的那部分"，
        // 这样用户正在看的那些消息不会突然往下跳。
        messagesEl.scrollTop = messagesEl.scrollHeight - previousHeight;
      }
      // 服务端说没有更多了（has_more 为假）
      if (!data.has_more) {
        // 标记已翻到头，以后不再请求
        historyExhausted = true;
        // 按钮文字改成提示语
        loadOlderBtn.textContent = "已经是最早一页";
        // 按钮变成禁用状态
        loadOlderBtn.disabled = true;
      }
    } catch (error) {
      // 网络异常时给用户一个提示
      showToast("网络异常，请稍后重试");
    } finally {
      // 不管成功还是失败都会执行这里；如果还没翻到头，就把按钮恢复可点，允许继续翻
      if (!historyExhausted) loadOlderBtn.disabled = false;
    }
  }

  // 发送消息（点"发送"按钮或按 Enter 都会走到这里）
  async function sendMessage(event) {
    // 阻止表单的默认提交行为（默认提交会让整个页面刷新），改由 fetch 异步发送
    event.preventDefault();
    // 取输入框内容，并去掉首尾的空格和换行
    const content = textarea.value.trim();
    // 内容为空就什么都不做，不发给服务端
    if (!content) return;

    // 找到表单里的提交按钮，发送期间先禁用，防止重复提交
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    // 网络请求可能失败，用 try 包住
    try {
      // POST /api/send，请求体是 JSON：{ content: "..." }
      const res = await fetch("/api/send", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ content: content }),
      });
      // 把服务端返回的 JSON 解析出来
      const data = await res.json();
      // 状态码不是 2xx，说明发送失败
      if (!res.ok) {
        // 弹提示：优先用服务端给的错误文字（比如 429 限流时提示"发送太频繁"）
        showToast(data.error || "发送失败");
        // 401 表示登录已经失效（比如 30 分钟没操作），直接跳回登录页
        if (res.status === 401) location.href = "/login";
        // 失败了就结束，finally 里会把按钮恢复
        return;
      }
      // 发送成功：清空输入框
      textarea.value = "";
      // 字数统计也跟着归零
      updateCount();
      // 不等下一次轮询，直接把自己这条消息立刻显示出来
      appendMessages([data.message], false);
      // 滚到最底部，看到自己刚发的消息
      scrollToBottom();
      // 立刻再拉一次最新数据，把别人的消息和在线人数一起刷新
      poll();
    } catch (error) {
      // 网络断了、服务挂了等异常情况
      showToast("网络异常，请稍后重试");
    } finally {
      // 不管成功失败都把按钮恢复可点，防止页面卡死
      button.disabled = false;
      // 把光标放回输入框，方便用户直接继续打字
      textarea.focus();
    }
  }

  // 更新输入框下方的字数统计，例如 "5/500"
  function updateCount() {
    // textarea.value.length 是当前已输入字数，textarea.maxLength 是 HTML 上写的上限
    if (charCount) charCount.textContent = textarea.value.length + "/" + textarea.maxLength;
  }

  // ---------- 第四步：绑定各种事件 ----------

  // 输入框内容一变（打字、删除、粘贴）就更新字数统计
  textarea.addEventListener("input", updateCount);
  // 监听键盘按键：Enter 直接发送，Shift+Enter 换行
  textarea.addEventListener("keydown", function (event) {
    // 按的是 Enter 键，并且没有同时按 Shift
    if (event.key === "Enter" && !event.shiftKey) {
      // 阻止输入框默认的"换行"行为
      event.preventDefault();
      // 触发表单提交（会调用下面的 sendMessage）
      form.requestSubmit();
    }
    // 其他情况（Shift+Enter、普通字符）不处理，交给输入框默认行为
  });
  // 点"发送"按钮或按 Enter 导致表单提交时，走 sendMessage
  form.addEventListener("submit", sendMessage);
  // 点"加载更早消息"按钮时，去翻历史
  loadOlderBtn.addEventListener("click", loadOlder);

  // ---------- 第五步：定时任务 ----------

  // 每隔 3000 毫秒（3 秒）轮询一次最新消息
  setInterval(poll, 3000);
  // 每隔 60000 毫秒（60 秒）发一次心跳，告诉服务端"我还在线"；
  // 服务端以 10 分钟为界限，太久没心跳就把这个用户判定为离线。
  setInterval(function () {
    // POST /api/heartbeat 给在线状态续期
    fetch("/api/heartbeat", { method: "POST" })
      .then(function (res) {
        // 请求成功就解析 JSON，失败就给 null，后面就不用处理
        return res.ok ? res.json() : null;
      })
      .then(function (data) {
        // 拿到了数据就用它刷新在线人数（这里不传用户列表，只更新数字）
        if (data) updateOnline(null, data.online_count);
      })
      .catch(function () {}); // 心跳失败无所谓，下一个 60 秒还会再发
  }, 60000);

  // ---------- 第六步：页面刚打开时执行一次 ----------

  // 立刻拉一次最新消息，不用干等第一个 3 秒
  poll();
  // 打开页面默认停在最底部，直接看到最新的聊天内容
  scrollToBottom();
})(); // 立即执行函数结束
