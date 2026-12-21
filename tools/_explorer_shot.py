"""新开一个独立的资源管理器窗口（避免 Win11 标签页干扰），切到大图标视图并截图。"""

from __future__ import annotations

import ctypes
import subprocess
import sys
import time
from ctypes import wintypes as w
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _shot_win as sw  # noqa: E402

user32 = ctypes.windll.user32
user32.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
user32.SendMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
user32.SetForegroundWindow.argtypes = [w.HWND]
user32.SetWindowPos.argtypes = [
    w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT,
]

EnumProc = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)


def find_by_title(needle: str) -> int | None:
    hits: list[tuple[int, str]] = []

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            c = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, c, 256)
            if c.value in ("CabinetWClass", "ExploreWClass"):
                t = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, t, 512)
                hits.append((hwnd, t.value))
        return True

    user32.EnumWindows(EnumProc(cb), 0)
    for hwnd, title in hits:
        if needle.lower() in title.lower():
            return hwnd
    return hits[0][0] if hits else None


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else r"dist"
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "build/_shots/explorer_new.png")
    folder = str(Path(target).resolve())

    before = find_by_title("__none__")
    subprocess.Popen(["explorer.exe", "/n,", folder])
    time.sleep(3.0)

    hwnd = find_by_title("dist")
    if not hwnd:
        print("没找到窗口")
        return 1
    user32.ShowWindow(hwnd, 9)
    user32.SetWindowPos(hwnd, w.HWND(-1), 60, 40, 1120, 760, 0x0040)
    user32.SetWindowPos(hwnd, w.HWND(-2), 60, 40, 1120, 760, 0x0002)
    user32.SetForegroundWindow(hwnd)
    time.sleep(1.2)

    # 切到大图标视图：查看菜单 → 大图标 的等价快捷键在 Win11 上不稳定，
    # 这里直接发 WM_COMMAND 给图标视图（0x7029 = 大图标）
    WM_COMMAND = 0x0111
    for cmd, name in ((0x7029, "大图标"),):
        user32.SendMessageW(hwnd, WM_COMMAND, cmd, 0)
        time.sleep(0.8)
        print("sent", name)

    user32.SetForegroundWindow(hwnd)
    time.sleep(0.8)
    sw.capture(hwnd, out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
