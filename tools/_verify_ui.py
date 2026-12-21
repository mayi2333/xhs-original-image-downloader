"""界面冒烟验证：用假 bridge 驱动真实前端逻辑，并截图两个关键状态。

用法：python tools/_verify_ui.py
产物：build/_shots/01-grid.png、02-single-progress.png
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHOTS = ROOT / "build" / "_shots"
TITLE = "UI-HARNESS"

user32 = ctypes.windll.user32


def run_child() -> None:
    """子进程：只负责把 harness 页面显示出来。"""
    import webview

    webview.create_window(
        TITLE,
        str(ROOT / "_harness.html"),
        width=1000,
        height=820,
        min_size=(880, 680),
    )
    webview.start(
        gui="edgechromium",
        private_mode=False,
        storage_path=str(ROOT / "build" / "_harness_profile"),
        http_server=True,
        debug=False,
    )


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


def capture(hwnd: int, out: Path) -> None:
    from PIL import ImageGrab

    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.7)

    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))

    shot = ImageGrab.grab()
    scale_x = shot.width / user32.GetSystemMetrics(0)
    scale_y = shot.height / user32.GetSystemMetrics(1)
    box = (
        max(0, int(rect.left * scale_x)),
        max(0, int(rect.top * scale_y)),
        min(shot.width, int(rect.right * scale_x)),
        min(shot.height, int(rect.bottom * scale_y)),
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    shot.crop(box).save(out)
    print(f"shot -> {out} {box}")


def main() -> int:
    child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--child"])

    hwnd = None
    deadline = time.time() + 40
    while time.time() < deadline:
        hwnd = find_window(TITLE)
        if hwnd:
            break
        time.sleep(0.5)

    if not hwnd:
        print("未找到窗口，子进程是否报错？")
        child.terminate()
        return 1

    print("窗口已出现，等待解析渲染…")
    time.sleep(3.2)
    capture(hwnd, SHOTS / "01-grid.png")

    # 5.0s 开始模拟单张大图下载，6.2s 给到 3.8/4.8MB
    time.sleep(3.4)
    capture(hwnd, SHOTS / "02-single-progress.png")

    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
    print("done")
    return 0


if __name__ == "__main__":
    if "--child" in sys.argv:
        run_child()
    else:
        raise SystemExit(main())
