"""js_api 层：暴露给前端 JS 的接口 + 采集窗口的最小桥接。

前端只认这 4 个核心方法：``parse`` / ``download`` / ``pick_folder`` / ``get_status``，
另有 ``login``（「登录」按钮的入口，规格要求必须有）与 ``push_state``（采集窗口 → Python 的数据通道）。

数据提取的三条通道（任一成功即返回）：
    A. ``evaluate_js`` 解析页面内联 ``<script>`` 里的 SSR ``__INITIAL_STATE__`` 文本；
    B. ``evaluate_js`` 触发页面调用 ``pywebview.api.push_state`` 把同一份数据推回来；
    C. Python 侧 requests 直接拉页面 HTML，用纯函数 ``parser.extract_state_from_html`` 抠。

为什么不是直接 ``JSON.stringify(window.__INITIAL_STATE__)``：
运行时它已被 Vue 3 接管为响应式对象，内部 ``dep -> computed`` 存在循环引用与超深嵌套，
``JSON.stringify`` 必定抛 ``Converting circular structure to JSON`` /
``Maximum call stack size exceeded``。实测内联 script 标签里的 SSR JSON 才是干净、完整的数据源。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

import webview

import fetcher
import parser

logger = logging.getLogger(__name__)

# 采集窗口的时间预算
COLLECT_LOAD_TIMEOUT = 25.0
COLLECT_STATE_TIMEOUT = 20.0
COLLECT_POLL_INTERVAL = 0.9
# 轮询多少次之后启用通道 C（服务端直取）
SERVER_FALLBACK_AFTER = 5

LOGIN_URL = "https://www.xiaohongshu.com/explore"

# pywebview 6 用 FileDialog 枚举，旧版本是 webview.FOLDER_DIALOG 常量。
try:
    _FOLDER_DIALOG = webview.FileDialog.FOLDER
except AttributeError:  # pragma: no cover - 兼容老版本
    _FOLDER_DIALOG = webview.FOLDER_DIALOG

# ---------------------------------------------------------------------------
# 注入到采集窗口执行的脚本
# ---------------------------------------------------------------------------

# 取值函数体：返回 {ok, stage, data, err, url, cookie, title}
_GRAB_FN = r"""
function () {
  var out = {ok: false, stage: "none", err: "", data: "", url: "", cookie: "", title: ""};

  function sliceJson(text, from) {
    var i = from;
    while (i < text.length && text.charAt(i) !== "{" && text.charAt(i) !== "[") { i += 1; }
    if (i >= text.length) { return ""; }
    var openChar = text.charAt(i);
    var closeChar = openChar === "{" ? "}" : "]";
    var depth = 0;
    var inString = false;
    var escaped = false;
    var begin = i;
    for (; i < text.length; i += 1) {
      var ch = text.charAt(i);
      if (inString) {
        if (escaped) { escaped = false; }
        else if (ch === "\\") { escaped = true; }
        else if (ch === '"') { inString = false; }
        continue;
      }
      if (ch === '"') { inString = true; }
      else if (ch === openChar) { depth += 1; }
      else if (ch === closeChar) {
        depth -= 1;
        if (depth === 0) { return text.slice(begin, i + 1); }
      }
    }
    return "";
  }

  // state 变量名的候选（改版兜底：保持 __INITIAL_STATE__ 优先）
  var varNames = ["__INITIAL_STATE__", "__INITIALSTATE__", "__XHS_INITIAL_STATE__"];
  var noteMapKeys = ["noteDetailMap", "noteMap", "noteDetailMapV2", "noteDetailList"];
  var noteRootKeys = ["note", "noteDetail", "noteData"];

  // 从 "赋值点" 之后解析出 SSR JSON：直接对象字面量 / JSON.parse("...")
  function valueAfter(text, eqIndex) {
    var i = eqIndex + 1;
    while (i < text.length && /\s/.test(text.charAt(i))) { i += 1; }
    var rest = text.slice(i);
    var pm = /^JSON\.parse\s*\(\s*/.exec(rest);
    if (pm) {
      var q = i + pm[0].length;
      while (q < text.length && /\s/.test(text.charAt(q))) { q += 1; }
      // 用 JSON.parse 反解 JS 字符串字面量（能正确处理转义引号）
      try {
        var qc = text.charAt(q);
        var end = q + 1;
        var esc = false;
        while (end < text.length) {
          var c = text.charAt(end);
          if (esc) { esc = false; }
          else if (c === "\\") { esc = true; }
          else if (c === qc) { break; }
          end += 1;
        }
        var literal = text.slice(q, end + 1);
        return JSON.parse(literal);
      } catch (e) { return ""; }
    }
    return sliceJson(text, i);
  }

  // SSR JSON 里可能出现 JS 字面量 undefined，先规范化再解析（轻量）
  function parseLoose(text) {
    if (!text) { return null; }
    try { return JSON.parse(text); } catch (e) {}
    try {
      var fixed = text.replace(/([:,[]\s*)undefined(?=\s*[,\]}])/g, "$1null");
      return JSON.parse(fixed);
    } catch (e2) { return null; }
  }

  // 判断一个 noteDetailMap 是否至少含一条有效 note（镜像 Python state_has_note_data）
  function noteMapHasData(map) {
    if (!map || typeof map !== "object") { return false; }
    for (var k in map) {
      if (!Object.prototype.hasOwnProperty.call(map, k)) { continue; }
      var entry = map[k];
      if (!entry || typeof entry !== "object") { continue; }
      var n = entry.note || entry.noteDetail || entry.noteInfo || entry.data;
      if (n && typeof n === "object") {
        if (n.imageList || n.images || n.imageListV2 || n.title || n.noteId || n.desc) { return true; }
      }
      if (entry.imageList || entry.images || entry.title || entry.noteId) { return true; }
    }
    return false;
  }

  // state 是否真的含 note 数据（用于 A1 空壳校验）
  function stateHasNote(state) {
    if (!state || typeof state !== "object") { return false; }
    var roots = [];
    for (var r = 0; r < noteRootKeys.length; r += 1) {
      if (state[noteRootKeys[r]] && typeof state[noteRootKeys[r]] === "object") {
        roots.push(state[noteRootKeys[r]]);
      }
    }
    roots.push(state); // 顶层直挂
    for (var i = 0; i < roots.length; i += 1) {
      var root = roots[i];
      for (var m = 0; m < noteMapKeys.length; m += 1) {
        if (noteMapHasData(root[noteMapKeys[m]])) { return true; }
      }
      if (root.imageList || root.images || root.title || root.noteId) { return true; }
    }
    return false;
  }

  // 轻量裁剪：只保留可序列化字段，断开 Vue 响应式代理的循环引用，设深度/数量上限
  function prune(value, seen, depth) {
    if (value === null || value === undefined) { return undefined; }
    var t = typeof value;
    if (t === "string" || t === "number" || t === "boolean") { return value; }
    if (t !== "object" || depth > 12) { return undefined; }
    if (seen.indexOf(value) >= 0) { return undefined; }
    seen.push(value);
    var result;
    if (Array.isArray(value)) {
      result = [];
      for (var i = 0; i < value.length && i < 400; i += 1) {
        var item = prune(value[i], seen, depth + 1);
        result.push(item === undefined ? null : item);
      }
    } else {
      result = {};
      var count = 0;
      for (var key in value) {
        if (count > 300) { break; }
        if (!Object.prototype.hasOwnProperty.call(value, key)) { continue; }
        if (key === "dep" || key === "effect" || key === "vm" || key === "__ob__" ||
            key.indexOf("__v_") === 0) { continue; }
        var sub;
        try { sub = value[key]; } catch (e) { continue; }
        var pruned = prune(sub, seen, depth + 1);
        if (pruned !== undefined) { result[key] = pruned; count += 1; }
      }
    }
    seen.pop();
    return result;
  }

  // 在对象树里找承载 note 的节点（支持 Pinia _s Map / $pinia / 各种 __ 全局）
  function digForNote(obj, depth) {
    if (!obj || typeof obj !== "object" || depth > 5) { return null; }
    for (var m = 0; m < noteMapKeys.length; m += 1) {
      if (noteMapHasData(obj[noteMapKeys[m]])) { return obj; }
    }
    var childKeys = ["note", "noteDetail", "noteData", "state", "$state", "_s", "stores", "value", "data"];
    for (var i = 0; i < childKeys.length; i += 1) {
      var child = obj[childKeys[i]];
      if (!child || typeof child !== "object") { continue; }
      var found = null;
      if (typeof Map !== "undefined" && child instanceof Map) {
        if (child.forEach) {
          child.forEach(function (val) { if (!found) { found = digForNote(val, depth + 1); } });
        }
      } else if (Array.isArray(child)) {
        for (var j = 0; j < child.length && !found; j += 1) { found = digForNote(child[j], depth + 1); }
      } else {
        found = digForNote(child, depth + 1);
      }
      if (found) { return found; }
    }
    return null;
  }

  // 通道 A2：从运行时全局对象里找填充后的 note（客户端 API 加载完成后）
  function runtimeNoteJson() {
    var roots = [];
    var names = ["__INITIAL_STATE__", "__INITIALSTATE__", "__XHS_INITIAL_STATE__",
                 "$pinia", "__PINIA__", "__NUXT__", "__NEXT_DATA__"];
    for (var n = 0; n < names.length; n += 1) {
      try { if (window[names[n]] && typeof window[names[n]] === "object") { roots.push(window[names[n]]); } } catch (e) {}
    }
    // 兜底：扫描所有 __ / $ 开头的全局对象
    try {
      for (var key in window) {
        if (key.indexOf("__") === 0 || key.charAt(0) === "$") {
          if (window[key] && typeof window[key] === "object") { roots.push(window[key]); }
        }
      }
    } catch (e2) {}
    for (var i = 0; i < roots.length; i += 1) {
      var holder = digForNote(roots[i], 0);
      if (!holder) { continue; }
      // 只序列化 note 子树，规避整体 state 的循环引用
      var pruned = prune({note: holder}, [], 0);
      if (!pruned) { continue; }
      try {
        var json = JSON.stringify(pruned);
        if (json && stateHasNote(parseLoose(json))) { return json; }
      } catch (e3) {}
    }
    return "";
  }

  try {
    out.url = String(location.href || "");
    out.title = String(document.title || "");
    try { out.cookie = String(document.cookie || ""); } catch (e) { out.cookie = ""; }

    var shell = "";

    // 通道 A1：内联 script 里的 SSR JSON —— 必须确认含真实 note 数据，空壳让位给 A2
    var tags = document.querySelectorAll("script");
    for (var i = 0; i < tags.length; i += 1) {
      var tag = tags[i];
      var text = tag.textContent || "";

      // A1a：赋值形态，逐个候选变量名尝试
      for (var v = 0; v < varNames.length; v += 1) {
        var name = varNames[v];
        var at = text.indexOf(name);
        if (at < 0) { continue; }
        var eq = text.indexOf("=", at + name.length);
        if (eq < 0) { continue; }
        var raw = valueAfter(text, eq);
        if (raw && raw.length > 32) {
          var parsed = parseLoose(raw);
          if (stateHasNote(parsed)) {
            out.ok = true;
            out.stage = "script-tag";
            out.data = raw;
            return out;
          }
          if (!shell) { shell = raw; } // 记住空壳但不提前返回
        }
      }

      // A1b：<script type="application/json"> 注入形态，变量名在属性里
      var isJsonScript = String(tag.getAttribute("type") || "").toLowerCase() === "application/json";
      var attrs = (tag.getAttribute("id") || "") + " " + (tag.getAttribute("data-state") || "");
      if (isJsonScript && /^\s*[{[]/.test(text)) {
        for (var w = 0; w < varNames.length; w += 1) {
          if (!attrs || attrs.indexOf(varNames[w]) >= 0) {
            var p2 = parseLoose(text.trim());
            if (stateHasNote(p2)) {
              out.ok = true;
              out.stage = "json-script";
              out.data = text.trim();
              return out;
            }
          }
        }
      }
    }

    // 通道 A2：运行时 state（note 由客户端脚本加载，需每次轮询重新读取）
    var runtimeJson = runtimeNoteJson();
    if (runtimeJson) {
      out.ok = true;
      out.stage = "runtime-state";
      out.data = runtimeJson;
      return out;
    }

    // 都不含 note：不返回空壳，交给上层继续轮询，等待 note 加载完成
    out.stage = shell ? "shell-only" : "no-note";
    if (shell) { out.err = "SSR state is a shell without note data"; }
  } catch (err) {
    out.err += " | outer:" + String(err);
  }

  return out;
}
"""

_GRAB_JS = "(" + _GRAB_FN + ")()"

# 通道 B：把同一份数据通过 pywebview 桥推回 Python
_PUSH_JS = (
    "(function () {"
    "  try {"
    "    var api = window.pywebview && window.pywebview.api;"
    "    if (!api || typeof api.push_state !== 'function') { return 0; }"
    "    var out = (" + _GRAB_FN + ")();"
    "    if (out && out.ok && out.data) {"
    "      api.push_state(out.data);"
    "      return 1;"
    "    }"
    "    return 0;"
    "  } catch (err) { return 0; }"
    "})()"
)

_TEXT_JS = r"""
(function () {
  try {
    var body = document.body;
    return body ? (body.innerText || "").slice(0, 4000) : "";
  } catch (err) {
    return "";
  }
})()
"""


class CollectorBridge:
    """采集窗口的 js_api：只接收 ``__INITIAL_STATE__``，不暴露任何危险能力。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._payload = ""
        self.hits = 0

    def push_state(self, payload: Any = "") -> bool:
        """接收采集窗口推来的 state JSON 字符串。

        Args:
            payload: ``JSON.stringify`` 之后的 ``__INITIAL_STATE__``。

        Returns:
            是否接收成功。
        """
        try:
            text = payload if isinstance(payload, str) else str(payload)
        except Exception:  # pragma: no cover - 兜底
            return False
        if not text.strip():
            return False
        with self._lock:
            if len(text) > len(self._payload):
                self._payload = text
            self.hits += 1
        return True

    def take(self) -> str:
        """取走并清空已收到的 payload。"""
        with self._lock:
            payload = self._payload
            self._payload = ""
            return payload


def _first_path(selection: Any) -> str:
    """把 create_file_dialog 的返回值统一成单一路径字符串。"""
    if not selection:
        return ""
    if isinstance(selection, str):
        return selection
    if isinstance(selection, (list, tuple)) and selection:
        first = selection[0]
        return first if isinstance(first, str) else str(first)
    return ""


class XhsApi:
    """前端 JS 通过 ``window.pywebview.api.*`` 调用本类方法。"""

    def __init__(self) -> None:
        self._window: webview.Window | None = None
        self._collector: webview.Window | None = None
        self._result: parser.ParseResult | None = None
        self._cookie: str = ""
        self._last_folder: str = ""
        self._downloading = False
        self._download_lock = threading.Lock()
        self._thumb_loader: fetcher.ThumbnailLoader | None = None
        self._downloader: fetcher.ImageDownloader | None = None
        self._last_summary: dict[str, Any] = {
            "success": 0,
            "failed": 0,
            "failures": [],
        }
        # 字节进度的推送节流：文件名 -> (上次推送时间, 上次字节数)
        self._byte_push: dict[str, tuple[float, int]] = {}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def _attach(self, window: webview.Window) -> None:
        """绑定主窗口（main.py 在 create_window 之后调用）。

        方法名以下划线开头，避免 pywebview 把它挂到 ``window.pywebview.api.attach``
        暴露给 JS——那是纯 Python 侧的生命周期钩子，不该出现在前端 API 面上。
        """
        self._window = window

    # ------------------------------------------------------------------
    # JS → Python 推送工具
    # ------------------------------------------------------------------

    def _push(self, script: str) -> None:
        """在主窗口执行一段 JS，失败静默（窗口可能已关闭）。"""
        window = self._window
        if window is None:
            return
        try:
            window.evaluate_js(script)
        except Exception as exc:  # 窗口已销毁 / 还没 ready
            logger.debug("推送前端脚本失败: %s", exc)

    # ------------------------------------------------------------------
    # 对外方法 1：parse
    # ------------------------------------------------------------------

    def parse(self, url: str = "") -> dict[str, Any]:
        """解析笔记链接：打开采集窗口 → 抓取图片清单 → 关闭窗口。

        Args:
            url: 用户粘贴的链接或分享文案。

        Returns:
            ``{ok, images, count, title, notice, error, keep_window}``。
        """
        try:
            return self._parse(url)
        except Exception as exc:  # 顶层兜住，绝不把异常抛回 JS
            logger.exception("parse 发生未预期异常")
            return {"ok": False, "error": f"解析时出现异常：{exc}"}

    def _parse(self, url: str) -> dict[str, Any]:
        target = parser.normalize_input(url)
        if not target:
            return {
                "ok": False,
                "error": (
                    "请粘贴小红书笔记链接或 24 位笔记 ID"
                    "（支持 xhslink 短链和 explore 链接）。"
                ),
            }
        if not parser.is_xhs_link(target):
            return {"ok": False, "error": "这不是小红书的链接，请检查后重试。"}

        self._cancel_thumbs()
        self._result = None
        self._close_collector()

        note_hint = parser.extract_note_id(target)
        bridge = CollectorBridge()
        try:
            window = webview.create_window(
                "正在读取笔记，请稍候…",
                target,
                width=1080,
                height=820,
                min_size=(720, 520),
                js_api=bridge,
                text_select=True,
                confirm_close=False,
            )
        except Exception as exc:
            logger.exception("创建采集窗口失败")
            return {"ok": False, "error": f"无法打开采集窗口：{exc}"}

        self._collector = window
        loaded = threading.Event()
        closed = threading.Event()

        def _on_loaded(*_args: Any) -> None:
            loaded.set()

        def _on_closed(*_args: Any) -> None:
            closed.set()

        try:
            window.events.loaded += _on_loaded
            window.events.closed += _on_closed
        except Exception as exc:  # pragma: no cover
            logger.warning("绑定采集窗口事件失败: %s", exc)

        outcome = self._collect(window, bridge, loaded, closed, note_hint, target)
        closed_by_user = closed.is_set()

        if outcome.ok:
            self._close_collector()
            self._result = outcome
            payload = outcome.as_dict()
            payload["folder"] = self._last_folder
            self._start_thumbnail_stream(outcome)
            logger.info(
                "解析成功 note_id=%s 图片=%d 跳过=%d",
                outcome.note_id,
                outcome.count,
                outcome.skipped,
            )
            return payload

        # 失败：需要登录时保留窗口，让用户能直接在里面扫码
        keep_open = (
            not closed_by_user
            and outcome.error_code in ("login_required", "no_state", "timeout")
        )
        if not keep_open:
            self._close_collector()

        logger.info("解析失败 code=%s error=%s", outcome.error_code, outcome.error)
        return {
            "ok": False,
            "error": outcome.error,
            "code": outcome.error_code,
            "keep_window": keep_open,
        }

    # ------------------------------------------------------------------
    # 采集窗口数据提取（三通道）
    # ------------------------------------------------------------------

    def _collect(
        self,
        window: webview.Window,
        bridge: CollectorBridge,
        loaded: threading.Event,
        closed: threading.Event,
        note_hint: str,
        target_url: str,
    ) -> parser.ParseResult:
        """等页面加载 → 轮询取 state → 解析。"""
        if not loaded.wait(COLLECT_LOAD_TIMEOUT):
            return parser.ParseResult(
                ok=False,
                error_code="load_timeout",
                error="笔记页面加载超时，请检查网络后重试。",
            )

        deadline = time.monotonic() + COLLECT_STATE_TIMEOUT
        best: parser.ParseResult | None = None
        missing_hits = 0
        attempts = 0
        channel_stats = {"A": 0, "B": 0, "C": 0}
        last_url = target_url

        while time.monotonic() < deadline:
            if closed.is_set():
                return parser.ParseResult(
                    ok=False,
                    error_code="closed",
                    error="采集窗口已被关闭，已取消本次解析。",
                )

            attempts += 1
            raw = ""
            channel = ""

            # 通道 A：evaluate_js 读内联 script 的 SSR JSON
            grab = self._grab(window)
            if grab.get("url"):
                last_url = str(grab.get("url"))
            if grab.get("ok") and grab.get("data"):
                raw = str(grab.get("data"))
                channel = "A"
            else:
                # 通道 B：让页面自己把数据推回来
                self._trigger_push(window)
                pushed = bridge.take()
                if pushed:
                    raw = pushed
                    channel = "B"

            # 落在 404 / 错误页：直接给确定结论，不必再等
            if attempts >= 2:
                page_error = parser.describe_page_url_error(last_url)
                if page_error:
                    logger.info("页面落在错误页：%s (%s)", last_url[:120], page_error)
                    return parser.ParseResult(
                        ok=False, error_code="note_missing", error=page_error
                    )

            # 通道 C：页面迟迟拿不到，直接服务端拉 HTML
            if not raw and attempts >= SERVER_FALLBACK_AFTER:
                html_state = self._fetch_state_from_server(last_url, grab.get("cookie", ""))
                if html_state:
                    raw = html_state
                    channel = "C"

            if raw:
                hint = parser.extract_note_id(last_url) or note_hint
                result = parser.parse_note_state(raw, hint)
                if result.ok:
                    channel_stats[channel] = channel_stats.get(channel, 0) + 1
                    logger.info(
                        "state 通道命中：%s（A=%d B=%d C=%d，第 %d 次轮询）",
                        channel,
                        channel_stats["A"],
                        channel_stats["B"],
                        channel_stats["C"],
                        attempts,
                    )
                    cookie = str(grab.get("cookie") or "")
                    if cookie:
                        self._cookie = cookie
                    return result

                best = result

                # 2026-12 改版关键守卫：SSR state 已不再注入 note（实测只有
                # global/user/feed 等 store 的空壳）。空壳里 user.loggedIn 往往是
                # false，但真实登录态在 WebView cookie / 运行时 store 里——若把它
                # 当成 login_required/note_missing 直接返回，就会在 note 由客户端
                # 异步加载完成之前过早判定失败（用户看到的"图片解析失败"）。
                # 因此：只要 state 里根本没有 note 数据，就当"还没就绪"，继续轮询，
                # 让通道 A2 有机会读到填充后的运行时 note。
                if not parser.state_has_note_data(raw):
                    time.sleep(COLLECT_POLL_INTERVAL)
                    continue

                if result.error_code not in ("no_state", "note_missing", "bad_json"):
                    # login_required / no_image 属于确定性结论，直接返回
                    return result
                if result.error_code == "note_missing":
                    missing_hits += 1
                    if missing_hits >= 6:
                        return result
            else:
                self._trigger_push(window)

            time.sleep(COLLECT_POLL_INTERVAL)

        if best is not None:
            return best

        # 完全拿不到 state：判断是不是卡在登录墙
        page_text = self._eval_string(window, _TEXT_JS)
        if parser.detect_login_wall(page_text):
            return parser.ParseResult(
                ok=False,
                error_code="login_required",
                error="需要登录。请在弹出的窗口里扫码登录，然后重新点「解析」。",
            )
        logger.info("三个通道均未取到 __INITIAL_STATE__，最后 URL=%s", last_url)
        return parser.ParseResult(
            ok=False,
            error_code="timeout",
            error="没能读取到笔记数据。若是私密笔记，请先在软件里登录后重试。",
        )

    def _grab(self, window: webview.Window) -> dict[str, Any]:
        """执行取值脚本，返回规范化后的结果字典。"""
        empty = {"ok": False, "stage": "none", "data": "", "err": "", "url": "", "cookie": ""}
        if window is None:
            return empty
        try:
            value = window.evaluate_js(_GRAB_JS)
        except Exception as exc:
            logger.debug("evaluate_js 取值失败: %s", exc)
            empty["err"] = str(exc)
            return empty

        if isinstance(value, dict):
            result = {
                "ok": bool(value.get("ok")),
                "stage": str(value.get("stage") or "none"),
                "data": str(value.get("data") or ""),
                "err": str(value.get("err") or ""),
                "url": str(value.get("url") or ""),
                "cookie": str(value.get("cookie") or ""),
            }
            if result["err"] and not result["ok"]:
                logger.debug("取值脚本报告异常: %s", result["err"])
            return result

        if isinstance(value, str) and value.strip():
            # 老版本 pywebview 可能把对象当字符串返回
            try:
                parsed = json.loads(value)
            except (TypeError, ValueError):
                return empty
            if isinstance(parsed, dict):
                return {
                    "ok": bool(parsed.get("ok")),
                    "stage": str(parsed.get("stage") or "none"),
                    "data": str(parsed.get("data") or ""),
                    "err": str(parsed.get("err") or ""),
                    "url": str(parsed.get("url") or ""),
                    "cookie": str(parsed.get("cookie") or ""),
                }
        return empty

    def _fetch_state_from_server(self, url: str, cookie: str = "") -> str:
        """通道 C：Python 直接拉页面 HTML 抠 state。"""
        if not url or not url.startswith(("http://", "https://")):
            return ""
        try:
            html = fetcher.fetch_html(url, cookie)
        except Exception as exc:
            logger.debug("服务端兜底取页面失败: %s", exc)
            return ""
        state = parser.extract_state_from_html(html)
        if state:
            logger.info("通道 C 命中：服务端 HTML 长度=%d", len(html))
        return state

    def _eval_string(self, window: webview.Window, script: str) -> str:
        """执行 JS 并把结果规范成字符串。异常一律返回空串。"""
        if window is None:
            return ""
        try:
            value = window.evaluate_js(script)
        except Exception as exc:
            logger.debug("evaluate_js 失败: %s", exc)
            return ""

        if isinstance(value, str):
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, dict):
            try:
                return json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError):
                return ""
        return ""

    def _trigger_push(self, window: webview.Window) -> None:
        """通过页面调用 push_state 把数据推到 Python。"""
        if window is None:
            return
        try:
            window.evaluate_js(_PUSH_JS)
        except Exception as exc:
            logger.debug("push_state 通道触发失败: %s", exc)

    def _close_collector(self) -> None:
        """关闭采集窗口（幂等）。"""
        window = self._collector
        self._collector = None
        if window is None:
            return
        try:
            window.destroy()
        except Exception as exc:
            logger.debug("关闭采集窗口失败: %s", exc)

    # ------------------------------------------------------------------
    # 缩略图流
    # ------------------------------------------------------------------

    def _start_thumbnail_stream(self, result: parser.ParseResult) -> None:
        """后台并发抓缩略图，逐张推给前端（不阻塞解析返回）。"""
        loader = fetcher.ThumbnailLoader(
            result.images, self._cookie, on_thumb=self._on_thumb
        )
        self._thumb_loader = loader

        def _run() -> None:
            try:
                loader.run()
            except Exception as exc:  # pragma: no cover
                logger.exception("缩略图线程异常: %s", exc)
            finally:
                self._push("window.__xhs && window.__xhs.thumbnailsDone()")

        thread = threading.Thread(target=_run, name="thumbs", daemon=True)
        thread.start()

    def _on_thumb(self, index: int, data_uri: str) -> None:
        """单张缩略图就绪，推给前端。"""
        if not data_uri:
            return
        payload = json.dumps(data_uri)
        self._push(f"window.__xhs && window.__xhs.setThumb({int(index)}, {payload})")

    def _cancel_thumbs(self) -> None:
        """取消上一轮的缩略图任务。"""
        loader = self._thumb_loader
        self._thumb_loader = None
        if loader is not None:
            try:
                loader.cancel()
            except Exception as exc:  # pragma: no cover
                logger.debug("取消缩略图任务失败: %s", exc)

    # ------------------------------------------------------------------
    # 对外方法 2：pick_folder
    # ------------------------------------------------------------------

    def pick_folder(self) -> dict[str, Any]:
        """弹出系统文件夹选择框。

        Returns:
            ``{ok, path}`` 或 ``{ok: False, cancelled: True}``。
        """
        try:
            folder = self._ask_folder()
        except Exception as exc:
            logger.exception("选择文件夹失败")
            return {"ok": False, "error": f"打开文件夹选择框失败：{exc}"}
        if not folder:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": folder}

    def _ask_folder(self) -> str:
        """内部：弹窗选目录，返回路径或空串。"""
        window = self._window
        if window is None:
            return ""

        default_dir = self._last_folder
        if not default_dir:
            pictures = Path.home() / "Pictures"
            default_dir = str(pictures if pictures.is_dir() else Path.home())

        selected: Any = None
        try:
            selected = window.create_file_dialog(
                _FOLDER_DIALOG, directory=default_dir
            )
        except TypeError:
            # 老版本 pywebview 的签名差异
            selected = window.create_file_dialog(_FOLDER_DIALOG)
        except Exception as exc:
            logger.warning("create_file_dialog 失败: %s", exc)
            return ""

        folder = _first_path(selected)
        if folder:
            self._last_folder = folder
        return folder

    # ------------------------------------------------------------------
    # 对外方法 3：download
    # ------------------------------------------------------------------

    def download(self, indices: Any = None) -> dict[str, Any]:
        """下载选中的图片。

        Args:
            indices: 选中的下标集合，支持 list/tuple/逗号分隔字符串/单个整数。

        Returns:
            ``{ok, total, folder}``；失败时带 ``error``；用户取消时 ``cancelled: True``。
        """
        try:
            return self._download(indices)
        except Exception as exc:  # 顶层兜住
            logger.exception("download 发生未预期异常")
            return {"ok": False, "error": f"下载时出现异常：{exc}"}

    def _download(self, indices: Any) -> dict[str, Any]:
        result = self._result
        if result is None or not result.ok or not result.images:
            return {"ok": False, "error": "请先解析笔记。"}

        with self._download_lock:
            if self._downloading:
                return {"ok": False, "error": "正在下载中，请稍候。"}

        picked = self._normalize_indices(indices, result.count)
        if not picked:
            return {"ok": False, "error": "请先选择要下载的图片。"}

        folder = self._ask_folder()
        if not folder:
            return {"ok": False, "cancelled": True}

        total = len(picked)
        entries = [result.images[index] for index in picked]
        tasks: list[fetcher.DownloadTask] = [
            fetcher.DownloadTask(
                entry.original_url,
                parser.make_filename(result.stem, position, total),
                entry.original_url_fallback,
            )
            for position, entry in enumerate(entries, 1)
        ]

        self._byte_push = {}
        downloader = fetcher.ImageDownloader(
            tasks,
            folder,
            self._cookie,
            on_progress=self._on_progress,
            on_item=self._on_item,
            on_bytes=self._on_bytes,
        )
        self._downloader = downloader

        with self._download_lock:
            self._downloading = True

        def _run() -> None:
            success = 0
            failures: list[dict[str, str]] = []
            try:
                success, failures = downloader.run()
            except Exception as exc:  # pragma: no cover - 兜底防崩
                logger.exception("下载线程异常")
                failures = [{"name": "-", "error": f"下载线程异常：{exc}"}]
            finally:
                with self._download_lock:
                    self._downloading = False

            self._last_summary = {
                "success": success,
                "failed": len(failures),
                "failures": failures,
            }
            logger.info("下载结束 成功=%d 失败=%d", success, len(failures))
            failures_json = json.dumps(failures, ensure_ascii=False)
            self._push(
                "window.__xhs && window.__xhs.downloadFinished"
                f"({success}, {len(failures)}, {failures_json})"
            )

        thread = threading.Thread(target=_run, name="download", daemon=True)
        thread.start()

        self._push(f"window.__xhs && window.__xhs.downloadStarted({total})")
        return {"ok": True, "total": total, "folder": folder}

    def _on_progress(self, done: int, total: int, filename: str) -> None:
        """单张完成 → 更新前端进度条。"""
        name = json.dumps(filename, ensure_ascii=False)
        self._push(
            f"window.__xhs && window.__xhs.updateProgress({done}, {total}, {name})"
        )

    def _on_bytes(self, received: int, expected: int, filename: str) -> None:
        """单张的字节进度 → 前端（节流，避免刷爆 IPC）。

        单张大图时进度条拿不到"已完成张数"的变化，只能靠字节数表达，
        因此这里按文件名记录上次推送，200ms 内或字节未增长则跳过。
        """
        now = time.monotonic()
        last = self._byte_push.get(filename)
        if last is not None and now - last[0] < 0.2 and received > last[1]:
            return
        self._byte_push[filename] = (now, received)
        name = json.dumps(filename, ensure_ascii=False)
        self._push(
            "window.__xhs && window.__xhs.updateBytes"
            f"({int(received)}, {int(expected)}, {name})"
        )

    def _on_item(self, ok: bool, filename: str, error: str) -> None:
        """单张结果 → 前端日志（失败才显示）。"""
        if ok:
            return
        payload = json.dumps(f"{filename}：{error}", ensure_ascii=False)
        self._push(f"window.__xhs && window.__xhs.appendLog({payload})")

    @staticmethod
    def _normalize_indices(indices: Any, count: int) -> list[int]:
        """把各种形态的入参统一成去重、有序、合法的下标列表。"""
        raw: list[Any] = []
        if indices is None:
            return []
        if isinstance(indices, bool):
            return []
        if isinstance(indices, (int, float)):
            raw = [indices]
        elif isinstance(indices, str):
            raw = [part for part in indices.replace(" ", "").split(",") if part]
        elif isinstance(indices, (list, tuple, set)):
            raw = list(indices)
        else:
            return []

        picked: list[int] = []
        seen: set[int] = set()
        for item in raw:
            try:
                value = int(item)
            except (TypeError, ValueError):
                continue
            if 0 <= value < count and value not in seen:
                seen.add(value)
                picked.append(value)
        return picked

    # ------------------------------------------------------------------
    # 对外方法 4：get_status
    # ------------------------------------------------------------------

    def get_status(self) -> dict[str, Any]:
        """返回当前状态，供前端初始化或异常后重新同步。"""
        result = self._result
        return {
            "ok": True,
            "parsed": bool(result is not None and result.ok),
            "title": result.title if result else "",
            "count": result.count if result else 0,
            "notice": result.notice if result else "",
            "downloading": self._downloading,
            "folder": self._last_folder,
            "last_summary": self._last_summary,
        }

    # ------------------------------------------------------------------
    # 附加：login（「登录」按钮入口）
    # ------------------------------------------------------------------

    def login(self) -> dict[str, Any]:
        """打开登录窗口（加载 explore 页，用户扫码/账号登录）。

        登录态由 WebView2 持久化到 storage_path，关掉软件后依然有效。
        """
        try:
            self._close_collector()
            bridge = CollectorBridge()
            window = webview.create_window(
                "登录小红书（扫码或账号登录后可直接关闭本窗口）",
                LOGIN_URL,
                width=1080,
                height=820,
                min_size=(720, 520),
                js_api=bridge,
                text_select=True,
                confirm_close=False,
            )
            self._collector = window

            def _on_closed(*_args: Any) -> None:
                self._push("window.__xhs && window.__xhs.loginWindowClosed()")

            try:
                window.events.closed += _on_closed
            except Exception as exc:  # pragma: no cover
                logger.warning("绑定登录窗口事件失败: %s", exc)

            return {"ok": True}
        except Exception as exc:
            logger.exception("打开登录窗口失败")
            return {"ok": False, "error": f"无法打开登录窗口：{exc}"}
