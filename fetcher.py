"""网络层：所有对小红书 CDN 的请求都在这里，只用 requests，不依赖 UI。

关键约束：
    * ``ci.xiaohongshu.com`` 会校验 ``Referer``，缺失必定 403；
    * ``UA`` 必须是桌面 Chrome；
    * 缩略图转 base64 data URI 交给前端，避免本地页面直连 CDN；
    * 并发不超过 MAX_WORKERS=3；
    * 任何单张失败都不影响其它图片。
"""

from __future__ import annotations

import base64
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import requests

import parser

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REFERER = "https://www.xiaohongshu.com/"
ACCEPT_IMAGE = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"

CONNECT_TIMEOUT = 10
READ_TIMEOUT = 60
RETRY_TIMES = 2  # 首次 + 1 次重试
MAX_WORKERS = 3

_MIN_IMAGE_BYTES = 256

# 图片 magic number → MIME
_MAGIC_MIME: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
    (b"RIFF", "image/webp"),
)


class FetchError(Exception):
    """下载失败，message 为可直接展示给用户的中文文案。"""


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def sniff_mime(data: bytes, default: str = "image/jpeg") -> str:
    """根据文件头推断 MIME。"""
    if not isinstance(data, (bytes, bytearray)) or not data:
        return default
    head = bytes(data[:16])
    for magic, mime in _MAGIC_MIME:
        if head.startswith(magic):
            return mime
    if head.startswith(b"<") or head.startswith(b"{"):
        return "text/html"
    return default


def build_headers(cookie: str = "", referer: str = REFERER) -> dict[str, str]:
    """构造请求头。

    Args:
        cookie: 可选 Cookie 字符串（从采集窗口的 document.cookie 抓取）。
        referer: Referer，默认站内首页。

    Returns:
        请求头字典。
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": ACCEPT_IMAGE,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    if isinstance(cookie, str) and cookie.strip():
        headers["Cookie"] = cookie.strip()
    return headers


def describe_error(exc: BaseException, status_code: int = 0) -> str:
    """把异常翻译成中文提示。"""
    if status_code:
        if status_code in (401, 403):
            return f"无访问权限（HTTP {status_code}），可能需要在软件里重新登录"
        if status_code == 404:
            return "图片不存在（HTTP 404）"
        if status_code == 429:
            return "请求过于频繁（HTTP 429），请稍后再试"
        if 500 <= status_code:
            return f"服务器错误（HTTP {status_code}）"
        return f"HTTP {status_code}"

    if isinstance(exc, requests.exceptions.Timeout):
        return "网络超时"
    if isinstance(exc, requests.exceptions.SSLError):
        return "HTTPS 握手失败"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "网络连接失败，请检查网络"
    if isinstance(exc, FetchError):
        return str(exc) or "下载失败"
    if isinstance(exc, OSError):
        return f"写入文件失败：{exc.strerror or exc}"
    return f"下载失败：{exc}" if str(exc) else "下载失败"


_TLS = threading.local()


def _session() -> requests.Session:
    """每个线程复用一个 Session，减少握手开销。"""
    session = getattr(_TLS, "session", None)
    if session is None:
        session = requests.Session()
        _TLS.session = session
    return session


# ---------------------------------------------------------------------------
# 底层请求
# ---------------------------------------------------------------------------


def _read_body(
    response: requests.Response,
    on_bytes: Callable[[int, int], None] | None = None,
) -> bytes:
    """读取响应正文。

    传入 ``on_bytes`` 时改为分块流式读取，边读边回调 ``(已接收, 总字节)``，
    总字节未知时给 0。这样单张大图也能显示出真实的字节进度。
    """
    if on_bytes is None:
        return response.content or b""

    try:
        expected = int(response.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        expected = 0

    chunks: list[bytes] = []
    received = 0
    try:
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            chunks.append(chunk)
            received += len(chunk)
            try:
                on_bytes(received, expected)
            except Exception:  # pragma: no cover - 回调异常不影响下载
                pass
    finally:
        response.close()
    return b"".join(chunks)


def fetch_bytes(
    url: str,
    cookie: str = "",
    retry: int = RETRY_TIMES,
    on_bytes: Callable[[int, int], None] | None = None,
) -> bytes:
    """抓取二进制内容（带 403 兜底与重试）。

    403 时依次尝试：
        1. UA + Referer: https://www.xiaohongshu.com/
        2. UA + Referer: https://www.xiaohongshu.com/explore
        3. 只带 UA（部分 CDN 节点反而拒绝第三方 Referer）

    Args:
        url: 目标地址。
        cookie: 可选 Cookie。
        retry: 尝试轮数。
        on_bytes: 可选，``(已接收字节, 总字节或0)`` 回调，用于展示下载进度。

    Returns:
        响应正文。

    Raises:
        FetchError: 全部尝试失败。
    """
    if not isinstance(url, str) or not url.strip():
        raise FetchError("图片地址为空")

    referers = (REFERER, "https://www.xiaohongshu.com/explore", "")
    attempts = max(1, retry)
    last_message = "下载失败"

    for round_index in range(attempts):
        for referer in referers:
            try:
                response = _session().get(
                    url,
                    headers=build_headers(cookie, referer),
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                    allow_redirects=True,
                    stream=on_bytes is not None,
                )
            except requests.exceptions.RequestException as exc:
                last_message = describe_error(exc)
                continue

            if response.status_code == 200:
                data = _read_body(response, on_bytes)
                mime = sniff_mime(data, default="")
                if mime == "text/html" or len(data) < _MIN_IMAGE_BYTES:
                    last_message = "服务器返回的不是图片内容"
                    continue
                return data

            last_message = describe_error(None, response.status_code)
            try:
                response.close()  # 流式请求下必须显式释放连接
            except Exception:  # pragma: no cover
                pass
            # 403/401 时换 Referer 再试；其它状态码直接重试下一轮
            if response.status_code in (401, 403):
                continue
            break

    raise FetchError(last_message)


def fetch_thumbnail_data_uri(
    file_id: str, cookie: str = "", width: int = parser.THUMB_WIDTH, alt_token: str = ""
) -> str:
    """抓取缩略图并转成 data URI。

    Args:
        file_id: 图片标识（可带场景前缀）。
        cookie: 可选 Cookie。
        width: 缩放宽度。
        alt_token: 兜底标识（纯 id 或带前缀形态），首个失败时再试一次。

    Returns:
        ``data:image/xxx;base64,...``；失败返回空字符串。
    """
    tokens = [file_id]
    if alt_token and alt_token != file_id:
        tokens.append(alt_token)

    for token in tokens:
        url = parser.build_thumb_url(token, width)
        if not url:
            continue
        try:
            data = fetch_bytes(url, cookie, retry=2)
        except FetchError as exc:
            logger.warning("缩略图抓取失败 %s: %s", token, exc)
            continue
        mime = sniff_mime(data)
        encoded = base64.b64encode(data).decode("ascii")
        return f"data:{mime};base64,{encoded}"
    return ""


def fetch_thumbnail_fallback_data_uri(url: str, cookie: str = "") -> str:
    """用直链兜底抓缩略图。"""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return ""
    try:
        data = fetch_bytes(url, cookie, retry=1)
    except FetchError as exc:
        logger.warning("兜底缩略图抓取失败 %s: %s", url, exc)
        return ""
    mime = sniff_mime(data)
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def fetch_html(url: str, cookie: str = "") -> str:
    """抓取页面 HTML 源码（通道 C 服务端直取用）。

    Args:
        url: 页面地址。
        cookie: 可选 Cookie（登录态下的私密笔记需要）。

    Returns:
        HTML 文本；失败返回空字符串。
    """
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return ""

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": REFERER,
    }
    if isinstance(cookie, str) and cookie.strip():
        headers["Cookie"] = cookie.strip()

    try:
        response = _session().get(
            url,
            headers=headers,
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            allow_redirects=True,
        )
    except requests.exceptions.RequestException as exc:
        logger.warning("抓取页面失败 %s: %s", url, exc)
        return ""

    if response.status_code != 200:
        logger.warning("抓取页面失败 %s: HTTP %s", url, response.status_code)
        return ""

    response.encoding = response.encoding or "utf-8"
    return response.text or ""


# ---------------------------------------------------------------------------
# 原图落盘
# ---------------------------------------------------------------------------


def _unique_path(folder: Path, filename: str) -> Path:
    """同目录重名时追加 (1)(2)…"""
    candidate = folder / filename
    if not candidate.exists():
        return candidate
    stem, dot, ext = filename.rpartition(".")
    if not dot:
        stem, ext = filename, ""
    counter = 1
    while True:
        name = f"{stem}({counter}).{ext}" if dot else f"{stem}({counter})"
        candidate = folder / name
        if not candidate.exists():
            return candidate
        counter += 1


def download_image(
    url: str,
    folder: str | Path,
    filename: str,
    cookie: str = "",
    alt_url: str = "",
    on_bytes: Callable[[int, int], None] | None = None,
) -> Path:
    """下载单张原图。

    先写 ``.part`` 临时文件再原子改名，避免中断留下半张图。
    主 URL 失败时（典型是 HDR 图的纯 id 形态 404）自动换 ``alt_url`` 再试一次。

    Args:
        url: 原图 URL。
        folder: 目标目录。
        filename: 期望文件名。
        cookie: 可选 Cookie。
        alt_url: 兜底原图 URL。
        on_bytes: 可选，``(已接收字节, 总字节或0)`` 进度回调。

    Returns:
        实际落盘路径。

    Raises:
        FetchError: 下载或写入失败。
    """
    target_dir = Path(folder)
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FetchError(f"无法创建保存目录：{exc}") from exc

    try:
        data = fetch_bytes(url, cookie, on_bytes=on_bytes)
    except FetchError as exc:
        if not alt_url or alt_url == url:
            raise
        logger.info("主地址失败改用兜底地址：%s (%s)", alt_url, exc)
        data = fetch_bytes(alt_url, cookie, on_bytes=on_bytes)

    target = _unique_path(target_dir, filename)
    temp = target.with_suffix(target.suffix + ".part")
    try:
        with open(temp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except OSError as exc:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
        raise FetchError(describe_error(exc)) from exc

    return target


# ---------------------------------------------------------------------------
# 批量任务
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DownloadTask:
    """一张图片的下载任务。"""

    url: str
    filename: str
    alt_url: str = ""


def _as_task(raw: Any) -> DownloadTask:
    """把 (url, filename) / (url, filename, alt_url) 统一成 DownloadTask。"""
    if isinstance(raw, DownloadTask):
        return raw
    if isinstance(raw, (list, tuple)):
        if len(raw) >= 3:
            return DownloadTask(str(raw[0]), str(raw[1]), str(raw[2]))
        if len(raw) == 2:
            return DownloadTask(str(raw[0]), str(raw[1]))
    raise ValueError(f"无法识别的下载任务：{raw!r}")


class ThumbnailLoader:
    """并发抓缩略图（≤3 线程），每成功一张回调一次。"""

    def __init__(
        self,
        entries: Sequence[parser.ImageEntry],
        cookie: str = "",
        on_thumb: Callable[[int, str], None] | None = None,
        max_workers: int = MAX_WORKERS,
    ) -> None:
        self._entries = list(entries)
        self._cookie = cookie or ""
        self._on_thumb = on_thumb
        self._max_workers = max(1, min(max_workers, MAX_WORKERS))
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        """停止后续回调（已发出的请求不强制中断）。"""
        self._cancelled.set()

    def run(self) -> None:
        """执行抓取。建议放在后台线程里调用。"""
        if not self._entries:
            return
        workers = max(1, min(self._max_workers, len(self._entries)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="thumb") as pool:
            futures = {
                pool.submit(self._load_one, entry): entry for entry in self._entries
            }
            for future in as_completed(futures):
                if self._cancelled.is_set():
                    break
                entry = futures[future]
                try:
                    data_uri = future.result()
                except Exception as exc:  # pragma: no cover - 兜底防崩
                    logger.warning("缩略图任务异常 %s: %s", entry.file_id, exc)
                    data_uri = ""
                if self._cancelled.is_set():
                    break
                if self._on_thumb is not None:
                    try:
                        self._on_thumb(entry.index, data_uri)
                    except Exception as exc:  # pragma: no cover
                        logger.warning("缩略图回调异常: %s", exc)

    def _load_one(self, entry: parser.ImageEntry) -> str:
        data_uri = fetch_thumbnail_data_uri(
            entry.token or entry.file_id, self._cookie, alt_token=entry.file_id
        )
        if data_uri:
            return data_uri
        return fetch_thumbnail_fallback_data_uri(entry.fallback_thumb_url, self._cookie)


class ImageDownloader:
    """并发下载原图（≤3 线程），逐张回调进度与结果。"""

    def __init__(
        self,
        tasks: Sequence[DownloadTask | tuple],
        folder: str | Path,
        cookie: str = "",
        on_progress: Callable[[int, int, str], None] | None = None,
        on_item: Callable[[bool, str, str], None] | None = None,
        max_workers: int = MAX_WORKERS,
        on_bytes: Callable[[int, int, str], None] | None = None,
    ) -> None:
        """
        Args:
            tasks: [(原图 URL, 文件名[, 兜底 URL])] 列表。
            folder: 保存目录。
            cookie: 可选 Cookie。
            on_progress: (已完成数, 总数, 当前文件名) 回调。
            on_item: (是否成功, 文件名, 错误文案) 回调。
            max_workers: 并发数，硬上限 3。
            on_bytes: (当前张已接收字节, 当前张总字节或0, 文件名) 回调，
                用于单张大图时的细粒度进度。
        """
        self._tasks = [_as_task(task) for task in tasks]
        self._folder = Path(folder)
        self._cookie = cookie or ""
        self._on_progress = on_progress
        self._on_item = on_item
        self._on_bytes = on_bytes
        self._max_workers = max(1, min(max_workers, MAX_WORKERS))
        self._cancelled = threading.Event()
        self.success = 0
        self.failures: list[dict[str, str]] = []

    def cancel(self) -> None:
        """请求取消（已开始的单张会跑完）。"""
        self._cancelled.set()

    @property
    def total(self) -> int:
        """总张数。"""
        return len(self._tasks)

    def _make_byte_callback(self, filename: str) -> Callable[[int, int], None]:
        """把 (已接收, 总字节) 绑定到具体文件名，并吞掉回调异常。"""

        def _cb(received: int, expected: int) -> None:
            try:
                self._on_bytes(received, expected, filename)  # type: ignore[misc]
            except Exception as exc:  # pragma: no cover - 回调异常不影响下载
                logger.warning("字节进度回调异常: %s", exc)

        return _cb

    def run(self) -> tuple[int, list[dict[str, str]]]:
        """执行下载。

        Returns:
            (成功张数, 失败列表 [{'name': 文件名, 'error': 原因}])。
        """
        total = len(self._tasks)
        if total == 0:
            return 0, []

        workers = max(1, min(self._max_workers, total))
        done = 0
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="download"
        ) as pool:
            futures = {}
            for task in self._tasks:
                byte_cb = None
                if self._on_bytes is not None:
                    byte_cb = self._make_byte_callback(task.filename)
                futures[
                    pool.submit(
                        download_image,
                        task.url,
                        self._folder,
                        task.filename,
                        self._cookie,
                        task.alt_url,
                        byte_cb,
                    )
                ] = task.filename

            for future in as_completed(futures):
                filename = futures[future]
                if self._cancelled.is_set():
                    self.failures.append({"name": filename, "error": "已取消"})
                    continue

                done += 1
                try:
                    future.result()
                except FetchError as exc:
                    self.failures.append({"name": filename, "error": str(exc)})
                    ok = False
                    message = str(exc)
                except Exception as exc:  # pragma: no cover - 兜底防崩
                    message = describe_error(exc)
                    self.failures.append({"name": filename, "error": message})
                    ok = False
                else:
                    self.success += 1
                    ok = True
                    message = ""

                if self._on_item is not None:
                    try:
                        self._on_item(ok, filename, message)
                    except Exception as exc:  # pragma: no cover
                        logger.warning("下载回调异常: %s", exc)

                if self._on_progress is not None:
                    try:
                        self._on_progress(done, total, filename)
                    except Exception as exc:  # pragma: no cover
                        logger.warning("进度回调异常: %s", exc)

        return self.success, self.failures
