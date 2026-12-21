"""界面验证：模拟 4 张并发下载，抓三个关键状态并读取进度文案。

单进程：webview.start(func, window) 会在 GUI 起来后把 func 放到后台线程跑，
这样既能 evaluate_js 驱动前端，也能截屏。

用法：python tools/_verify_progress.py
产物：build/_shots/p1-multi-busy.png / p2-last-done.png / p3-finished.png
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHOTS = ROOT / "build" / "_shots"
HARNESS = ROOT / "_harness.html"
TITLE = "UI-HARNESS"

user32 = ctypes.windll.user32


def find_window(title: str) -> int | None:
    found: list[int] = []
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if title in buf.value:
                found.append(hwnd)
                return False
        return True

    user32.EnumWindows(proc(_cb), 0)
    return found[0] if found else None


def capture(name: str) -> None:
    from PIL import ImageGrab

    hwnd = find_window(TITLE)
    if not hwnd:
        print("截图失败：没找到窗口")
        return
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    shot = ImageGrab.grab()
    sx = shot.width / user32.GetSystemMetrics(0)
    sy = shot.height / user32.GetSystemMetrics(1)
    box = (
        max(0, int(rect.left * sx)),
        max(0, int(rect.top * sy)),
        min(shot.width, int(rect.right * sx)),
        min(shot.height, int(rect.bottom * sy)),
    )
    SHOTS.mkdir(parents=True, exist_ok=True)
    shot.crop(box).save(SHOTS / name)
    print(f"shot -> {name}")


def driver(window) -> None:
    try:
        _drive(window)
    except Exception as exc:  # 出错也要关窗，否则进程挂住
        print("driver 异常:", exc, flush=True)
    finally:
        try:
            window.destroy()
        except Exception:
            pass


def _drive(window) -> None:
    time.sleep(2.6)  # 等页面加载 + 解析渲染 + 全选

    window.evaluate_js("__demo.start()")
    time.sleep(0.3)
    for _ in range(10):
        window.evaluate_js("__demo.step()")
        time.sleep(0.28)

    print("① 多张下载中：", window.evaluate_js("__demo.readout()"))
    capture("p1-multi-busy.png")

    window.evaluate_js("__demo.finishOne()")
    time.sleep(0.2)
    window.evaluate_js("__demo.finishOne()")
    time.sleep(0.2)
    window.evaluate_js("__demo.finishOne()")
    time.sleep(0.2)
    print("② 第 3 张完成：", window.evaluate_js("__demo.readout()"))

    # 关键点：最后一张完成（旧版就卡在这里显示 3 / 4）
    window.evaluate_js("__demo.finishOne()")
    time.sleep(0.6)
    print("③ 最后一张完成：", window.evaluate_js("__demo.readout()"))
    print("   进度条宽度：", window.evaluate_js(
        "document.getElementById('progressBar').style.width"
    ))
    capture("p2-last-done.png")

    window.evaluate_js("__demo.finish()")
    time.sleep(0.9)
    print("④ 全部结束：", window.evaluate_js("__demo.readout()"))
    print("   状态行：", window.evaluate_js(
        "document.getElementById('status').textContent"
    ))
    capture("p3-finished.png")


def main() -> int:
    import webview

    webview.create_window(TITLE, str(HARNESS), width=1000, height=820)
    # pywebview 的 start(func) 会在 GUI 线程外跑 func，用 windows[0] 拿窗口
    webview.start(
        lambda: driver(webview.windows[0]),
        gui="edgechromium",
        private_mode=False,
        storage_path=str(ROOT / "build" / "_harness_profile"),
        http_server=True,
        debug=False,
    )
    print("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
