"""程序入口。

    python main.py

打包后（PyInstaller --onefile）资源在 ``sys._MEIPASS`` 下，用 ``resource_path`` 统一处理。
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import threading
import traceback
from pathlib import Path
from typing import Any

APP_NAME = "小红书原图下载器"
APP_SLUG = "XhsImageDownloader"

logger = logging.getLogger("xhs")


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------


def resource_path(*parts: str) -> str:
    """返回随程序分发的只读资源路径（兼容 PyInstaller onefile）。"""
    bundled = getattr(sys, "_MEIPASS", None)
    base = Path(bundled) if bundled else Path(__file__).resolve().parent
    return str(base.joinpath(*parts))


def user_data_dir() -> str:
    """返回可写的用户数据目录（同时也是 WebView2 的 storage_path）。

    优先 ``%APPDATA%/XhsImageDownloader``；不可写时回落到 exe 同级 ``userdata``。
    """
    candidates: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / APP_SLUG)
    candidates.append(Path.home() / f".{APP_SLUG.lower()}")
    candidates.append(Path(sys.executable).resolve().parent / "userdata")

    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return str(candidate)
        except OSError:
            continue

    return str(candidates[0])


# ---------------------------------------------------------------------------
# 日志 / 异常兜底
# ---------------------------------------------------------------------------


def setup_logging() -> None:
    """日志只写文件（--noconsole 下没有 stderr）。"""
    try:
        log_dir = Path(user_data_dir()) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_dir / "app.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        root.addHandler(handler)
    except Exception:
        # 日志都写不了也不能影响启动
        logging.basicConfig(level=logging.INFO)


def install_excepthooks() -> None:
    """把未捕获异常写进日志，避免静默闪退。"""

    def _hook(exc_type, exc_value, exc_tb):
        logger.error(
            "未捕获异常:\n%s",
            "".join(traceback.format_exception(exc_type, exc_value, exc_tb)),
        )

    def _thread_hook(args):
        logger.error(
            "线程未捕获异常 (%s):\n%s",
            getattr(args.thread, "name", "?"),
            "".join(
                traceback.format_exception(
                    args.exc_type, args.exc_value, args.exc_traceback
                )
            ),
        )

    sys.excepthook = _hook
    threading.excepthook = _thread_hook


def fatal_box(message: str) -> None:
    """启动阶段致命错误：尽量弹个原生对话框（没有 GUI 就只写日志）。"""
    logger.error("致命错误: %s", message)
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(  # type: ignore[attr-defined]
            None, message, APP_NAME, 0x10
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def main() -> int:
    """创建主窗口并进入 pywebview 事件循环。"""
    setup_logging()
    install_excepthooks()

    import api as api_module
    import webview

    index_html = resource_path("ui", "index.html")
    if not Path(index_html).is_file():
        fatal_box(f"界面文件缺失，无法启动：{index_html}")
        return 1

    storage = user_data_dir()
    logger.info("启动 %s；storage_path=%s", APP_NAME, storage)

    api_obj = api_module.XhsApi()
    try:
        window = webview.create_window(
            APP_NAME,
            index_html,
            js_api=api_obj,
            width=1000,
            height=820,
            min_size=(880, 680),
            text_select=True,
        )
    except Exception as exc:
        fatal_box(f"创建主窗口失败：{exc}")
        return 1

    api_obj._attach(window)
    logger.info("主窗口已创建，界面路径: %s", index_html)

    started = False
    # 图标：Windows(WebView2) 后端只认 .ico，传 png 会在 .NET 线程抛
    # ArgumentException("picture 必须是可用作 Icon 的图片") 并直接崩进程。
    # 打包后在 _MEIPASS/assets 下；缺失就跳过（不能让图标拖垮启动）。
    start_kwargs: dict[str, Any] = {
        "private_mode": False,
        "storage_path": storage,
        "http_server": True,
        "debug": False,
    }
    icon_path = resource_path("assets", "app.ico")
    if Path(icon_path).is_file() and icon_path.lower().endswith(".ico"):
        start_kwargs["icon"] = icon_path

    try:
        # 强制 EdgeChromium(WebView2)：本地页面用了现代 CSS/ES，IE 内核跑不起来
        webview.start(gui="edgechromium", **start_kwargs)
        started = True
    except Exception as exc:
        logger.exception("以 edgechromium 启动失败，尝试自动选择 GUI：%s", exc)
        try:
            webview.start(**start_kwargs)
            started = True
        except Exception as exc2:
            logger.exception("pywebview 启动彻底失败: %s", exc2)
            fatal_box(
                "启动失败：未能初始化 WebView2 内核。\n"
                "请先安装 Microsoft Edge WebView2 Runtime 后重试。\n\n"
                f"错误信息：{exc2}"
            )
            return 1

    logger.info("主循环结束（started=%s）", started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
