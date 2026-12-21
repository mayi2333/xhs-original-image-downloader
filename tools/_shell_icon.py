"""向 Windows Shell 询问某个文件实际显示的图标，并渲染成 PNG。

用途：区分「exe 里图标没换」和「资源管理器缓存没刷」这两种情况。
Shell 走的是图标缓存，所以这里拿到的就是用户在资源管理器里看到的那一张。
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes as w
from pathlib import Path

from PIL import Image

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
ole32 = ctypes.WinDLL("ole32", use_last_error=True)


# 必须显式声明签名：这些函数返回/接收 64 位句柄，不声明会被截断成 int 后溢出
user32.GetDC.argtypes = [w.HWND]
user32.GetDC.restype = w.HDC
user32.ReleaseDC.argtypes = [w.HWND, w.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.DrawIconEx.argtypes = [
    w.HDC, ctypes.c_int, ctypes.c_int, w.HICON, ctypes.c_int, ctypes.c_int,
    w.UINT, w.HBRUSH, w.UINT,
]
user32.DrawIconEx.restype = w.BOOL
user32.FillRect.argtypes = [w.HDC, ctypes.POINTER(w.RECT), w.HBRUSH]
user32.FillRect.restype = ctypes.c_int
user32.DestroyIcon.argtypes = [w.HICON]
user32.DestroyIcon.restype = w.BOOL

gdi32.CreateCompatibleDC.argtypes = [w.HDC]
gdi32.CreateCompatibleDC.restype = w.HDC
gdi32.CreateDIBSection.argtypes = [
    w.HDC, ctypes.c_void_p, w.UINT, ctypes.POINTER(ctypes.c_void_p), w.HANDLE, w.DWORD,
]
gdi32.CreateDIBSection.restype = w.HBITMAP
gdi32.SelectObject.argtypes = [w.HDC, w.HGDIOBJ]
gdi32.SelectObject.restype = w.HGDIOBJ
gdi32.DeleteObject.argtypes = [w.HGDIOBJ]
gdi32.DeleteObject.restype = w.BOOL
gdi32.DeleteDC.argtypes = [w.HDC]
gdi32.DeleteDC.restype = w.BOOL
gdi32.CreateSolidBrush.argtypes = [w.COLORREF]
gdi32.CreateSolidBrush.restype = w.HBRUSH

shell32.SHGetFileInfoW.argtypes = [
    w.LPCWSTR, w.DWORD, ctypes.c_void_p, w.UINT, w.UINT,
]
shell32.SHGetFileInfoW.restype = ctypes.c_void_p
shell32.SHGetImageList.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
shell32.SHGetImageList.restype = ctypes.c_long


class SHFILEINFOW(ctypes.Structure):
    _fields_ = [
        ("hIcon", w.HICON),
        ("iIcon", ctypes.c_int),
        ("dwAttributes", w.DWORD),
        ("szDisplayName", w.WCHAR * 260),
        ("szTypeName", w.WCHAR * 80),
    ]


def hicon_to_image(hicon: int, size: int = 256) -> Image.Image:
    """把 HICON 画到 32 位 DIB 上再读回像素。"""
    hdc_screen = user32.GetDC(None)
    hdc = gdi32.CreateCompatibleDC(hdc_screen)

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", w.DWORD),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", w.WORD),
            ("biBitCount", w.WORD),
            ("biCompression", w.DWORD),
            ("biSizeImage", w.DWORD),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", w.DWORD),
            ("biClrImportant", w.DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", w.DWORD * 3)]

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = size
    bmi.bmiHeader.biHeight = -size  # 负值 = 自上而下
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0  # BI_RGB

    bits = ctypes.c_void_p()
    gdi32.CreateDIBSection.restype = w.HBITMAP
    hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    old = gdi32.SelectObject(hdc, hbmp)

    # 先铺白底，避免透明区变成黑色干扰判断
    rect = w.RECT(0, 0, size, size)
    brush = gdi32.CreateSolidBrush(0x00FFFFFF)
    user32.FillRect(hdc, ctypes.byref(rect), brush)
    gdi32.DeleteObject(brush)

    user32.DrawIconEx(hdc, 0, 0, hicon, size, size, 0, None, 0x0003)  # DI_NORMAL

    buf = ctypes.string_at(bits, size * size * 4)
    img = Image.frombuffer("RGBA", (size, size), buf, "raw", "BGRA", 0, 1).convert("RGB")

    gdi32.SelectObject(hdc, old)
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc)
    user32.ReleaseDC(None, hdc_screen)
    return img


def shell_icon_32(path: str) -> Image.Image | None:
    """SHGetFileInfo 的 32x32 大图标——资源管理器列表/图标视图用的就是这个。"""
    info = SHFILEINFOW()
    SHGFI_ICON = 0x000000100
    SHGFI_LARGEICON = 0x000000000
    got = shell32.SHGetFileInfoW(
        path, 0, ctypes.byref(info), ctypes.sizeof(info), SHGFI_ICON | SHGFI_LARGEICON
    )
    if not got or not info.hIcon:
        return None
    img = hicon_to_image(info.hIcon, 32)
    user32.DestroyIcon(info.hIcon)
    return img


def shell_icon_jumbo(path: str) -> Image.Image | None:
    """SHIL_JUMBO 的 256x256 图标（超大图标视图）。"""
    iid = ctypes.create_string_buffer(16)
    ole32.CLSIDFromString  # noqa: B018  仅确保 shell32 已加载
    # IID_IImageList {46EB5926-582E-4017-9FDF-E8998DAA0950}
    ole32.IIDFromString(
        ctypes.c_wchar_p("{46EB5926-582E-4017-9FDF-E8998DAA0950}"), iid
    )

    class SHFILEINFOW2(ctypes.Structure):
        _fields_ = [
            ("hIcon", w.HICON),
            ("iIcon", ctypes.c_int),
            ("dwAttributes", w.DWORD),
            ("szDisplayName", w.WCHAR * 260),
            ("szTypeName", w.WCHAR * 80),
        ]

    info = SHFILEINFOW2()
    SHGFI_SYSICONINDEX = 0x000004000
    got = shell32.SHGetFileInfoW(
        path, 0, ctypes.byref(info), ctypes.sizeof(info), SHGFI_SYSICONINDEX
    )
    if not got:
        return None

    SHIL_JUMBO = 0x4
    piml = ctypes.c_void_p()
    hres = shell32.SHGetImageList(SHIL_JUMBO, ctypes.byref(iid), ctypes.byref(piml))
    if hres != 0 or not piml:
        return None

    # IImageList::GetIcon 的虚表位置 = 16（IUnknown 3 + 12 个方法之后大约在此）
    vtable = ctypes.cast(piml, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    GetHICON = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(w.HICON)
    )(vtable[20])
    hicon = w.HICON()
    if GetHICON(piml, info.iIcon, ctypes.byref(hicon)) != 0 or not hicon.value:
        return None
    img = hicon_to_image(hicon.value, 256)
    user32.DestroyIcon(hicon)
    return img


def main() -> int:
    path = sys.argv[1] if len(sys.argv) > 1 else r"dist\小红书原图下载器.exe"
    full = str(Path(path).resolve())
    if not Path(full).is_file():
        print("找不到文件:", full)
        return 1

    print("查询:", full)
    out_dir = Path("build/_shots")
    out_dir.mkdir(parents=True, exist_ok=True)

    img32 = shell_icon_32(full)
    if img32:
        img32.resize((256, 256), Image.NEAREST).save(out_dir / "shell_32.png")
        colors = img32.getcolors(maxcolors=100000) or []
        colors.sort(reverse=True)
        print("  32x32 主色:", [(c, rgb) for c, rgb in colors[:4]])
    else:
        print("  SHGetFileInfo 拿不到 32x32 图标")

    imgj = shell_icon_jumbo(full)
    if imgj:
        imgj.save(out_dir / "shell_256.png")
        print("  已保存 shell_256.png")
    else:
        print("  SHIL_JUMBO 拿不到 256 图标（部分系统不支持，忽略）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
