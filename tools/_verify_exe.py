"""启动打包好的 exe 并截图，确认真窗口、非白屏。

用法：python tools/_verify_exe.py
产物：build/_shots/03-exe.png
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXE = ROOT / "dist" / "小红书原图下载器.exe"
SHOTS = ROOT / "build" / "_shots"
TITLE = "小红书原图下载器"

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


def capture(hwnd: int, out: Path) -> None:
    from PIL import ImageGrab

    user32.ShowWindow(hwnd, 9)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.7)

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
    out.parent.mkdir(parents=True, exist_ok=True)
    shot.crop(box).save(out)
    print(f"shot -> {out} {box}")


def main() -> int:
    if not EXE.is_file():
        print(f"exe 不存在：{EXE}")
        return 1
    print(f"exe = {EXE.stat().st_size} bytes")

    proc = subprocess.Popen([str(EXE)], cwd=str(EXE.parent))
    hwnd = None
    deadline = time.time() + 60
    while time.time() < deadline:
        hwnd = find_window(TITLE)
        if hwnd:
            break
        if proc.poll() is not None:
            print("进程已退出，启动失败")
            return 1
        time.sleep(0.5)

    if not hwnd:
        print("超时未找到窗口")
        proc.kill()
        return 1

    print("窗口已出现，等待 WebView2 渲染…")
    time.sleep(6.0)
    capture(hwnd, SHOTS / "03-exe.png")

    subprocess.run(
        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
        capture_output=True,
        encoding="gbk",
        errors="replace",
    )
    time.sleep(1.0)
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq 小红书原图下载器.exe"],
        capture_output=True,
        text=True,
        encoding="gbk",
        errors="replace",
    )
    residual = out.stdout.count("小红书原图下载器.exe")
    print(f"残留进程数 = {residual}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
