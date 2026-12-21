"""把某个窗口提到前台并只截该窗口区域，用来目视确认资源管理器里的文件图标。"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes as w
from pathlib import Path

from PIL import Image

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

EnumWindowsProc = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)


def _setup() -> None:
    user32.GetDC.argtypes = [w.HWND]
    user32.GetDC.restype = w.HDC
    user32.ReleaseDC.argtypes = [w.HWND, w.HDC]
    user32.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [w.HWND]
    user32.SetForegroundWindow.argtypes = [w.HWND]
    user32.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
    user32.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
    user32.SetWindowPos.argtypes = [
        w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT,
    ]
    gdi32.CreateCompatibleDC.argtypes = [w.HDC]
    gdi32.CreateCompatibleDC.restype = w.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [w.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = w.HBITMAP
    gdi32.SelectObject.argtypes = [w.HDC, w.HGDIOBJ]
    gdi32.SelectObject.restype = w.HGDIOBJ
    gdi32.BitBlt.argtypes = [
        w.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        w.HDC, ctypes.c_int, ctypes.c_int, w.DWORD,
    ]
    gdi32.BitBlt.restype = w.BOOL
    gdi32.GetDIBits.argtypes = [
        w.HDC, w.HBITMAP, w.UINT, w.UINT, ctypes.c_void_p, ctypes.c_void_p, w.UINT,
    ]
    gdi32.DeleteObject.argtypes = [w.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [w.HDC]


def find_explorer() -> int | None:
    hits: list[int] = []

    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        if cls.value in ("CabinetWClass", "ExploreWClass"):
            title = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title, 512)
            hits.append((hwnd, title.value))
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    for hwnd, title in hits:
        if "dist" in title.lower() or "xhs" in title.lower():
            return hwnd
    return hits[0][0] if hits else None


def capture(hwnd: int, out: Path) -> None:
    rect = w.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    x, y = rect.left, rect.top
    cw, ch = rect.right - rect.left, rect.bottom - rect.top

    hdc_screen = user32.GetDC(None)
    hdc = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, cw, ch)
    gdi32.SelectObject(hdc, hbmp)
    gdi32.BitBlt(hdc, 0, 0, cw, ch, hdc_screen, x, y, 0x00CC0020)

    class BMIH(ctypes.Structure):
        _fields_ = [
            ("biSize", w.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
            ("biPlanes", w.WORD), ("biBitCount", w.WORD), ("biCompression", w.DWORD),
            ("biSizeImage", w.DWORD), ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", w.DWORD),
            ("biClrImportant", w.DWORD),
        ]

    bmi = BMIH()
    bmi.biSize = ctypes.sizeof(BMIH)
    bmi.biWidth = cw
    bmi.biHeight = -ch
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    buf = ctypes.create_string_buffer(cw * ch * 4)
    gdi32.GetDIBits(hdc, hbmp, 0, ch, buf, ctypes.byref(bmi), 0)
    img = Image.frombuffer("RGBA", (cw, ch), buf, "raw", "BGRA", 0, 1).convert("RGB")
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)

    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc)
    user32.ReleaseDC(None, hdc_screen)
    print("saved", out, img.size)


def main() -> int:
    _setup()
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "build/_shots/explorer.png")
    hwnd = find_explorer()
    if not hwnd:
        print("没找到资源管理器窗口")
        return 1
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetWindowPos(hwnd, w.HWND(-1), 80, 60, 1100, 720, 0x0040)  # HWND_TOPMOST 定位
    user32.SetWindowPos(hwnd, w.HWND(-2), 80, 60, 1100, 720, 0x0002)  # HWND_NOTOPMOST
    user32.SetForegroundWindow(hwnd)
    time.sleep(1.0)
    capture(hwnd, out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
