/* 小红书原图下载器 — 前端逻辑（原生 JS，无依赖）
 *
 * Python 侧通过 window.__xhs.* 回调本文件：
 *   setThumb(index, dataUri)        单张缩略图就绪
 *   thumbnailsDone()                全部缩略图处理完毕
 *   downloadStarted(total)          开始下载
 *   updateBytes(received, expected, name)  单张按字节的进度（多张时累加成总量）
 *   updateProgress(done, total, name)      某一张下载完成
 *   downloadFinished(success, failed, failures)
 *   appendLog(text)                 单张失败追加日志
 *   loginWindowClosed()             登录窗口已关闭
 */
(function () {
  "use strict";

  var state = {
    images: [],
    selected: new Set(),
    parsing: false,
    downloading: false,
    bridgeReady: false,
    logLines: [],
    // 下载过程中的细粒度状态（单张、多张都按已接收字节统计）
    dl: newDl(0)
  };

  var dom = {};

  function $(id) {
    return document.getElementById(id);
  }

  function bridge() {
    if (window.pywebview && window.pywebview.api) {
      return window.pywebview.api;
    }
    return null;
  }

  function cacheDom() {
    dom.input = $("urlInput");
    dom.parseBtn = $("parseBtn");
    dom.loginBtn = $("loginBtn");
    dom.status = $("status");
    dom.grid = $("grid");
    dom.empty = $("empty");
    dom.selectAllBtn = $("selectAllBtn");
    dom.selectNoneBtn = $("selectNoneBtn");
    dom.counter = $("counter");
    dom.downloadBtn = $("downloadBtn");
    dom.progressBar = $("progressBar");
    dom.progressText = $("progressText");
    dom.toast = $("toast");
    dom.modalMask = $("modalMask");
    dom.modalTitle = $("modalTitle");
    dom.modalBody = $("modalBody");
    dom.modalList = $("modalList");
    dom.modalOk = $("modalOk");
  }

  /* ------------------------------------------------------------------ */
  /* 通用 UI                                                             */
  /* ------------------------------------------------------------------ */

  function setStatus(text, kind) {
    if (!dom.status) {
      return;
    }
    dom.status.textContent = text || "";
    dom.status.className = "status" + (kind ? " status-" + kind : "");
  }

  var toastTimer = null;

  function showToast(message, kind) {
    if (!dom.toast) {
      return;
    }
    dom.toast.textContent = message;
    dom.toast.className = "toast show" + (kind ? " toast-" + kind : "");
    if (toastTimer) {
      window.clearTimeout(toastTimer);
    }
    toastTimer = window.setTimeout(function () {
      dom.toast.className = "toast";
    }, 3600);
  }

  function updateButtons() {
    var hasImages = state.images.length > 0;
    if (dom.parseBtn) {
      dom.parseBtn.disabled = state.parsing || state.downloading;
    }
    if (dom.loginBtn) {
      dom.loginBtn.disabled = state.parsing;
    }
    if (dom.selectAllBtn) {
      dom.selectAllBtn.disabled = !hasImages || state.downloading;
    }
    if (dom.selectNoneBtn) {
      dom.selectNoneBtn.disabled = !hasImages || state.downloading;
    }
    if (dom.downloadBtn) {
      dom.downloadBtn.disabled =
        !hasImages || state.downloading || state.selected.size === 0;
    }
    if (dom.input) {
      dom.input.disabled = state.parsing || state.downloading;
    }
  }

  function updateCounter() {
    if (!dom.counter) {
      return;
    }
    dom.counter.textContent =
      "已选 " + state.selected.size + " / " + state.images.length;
    updateButtons();
  }

  function fmtBytes(n) {
    var value = Number(n) || 0;
    if (value <= 0) {
      return "0 B";
    }
    if (value < 1024) {
      return value + " B";
    }
    if (value < 1024 * 1024) {
      return (value / 1024).toFixed(0) + " KB";
    }
    if (value < 1024 * 1024 * 1024) {
      return (value / 1024 / 1024).toFixed(2) + " MB";
    }
    return (value / 1024 / 1024 / 1024).toFixed(2) + " GB";
  }

  // 速度文案：字节/秒 → "2.63 MB/s"
  function fmtSpeed(bytesPerSecond) {
    var value = Number(bytesPerSecond) || 0;
    if (value < 1) {
      return "";
    }
    if (value < 1024) {
      return Math.round(value) + " B/s";
    }
    if (value < 1024 * 1024) {
      return (value / 1024).toFixed(0) + " KB/s";
    }
    return (value / 1024 / 1024).toFixed(2) + " MB/s";
  }

  // mode: determinate | indeterminate | done
  function setBar(mode, percent) {
    if (!dom.progressBar) {
      return;
    }
    var bar = dom.progressBar;
    bar.className = "progress-bar";
    if (mode === "indeterminate") {
      bar.classList.add("indeterminate");
      bar.style.width = "100%";
      return;
    }
    if (mode === "done") {
      bar.classList.add("done");
    }
    var value = Number(percent) || 0;
    bar.style.width = Math.max(0, Math.min(100, value)) + "%";
  }

  /* ---- 下载进度：单张 / 多张统一按「已接收字节」计算 ---- */

  function newDl(total) {
    return {
      total: Number(total) || 0,
      done: 0,
      files: {},      // 文件名 → {bytes, expected, finished}
      percent: 0,     // 单调递增，避免总量估计变化让进度条回退
      speed: 0,
      tick: null,     // {t, b} 上次采样点
      filename: "",
      startedAt: Date.now()
    };
  }

  function resetProgress(total) {
    if (!dom.progressBar || !dom.progressText) {
      return;
    }
    setBar("determinate", 0);
    dom.progressText.textContent = total > 0 ? "0 / " + total + " 张" : "—";
  }

  // 汇总「已接收字节」与「预估总量」
  // 尚未开始的图拿不到 Content-Length，用已知道单张的平均大小外推，
  // 否则第 4 张刚开始时进度会从 75% 忽然掉回很低
  function aggregate() {
    var dl = state.dl;
    var bytes = 0;
    var known = 0;
    var knownCount = 0;
    Object.keys(dl.files).forEach(function (key) {
      var file = dl.files[key];
      bytes += file.bytes || 0;
      if (file.expected > 0) {
        known += file.expected;
        knownCount += 1;
      }
    });
    var expected = known;
    var remain = dl.total - knownCount;
    if (remain > 0 && knownCount > 0) {
      expected += remain * (known / knownCount);
    }
    return { bytes: bytes, expected: expected };
  }

  function tickSpeed(totalBytes) {
    var dl = state.dl;
    var now = Date.now();
    if (!dl.tick) {
      dl.tick = { t: now, b: totalBytes };
      return;
    }
    var dt = (now - dl.tick.t) / 1000;
    if (dt < 0.15) {
      return;
    }
    var instant = (totalBytes - dl.tick.b) / dt;
    if (instant < 0) {
      instant = 0;
    }
    // 指数平滑，数字不至于乱跳
    dl.speed = dl.speed > 0 ? dl.speed * 0.6 + instant * 0.4 : instant;
    dl.tick = { t: now, b: totalBytes };
  }

  function renderDownloadBusy() {
    var dl = state.dl;
    if (!dom.progressText) {
      return;
    }
    var agg = aggregate();
    tickSpeed(agg.bytes);

    var parts = [dl.done + " / " + dl.total + " 张"];
    if (agg.expected > 0) {
      var percent = Math.min(100, (agg.bytes / agg.expected) * 100);
      if (percent > dl.percent) {
        dl.percent = percent;
      }
      setBar("determinate", dl.percent);
      parts.unshift(
        fmtBytes(agg.bytes) + " / " + fmtBytes(agg.expected) +
          "（" + Math.floor(dl.percent) + "%）"
      );
    } else if (agg.bytes > 0) {
      setBar("indeterminate", 0);
      parts.unshift("已接收 " + fmtBytes(agg.bytes));
    } else {
      setBar("indeterminate", 0);
      parts.unshift("连接中…");
    }

    var speed = fmtSpeed(dl.speed);
    if (speed) {
      parts.splice(1, 0, speed);
    }
    dom.progressText.textContent = parts.join(" · ");

    // 并发下载时"第几张"会误导（3 张同时在跑），这里说清已完成张数
    var head = dl.total > 1
      ? "正在下载 " + dl.total + " 张原图，已完成 " + dl.done + " 张"
      : "正在下载这 1 张原图";
    setStatus(
      head + (speed ? "，" + speed : "") + (dl.filename ? "：" + dl.filename : "") + "…",
      "busy"
    );
  }

  function showModal(title, body, items) {
    if (!dom.modalMask) {
      return;
    }
    dom.modalTitle.textContent = title;
    dom.modalBody.textContent = body;
    dom.modalList.innerHTML = "";
    (items || []).forEach(function (item) {
      var li = document.createElement("li");
      li.textContent = item;
      dom.modalList.appendChild(li);
    });
    dom.modalMask.classList.remove("hidden");
  }

  function hideModal() {
    if (dom.modalMask) {
      dom.modalMask.classList.add("hidden");
    }
  }

  /* ------------------------------------------------------------------ */
  /* 网格渲染                                                            */
  /* ------------------------------------------------------------------ */

  function clearGrid() {
    if (!dom.grid) {
      return;
    }
    Array.prototype.slice.call(dom.grid.children).forEach(function (child) {
      if (child !== dom.empty) {
        dom.grid.removeChild(child);
      }
    });
    if (dom.empty) {
      dom.empty.style.display = "none";
    }
  }

  function showEmpty(title, sub) {
    if (!dom.grid) {
      return;
    }
    if (!dom.empty) {
      return;
    }
    dom.empty.querySelector(".empty-title").textContent = title;
    dom.empty.querySelector(".empty-sub").textContent = sub;
    dom.empty.style.display = "";
    dom.grid.appendChild(dom.empty);
  }

  function createCard(image, position) {
    var card = document.createElement("div");
    card.className = "card";
    card.setAttribute("data-index", String(image.index));
    card.title = "第 " + (position + 1) + " 张 · 点击切换选中";

    var thumb = document.createElement("div");
    thumb.className = "thumb";

    var skeleton = document.createElement("div");
    skeleton.className = "skeleton";
    skeleton.textContent = "加载中";
    thumb.appendChild(skeleton);

    var img = document.createElement("img");
    img.alt = "";
    img.addEventListener("load", function () {
      img.style.display = "block";
      skeleton.style.display = "none";
    });
    img.addEventListener("error", function () {
      img.style.display = "none";
      skeleton.style.display = "";
      skeleton.textContent = "无预览";
      skeleton.style.animation = "none";
      skeleton.style.background = "#f0f1f5";
    });
    thumb.appendChild(img);

    var check = document.createElement("div");
    check.className = "check";
    check.textContent = "\u2713";
    thumb.appendChild(check);

    var foot = document.createElement("div");
    foot.className = "card-foot";
    var indexLabel = document.createElement("span");
    indexLabel.className = "card-index";
    indexLabel.textContent = String(position + 1);
    foot.appendChild(indexLabel);

    card.appendChild(thumb);
    card.appendChild(foot);

    card.addEventListener("click", function () {
      toggleCard(image.index);
    });

    return card;
  }

  function renderImages(payload) {
    clearGrid();
    state.images = payload.images || [];
    state.selected = new Set();
    state.logLines = [];

    if (!state.images.length) {
      showEmpty("没有图片", "这篇笔记里没有找到可下载的图片");
      updateCounter();
      return;
    }

    // 默认不选中：让用户自己挑，避免误下整篇笔记
    var fragment = document.createDocumentFragment();
    state.images.forEach(function (image, position) {
      fragment.appendChild(createCard(image, position));
    });
    if (dom.grid) {
      dom.grid.appendChild(fragment);
    }

    syncCards();
    updateCounter();
    resetProgress(0);
  }

  function syncCards() {
    if (!dom.grid) {
      return;
    }
    var cards = dom.grid.querySelectorAll(".card");
    Array.prototype.forEach.call(cards, function (card) {
      var index = parseInt(card.getAttribute("data-index"), 10);
      if (state.selected.has(index)) {
        card.classList.add("selected");
      } else {
        card.classList.remove("selected");
      }
    });
  }

  function toggleCard(index) {
    if (state.downloading) {
      return;
    }
    if (state.selected.has(index)) {
      state.selected.delete(index);
    } else {
      state.selected.add(index);
    }
    syncCards();
    updateCounter();
  }

  function selectAll(selected) {
    if (state.downloading) {
      return;
    }
    state.selected = new Set();
    if (selected) {
      state.images.forEach(function (image) {
        state.selected.add(image.index);
      });
    }
    syncCards();
    updateCounter();
  }

  /* ------------------------------------------------------------------ */
  /* 解析                                                                */
  /* ------------------------------------------------------------------ */

  async function doParse() {
    var api = bridge();
    if (!api) {
      showToast("界面还在初始化，请稍候再试", "warn");
      return;
    }
    if (state.parsing) {
      return;
    }

    var raw = dom.input ? dom.input.value.trim() : "";
    if (!raw) {
      showToast("请先粘贴小红书笔记链接", "warn");
      if (dom.input) {
        dom.input.focus();
      }
      return;
    }

    state.parsing = true;
    updateButtons();
    clearGrid();
    state.images = [];
    state.selected = new Set();
    updateCounter();
    showEmpty("正在解析…", "已打开采集窗口，笔记加载完成后会自动关闭");
    setStatus("解析中…若弹出窗口提示登录，请先扫码登录", "busy");
    resetProgress(0);

    try {
      var result = await api.parse(raw);
      if (!result || !result.ok) {
        var message = (result && result.error) || "解析失败，请重试";
        setStatus(message, "error");
        showToast(message, "error");
        showEmpty("解析失败", message);
        return;
      }

      renderImages(result);
      var summary = "共 " + result.count + " 张图片，点击图片勾选要下载的";
      if (result.notice) {
        summary += "（" + result.notice + "）";
        showToast(result.notice, "warn");
      }
      if (result.skipped) {
        summary += "，另有 " + result.skipped + " 张解析不到已跳过";
      }
      setStatus(summary, "ok");
      if (dom.grid) {
        dom.grid.scrollTop = 0;
      }
    } catch (err) {
      var text = "解析失败：" + (err && err.message ? err.message : err);
      setStatus(text, "error");
      showToast(text, "error");
      showEmpty("解析失败", text);
    } finally {
      state.parsing = false;
      updateButtons();
    }
  }

  /* ------------------------------------------------------------------ */
  /* 下载                                                                */
  /* ------------------------------------------------------------------ */

  async function doDownload() {
    var api = bridge();
    if (!api) {
      return;
    }
    if (state.downloading) {
      return;
    }
    if (!state.selected.size) {
      showToast("请先选择要下载的图片", "warn");
      return;
    }

    var indices = Array.from(state.selected).sort(function (a, b) {
      return a - b;
    });

    state.downloading = true;
    state.dl = newDl(indices.length);
    updateButtons();
    resetProgress(indices.length);
    setStatus("正在准备下载…", "busy");

    try {
      var result = await api.download(indices);
      if (!result || !result.ok) {
        state.downloading = false;
        updateButtons();
        if (result && result.cancelled) {
          setStatus("已取消下载（未选择文件夹）");
          resetProgress(0);
          return;
        }
        var message = (result && result.error) || "下载失败";
        setStatus(message, "error");
        showToast(message, "error");
        return;
      }
      setStatus("正在下载到 " + result.folder, "busy");
    } catch (err) {
      state.downloading = false;
      updateButtons();
      var text = "下载失败：" + (err && err.message ? err.message : err);
      setStatus(text, "error");
      showToast(text, "error");
    }
  }

  /* ------------------------------------------------------------------ */
  /* 登录                                                                */
  /* ------------------------------------------------------------------ */

  async function doLogin() {
    var api = bridge();
    if (!api || !api.login) {
      showToast("界面还在初始化，请稍候再试", "warn");
      return;
    }
    try {
      var result = await api.login();
      if (!result || !result.ok) {
        var message = (result && result.error) || "无法打开登录窗口";
        showToast(message, "error");
        setStatus(message, "error");
        return;
      }
      setStatus("已打开登录窗口：扫码或账号登录完成后，关闭窗口即可（登录态会保存）", "busy");
    } catch (err) {
      showToast("打开登录窗口失败：" + err, "error");
    }
  }

  /* ------------------------------------------------------------------ */
  /* Python 回调（挂在 window.__xhs 上）                                  */
  /* ------------------------------------------------------------------ */

  function setThumb(index, dataUri) {
    if (!dom.grid || !dataUri) {
      return;
    }
    var card = dom.grid.querySelector('.card[data-index="' + index + '"]');
    if (!card) {
      return;
    }
    var img = card.querySelector("img");
    if (img) {
      img.src = dataUri;
    }
  }

  function thumbnailsDone() {
    if (!dom.grid) {
      return;
    }
    var skeletons = dom.grid.querySelectorAll(".skeleton");
    Array.prototype.forEach.call(skeletons, function (node) {
      if (node.style.display !== "none" && node.textContent === "加载中") {
        node.textContent = "无预览";
        node.style.animation = "none";
        node.style.background = "#f0f1f5";
      }
    });
  }

  function downloadStarted(total) {
    state.downloading = true;
    state.dl = newDl(total);
    updateButtons();
    resetProgress(total);
    setStatus(
      total > 1 ? "正在下载 " + total + " 张原图…" : "正在下载这 1 张原图…",
      "busy"
    );
  }

  function updateBytes(received, expected, filename) {
    if (!state.downloading) {
      return;
    }
    var name = filename ? String(filename) : (state.dl.filename || "-");
    var file = state.dl.files[name];
    if (!file) {
      file = { bytes: 0, expected: 0, finished: false };
      state.dl.files[name] = file;
    }
    // 已完成的图不再接受字节更新：迟到的分块回调会把该张bytes改小，
    // 导致总进度回退（并发下载时偶发）
    if (file.finished) {
      return;
    }
    var bytes = Number(received) || 0;
    if (bytes < file.bytes) {
      // 主地址失败切到兜底地址时字节会归零重来，跟着重置该张的预期总量
      file.expected = 0;
    }
    file.bytes = bytes;
    file.expected = Number(expected) || 0;
    if (filename) {
      state.dl.filename = name;
    }
    renderDownloadBusy();
  }

  function updateProgress(done, total, filename) {
    var dl = state.dl;
    var finished = Number(done) || 0;
    var count = Number(total) || dl.total;
    dl.done = finished;
    dl.total = count;

    var name = filename ? String(filename) : dl.filename;
    if (name) {
      var file = dl.files[name];
      if (!file) {
        file = { bytes: 0, expected: 0, finished: false };
        dl.files[name] = file;
      }
      file.finished = true;
      // 完成即按满额计入，避免兜底换址后总量出现缺口
      if (file.expected <= 0) {
        file.expected = file.bytes;
      }
      if (file.bytes < file.expected) {
        file.bytes = file.expected;
      }
      dl.filename = name;
    }

    // 最后一张完成：务必把进度条与文字都钉到终态，
    // 否则会停在倒数第二张的计数上（旧版就卡在「3 / 4」）
    if (finished >= count) {
      dl.percent = 100;
      setBar("done", 100);
      var agg = aggregate();
      var pieces = [count + " / " + count + " 张"];
      if (agg.bytes > 0) {
        pieces.unshift(fmtBytes(agg.bytes));
      }
      if (dom.progressText) {
        dom.progressText.textContent = pieces.join(" · ");
      }
      setStatus("即将完成，正在写入磁盘…", "busy");
      return;
    }

    renderDownloadBusy();
  }

  function downloadFinished(success, failed, failures) {
    var dl = state.dl;
    var agg = aggregate();
    var elapsed = dl.startedAt ? (Date.now() - dl.startedAt) / 1000 : 0;
    var totalBytes = agg.bytes;

    state.downloading = false;
    updateButtons();
    setBar("done", 100);

    var failedCount = typeof failed === "number" ? failed : 0;
    var okCount = typeof success === "number" ? success : 0;
    var allCount = okCount + failedCount;

    // 终态文字：张数 + 总大小 + 用时（不再依赖过程中累加的 done）
    if (dom.progressText) {
      var tail = [allCount + " / " + allCount + " 张"];
      if (totalBytes > 0) {
        tail.unshift(fmtBytes(totalBytes));
      }
      if (elapsed >= 0.5) {
        tail.push("用时 " + elapsed.toFixed(1) + " s");
      }
      dom.progressText.textContent = tail.join(" · ");
    }
    state.dl = newDl(0);

    var items = [];
    if (Object.prototype.toString.call(failures) === "[object Array]") {
      failures.forEach(function (item) {
        if (item && typeof item === "object") {
          items.push((item.name || "未知文件") + "：" + (item.error || "失败"));
        } else {
          items.push(String(item));
        }
      });
    }
    // 汇总列表为空时退回逐张日志
    if (!items.length && state.logLines.length) {
      items = state.logLines.slice(0, 100);
    }

    setStatus("下载结束：成功 " + okCount + " 张，失败 " + failedCount + " 张",
      failedCount > 0 ? "error" : "ok");
    showModal(
      failedCount > 0 ? "下载完成（有失败）" : "下载完成",
      "成功 " + okCount + " 张，失败 " + failedCount + " 张。",
      items
    );
  }

  function appendLog(text) {
    if (text && state.logLines.length < 200) {
      state.logLines.push(String(text));
    }
  }

  function loginWindowClosed() {
    setStatus("登录窗口已关闭。如果已登录，直接点「解析」即可");
    showToast("登录窗口已关闭，可以点「解析」了");
  }

  window.__xhs = {
    setThumb: setThumb,
    thumbnailsDone: thumbnailsDone,
    downloadStarted: downloadStarted,
    updateProgress: updateProgress,
    updateBytes: updateBytes,
    downloadFinished: downloadFinished,
    appendLog: appendLog,
    loginWindowClosed: loginWindowClosed
  };

  /* ------------------------------------------------------------------ */
  /* 初始化                                                              */
  /* ------------------------------------------------------------------ */

  function markReady() {
    if (state.bridgeReady) {
      return;
    }
    state.bridgeReady = true;
    if (dom.parseBtn) {
      dom.parseBtn.disabled = false;
    }
    setStatus("粘贴链接后点「解析」（或直接回车）");
  }

  function init() {
    cacheDom();

    if (dom.parseBtn) {
      dom.parseBtn.addEventListener("click", doParse);
    }
    if (dom.loginBtn) {
      dom.loginBtn.addEventListener("click", doLogin);
    }
    if (dom.selectAllBtn) {
      dom.selectAllBtn.addEventListener("click", function () {
        selectAll(true);
      });
    }
    if (dom.selectNoneBtn) {
      dom.selectNoneBtn.addEventListener("click", function () {
        selectAll(false);
      });
    }
    if (dom.downloadBtn) {
      dom.downloadBtn.addEventListener("click", doDownload);
    }
    if (dom.input) {
      dom.input.addEventListener("keydown", function (event) {
        if (event.key === "Enter") {
          event.preventDefault();
          doParse();
        }
      });
    }
    if (dom.modalOk) {
      dom.modalOk.addEventListener("click", hideModal);
    }
    if (dom.modalMask) {
      dom.modalMask.addEventListener("click", function (event) {
        if (event.target === dom.modalMask) {
          hideModal();
        }
      });
    }

    updateButtons();
    resetProgress(0);

    if (bridge()) {
      markReady();
    }

    var attempts = 0;
    var timer = window.setInterval(function () {
      attempts += 1;
      if (bridge()) {
        window.clearInterval(timer);
        markReady();
      } else if (attempts > 60) {
        window.clearInterval(timer);
        setStatus("未能连接 Python 后端，请重启软件", "error");
      }
    }, 100);
  }

  window.addEventListener("pywebviewready", markReady);
  window.addEventListener("DOMContentLoaded", init);
})();
