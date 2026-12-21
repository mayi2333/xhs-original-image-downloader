"""纯逻辑解析层（无 Qt / 无 webview / 无网络依赖，可直接 import 做单元测试）。

职责：
    1. 从分享文案里归一化出可加载的笔记 URL，并提取 note_id；
    2. 从笔记页 ``window.__INITIAL_STATE__`` 的 JSON 中提取标题与全部图片 file_id；
    3. 拼接原图 / 缩略图 URL；
    4. 清洗 Windows 文件名。

所有对外函数均为纯函数：相同输入必得相同输出，不读磁盘、不发请求、不依赖全局状态。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence
from urllib.parse import unquote

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 原图 URL：与用户手工提取的口径完全一致。
ORIGINAL_URL_TEMPLATE = "https://ci.xiaohongshu.com/{file_id}?imageView2/2/format/png"
# 缩略图 URL：同一 file_id 加缩放参数。
THUMB_URL_TEMPLATE = "https://ci.xiaohongshu.com/{file_id}?imageView2/2/w/{width}/format/jpg"
THUMB_WIDTH = 400

# 文件名标题上限（中文按字符计）。
TITLE_MAX_LEN = 50

# Windows 非法文件名字符。
INVALID_FILENAME_CHARS = '\\/:*?"<>|'

# 短链域名，直接丢给采集窗口让它自己 302。
SHORT_LINK_HOSTS = ("xhslink.com", "xhslink.cn", "xhslink.net")

# 笔记页地址模板（纯 note_id 输入时补全用）。
EXPLORE_URL_TEMPLATE = "https://www.xiaohongshu.com/explore/{note_id}"

# CDN 直链里只有这些目录是真正的「场景前缀」，拼原图时必须保留；
# 其余目录（日期 / hash / 短随机串）都是 CDN 路径噪音，一律丢掉——
# 用「像不像 hash」去猜必然会漏掉 ``abcdefg`` 这类短目录名。
SCENE_PREFIXES = frozenset({"notes_pre_post", "spectrum", "notes_uhdr"})

# ---------------------------------------------------------------------------
# 正则
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"https?://[^\s<>\"'，。；、）】\]]+", re.IGNORECASE)

_BARE_HOST_RE = re.compile(
    r"(?:[a-z0-9-]+\.)*(?:xiaohongshu\.com|xhslink\.com|xhslink\.cn|xhslink\.net)"
    r"[^\s<>\"'，。；、）】\]]*",
    re.IGNORECASE,
)

# 笔记页路径形如 /explore/<id> 或 /discovery/item/<id>
_NOTE_ID_PATH_RE = re.compile(
    r"/(?:explore|discovery/item|item|note)/([0-9a-zA-Z]{24})"
)

# 任意 24 位 id 片段（兜底用）
_ANY_NOTE_ID_RE = re.compile(r"(?<![0-9a-zA-Z])([0-9a-fA-F]{24})(?![0-9a-zA-Z])")

# 整段输入就是一个 24 位 id（严格 hex，避免把夹带中文/乱码的文本误判成 id）
_BARE_NOTE_ID_RE = re.compile(r"^[0-9a-fA-F]{24}$")

_QUERY_NOTE_ID_RE = re.compile(r"[?&]note_?id=([0-9a-zA-Z]{24})", re.IGNORECASE)

# file_id 形如 1040g2sg31xxxxxxxxxxxxx，允许更宽松的长度。
_FILE_ID_RE = re.compile(r"^[0-9a-zA-Z]{16,}$")
# 部分图片（如 HDR）的 fileId 带场景前缀，形如 notes_pre_post/1040g3k0325...
_FILE_TOKEN_RE = re.compile(r"^(?:[a-z][a-z0-9_]{2,30}/)?[0-9a-zA-Z]{16,}$")

_IMAGE_EXTENSIONS = ("png", "jpg", "jpeg", "webp", "gif", "heic", "bmp")

# imageList 可能被改名的候选字段（保持 imageList 优先，兼容新旧结构）。
IMAGE_LIST_KEYS = ("imageList", "images", "image_list", "imgList", "imageListV2")
# 单张图片元素里 fileId 的候选字段名。
FILE_ID_KEYS = ("fileId", "file_id", "fileid", "fileID", "imageId", "picId")
# 单张图片元素里图片直链的候选字段名（用于反推 file_id / 缩略图兜底）。
IMAGE_URL_KEYS = (
    "urlDefault", "url", "urlPre", "urlMaster", "url2", "src", "fileUrl",
    "originUrl", "origin", "original",
)
# 图片元素里"多规格列表"的候选字段名（历史叫 infoList）。
IMAGE_INFO_LIST_KEYS = ("infoList", "images", "imageList", "urlList", "specs")

# 页面 HTML 里 SSR state 的赋值语句。
# 历史上只有 ``window.__INITIAL_STATE__=`` 一种写法；改名版可能去掉 window.
# 前缀（``globalThis.__INITIAL_STATE__`` / 裸 ``__INITIAL_STATE__``）。这里放宽
# 前缀，但用 lookbehind 拒绝 ``foo.__INITIAL_STATE__`` 这种无关对象的同名属性。
# 新版可能把同样的 SSR 数据挂到这些候选变量名上（按可能性排序，第一个仍是旧口径）。
_STATE_VAR_CANDIDATES = ("__INITIAL_STATE__", "__INITIALSTATE__", "__XHS_INITIAL_STATE__")
_VAR_ALT = "|".join(re.escape(name) for name in _STATE_VAR_CANDIDATES)
_STATE_ASSIGN_RE = re.compile(
    r"(?<![\w$.])(?:(?:window|globalThis|self)\s*\.\s*)?(?:" + _VAR_ALT + r")\s*=\s*"
)

# ``<script type="application/json">`` 注入形态：变量名出现在标签属性里而不是
# 赋值语句里。用于兜底扫描——只有赋值形态找不到时才启用，避免破坏旧行为。
_SCRIPT_TAG_RE = re.compile(
    r"<script\b(?P<attrs>[^>]*)>(?P<body>.*?)</script\s*>", re.IGNORECASE | re.DOTALL
)

# HTML 里 ``JSON.parse("...")`` 包裹的 SSR 数据。
_JSON_PARSE_RE = re.compile(r"JSON\.parse\s*\(\s*")

# JS 字面量 undefined → JSON 的 null（只替换裸 token，避免误伤字符串内容）
_UNDEFINED_RE = re.compile(r"(?<=[:,\[])\s*undefined(?=\s*[,}\]])")

# 页面里的"笔记不存在"提示文案（部分版本会写进 state）。
_NOT_FOUND_MARKERS = (
    "当前笔记暂时无法浏览",
    "笔记不存在",
    "你访问的页面不见了",
    "该内容无法查看",
    "暂时无法浏览",
)

# 登录墙文案
_LOGIN_MARKERS = (
    "请先登录",
    "登录后查看",
    "扫码登录",
)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImageEntry:
    """一张待下载的图片。

    ``file_id`` 为纯 id（用于展示/去重），``token`` 为拼 URL 用的完整标识——
    HDR 图的 token 带场景前缀（``notes_pre_post/1040g3k...``），纯 id 会 404，
    所以两者都要留着，下载时可互为兜底。
    """

    index: int
    file_id: str
    original_url: str
    thumb_url: str
    fallback_thumb_url: str = ""
    token: str = ""
    original_url_fallback: str = ""

    def as_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的字典（传给前端）。"""
        return {
            "index": self.index,
            "file_id": self.file_id,
            "thumb_url": self.thumb_url,
            "fallback_thumb_url": self.fallback_thumb_url,
        }


@dataclass(frozen=True)
class ParseResult:
    """解析结果。ok 为 True 时 images 至少有一张。"""

    ok: bool = False
    error: str = ""
    error_code: str = ""
    note_id: str = ""
    title: str = ""
    stem: str = ""
    images: tuple[ImageEntry, ...] = field(default_factory=tuple)
    skipped: int = 0
    is_video: bool = False
    notice: str = ""

    @property
    def count(self) -> int:
        """可下载图片数量。"""
        return len(self.images)

    def as_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的字典（API 返回值用）。"""
        return {
            "ok": self.ok,
            "error": self.error,
            "code": self.error_code,
            "note_id": self.note_id,
            "title": self.title,
            "stem": self.stem,
            "count": self.count,
            "skipped": self.skipped,
            "is_video": self.is_video,
            "notice": self.notice,
            "images": [image.as_dict() for image in self.images],
        }


# ---------------------------------------------------------------------------
# 链接处理
# ---------------------------------------------------------------------------


def _strip_trailing_punctuation(url: str) -> str:
    """去掉分享文案里粘在 URL 尾巴上的标点。"""
    return url.rstrip(",.，。;；:：!！?？、)]}）】》\"'")


def extract_url(text: str) -> str:
    """从任意文本（含分享文案）中抠出第一个小红书相关 URL。

    Args:
        text: 用户粘贴的原始文本。

    Returns:
        带 scheme 的 URL；抠不到则返回空字符串。
    """
    if not isinstance(text, str):
        return ""
    cleaned = text.strip()
    if not cleaned:
        return ""

    match = _URL_RE.search(cleaned)
    if match:
        return _strip_trailing_punctuation(match.group(0))

    # 用户可能只贴了 "xhslink.com/a/xxxx" 或 "www.xiaohongshu.com/explore/..."
    bare = _BARE_HOST_RE.search(cleaned)
    if bare:
        return "https://" + _strip_trailing_punctuation(bare.group(0)).lstrip("/")

    return ""


def normalize_url(text: str) -> str:
    """归一化用户输入：抠 URL、补 scheme、去除多余空白。

    Args:
        text: 用户粘贴的链接或分享文案。

    Returns:
        可交给浏览器加载的 URL；无效输入返回空字符串。
    """
    url = extract_url(text)
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url.lstrip("/")
    return url


def normalize_input(text: str) -> str:
    """归一化用户输入，额外接受「纯 note_id」。

    用户经常只复制到 24 位 note_id（没有域名）。``normalize_url`` 只认链接，
    这里在链接解析失败后再严格校验整段输入是否为 24 位十六进制 id，
    是则补成 ``https://www.xiaohongshu.com/explore/<id>`` 交给采集窗口。

    Args:
        text: 用户粘贴的链接、分享文案或纯 note_id。

    Returns:
        可交给浏览器加载的 URL；无效输入返回空字符串。
    """
    url = normalize_url(text)
    if url:
        return url
    if not isinstance(text, str):
        return ""
    candidate = text.strip()
    if _BARE_NOTE_ID_RE.match(candidate):
        return EXPLORE_URL_TEMPLATE.format(note_id=candidate)
    return ""


def host_of(url: str) -> str:
    """取 URL 的 host（小写），失败返回空字符串。"""
    if not isinstance(url, str) or not url:
        return ""
    without_scheme = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", url.strip())
    host = without_scheme.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    host = host.split("@")[-1].split(":")[0]
    return host.lower()


def is_short_link(url: str) -> bool:
    """判断是否为 xhslink 短链。"""
    host = host_of(url)
    return any(host == item or host.endswith("." + item) for item in SHORT_LINK_HOSTS)


def is_xhs_link(url: str) -> bool:
    """判断是否为小红书站内链接。"""
    host = host_of(url)
    return host.endswith("xiaohongshu.com") or is_short_link(url)


def extract_note_id(url: str) -> str:
    """从笔记 URL 中提取 24 位 note_id。

    Args:
        url: 笔记 URL（explore / discovery/item / item / note 均可）。

    Returns:
        note_id；取不到返回空字符串。
    """
    if not isinstance(url, str) or not url:
        return ""

    match = _NOTE_ID_PATH_RE.search(url)
    if match:
        return match.group(1)

    match = _QUERY_NOTE_ID_RE.search(url)
    if match:
        return match.group(1)

    # 兜底：路径里任何 24 位十六进制片段
    path = url.split("?", 1)[0]
    match = _ANY_NOTE_ID_RE.search(path)
    if match:
        return match.group(1)

    return ""


# ---------------------------------------------------------------------------
# URL 拼接
# ---------------------------------------------------------------------------


def build_original_url(file_id: str) -> str:
    """拼接原图 URL。

    Args:
        file_id: 图片标识；可带场景前缀（``notes_pre_post/1040g3k...``），会原样保留。

    Returns:
        原图 URL；file_id 为空时返回空字符串。
    """
    if not isinstance(file_id, str) or not file_id.strip():
        return ""
    return ORIGINAL_URL_TEMPLATE.format(file_id=file_id.strip())


def build_thumb_url(file_id: str, width: int = THUMB_WIDTH) -> str:
    """拼接缩略图 URL。

    Args:
        file_id: 图片标识。
        width: 缩放宽度，默认 400。

    Returns:
        缩略图 URL；file_id 为空时返回空字符串。
    """
    if not isinstance(file_id, str) or not file_id.strip():
        return ""
    safe_width = width if isinstance(width, int) and width > 0 else THUMB_WIDTH
    return THUMB_URL_TEMPLATE.format(file_id=file_id.strip(), width=safe_width)


# ---------------------------------------------------------------------------
# file_id 提取（三种来源都兼容）
# ---------------------------------------------------------------------------


def file_id_from_url(url: str) -> str:
    """从图片直链中反推纯 file_id（不含场景前缀）。

    支持形如::

        https://sns-webpic-qc.xhscdn.com/20240101/abcdefg/1040g2sg31xxxxxx!nd_dft_wlteh_webp_6
        https://sns-webpic-qc.xhscdn.com/20240101/hash/notes_pre_post/1040g3k0325xxxxxx!nd_dft_wlteh_jpg_3
        https://ci.xiaohongshu.com/1040g2sg31xxxxxx
        https://sns-img-hw.xhscdn.com/1040g2sg31xxxxxx.jpg

    Returns:
        纯 file_id；无法识别返回空字符串。
    """
    if not isinstance(url, str) or not url.strip():
        return ""

    without_query = url.strip().split("?", 1)[0].split("#", 1)[0]
    segment = without_query.rstrip("/").rsplit("/", 1)[-1]
    # 去掉 CDN 的样式后缀，例如 "!nd_dft_wlteh_webp_6"
    segment = segment.split("!", 1)[0]

    # 去掉扩展名
    if "." in segment:
        head, _, ext = segment.rpartition(".")
        if head and ext.lower() in _IMAGE_EXTENSIONS:
            segment = head

    return segment if _FILE_ID_RE.match(segment) else ""


def _split_token(value: str) -> tuple[str, str]:
    """把 token 拆成 (目录前缀, 纯 file_id)。无斜杠时前缀为空。

    Args:
        value: 形如 ``notes_pre_post/1040g3k...`` 或 ``1040g3k...`` 的 token。

    Returns:
        (前缀, 纯 id)；输入非法时返回 ("", "")。
    """
    if not isinstance(value, str) or not value.strip():
        return "", ""
    text = value.strip().split("!", 1)[0].strip().strip("/")
    if not text:
        return "", ""
    if "/" in text:
        prefix, _, pure = text.rpartition("/")
        return prefix, pure
    return "", text


def _with_scene_prefix(token: str) -> str:
    """按场景前缀白名单裁剪 token：不在白名单里的目录一律丢掉。

    Args:
        token: 可能带任意目录前缀的 token。

    Returns:
        前缀白名单命中时返回 ``前缀/纯id``，否则只返回纯 id。
    """
    prefix, pure = _split_token(token)
    if prefix and prefix in SCENE_PREFIXES:
        return f"{prefix}/{pure}"
    return pure


def _raw_token_from_url(url: str) -> str:
    """反推 token，但**不做**白名单过滤（保留观察到的目录前缀）。

    仅供内部做「主地址 / 兜底地址」两种拼法时使用：将来出现白名单外的
    新场景前缀时，主地址用纯 id、兜底地址仍带该前缀，一发 404 二发还能命中。

    Args:
        url: 图片直链。

    Returns:
        带或不带目录前缀的 token；无法识别返回空字符串。
    """
    if not isinstance(url, str) or not url.strip():
        return ""
    pure = file_id_from_url(url)
    if not pure:
        return ""

    without_query = url.strip().split("?", 1)[0].split("#", 1)[0]
    # 去掉 scheme + host，只看路径段，避免把 ``ci.xiaohongshu.com`` 当成目录前缀
    path = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/]*", "", without_query)
    segments = [part.split("!", 1)[0] for part in path.split("/") if part and part != "!"]
    if len(segments) >= 2:
        return f"{segments[-2]}/{pure}"
    return pure


def token_from_url(url: str) -> str:
    """从图片直链反推拼 URL 用的 token（仅保留白名单内的场景前缀）。

    只有目录段精确命中 ``SCENE_PREFIXES``（``notes_pre_post`` / ``spectrum`` /
    ``notes_uhdr``）时才把该目录保留为 token 前缀；日期、hash、短随机目录
    （如 ``20240101``、``abcdefg``）都是 CDN 路径噪音，一律丢弃。
    否则会拼出 ``https://ci.xiaohongshu.com/abcdefg/1040g...`` 这种必然 404 的地址。

    Args:
        url: 图片直链。

    Returns:
        带或不带前缀的 token；无法识别返回空字符串。
    """
    return _with_scene_prefix(_raw_token_from_url(url))


def pure_file_id(token: str) -> str:
    """去掉场景前缀，返回纯 file_id。"""
    if not isinstance(token, str) or not token.strip():
        return ""
    return token.strip().split("!", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def _first_string(item: Mapping[str, Any], keys: Sequence[str]) -> str:
    """按顺序取第一个非空字符串字段。"""
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _token_from_item(item: Any, *, whitelist: bool = True) -> str:
    """从 ``imageList`` 的单个元素中提取 token。

    兜底顺序（不同时期的小红书数据结构不一样）：
        1. ``fileId`` 字段（可能带 ``notes_pre_post/`` 这类场景前缀）；
        2. ``urlDefault`` / ``url`` / ``urlPre`` 直链反推；
        3. ``infoList[*].url`` 逐张反推；
        4. 嵌套的 ``image`` 字段。

    Args:
        item: imageList 的一个元素。
        whitelist: True 时按场景前缀白名单裁剪；False 时保留观察到的目录前缀，
            用于生成「另一种拼法」的兜底地址。

    Returns:
        token；全部失败返回空字符串。
    """
    if not isinstance(item, Mapping):
        return ""

    def _norm(token: str) -> str:
        return _with_scene_prefix(token) if whitelist else token

    # 1) fileId 优先（保留白名单内的场景前缀，否则 HDR 图会 404）
    direct = _first_string(item, FILE_ID_KEYS)
    if direct:
        direct = direct.split("!", 1)[0].strip().strip("/")
        if _FILE_TOKEN_RE.match(direct):
            return _norm(direct)
        recovered = _raw_token_from_url(direct)
        if recovered:
            return _norm(recovered)

    # 2) 直链反推（新版可能改用 urlMaster / src / fileUrl 等字段）
    for key in IMAGE_URL_KEYS:
        recovered = _raw_token_from_url(_first_string(item, (key,)))
        if recovered:
            return _norm(recovered)

    # 3) 多规格列表里逐张尝试（infoList 及候选字段名）
    for list_key in IMAGE_INFO_LIST_KEYS:
        info_list = item.get(list_key)
        if isinstance(info_list, (list, tuple)):
            for sub in info_list:
                if isinstance(sub, Mapping):
                    recovered = _raw_token_from_url(_first_string(sub, IMAGE_URL_KEYS))
                    if recovered:
                        return _norm(recovered)
                    # 子项也可能直接带 fileId
                    sub_file = _first_string(sub, FILE_ID_KEYS)
                    if sub_file and _FILE_TOKEN_RE.match(sub_file.split("!", 1)[0].strip().strip("/")):
                        return _norm(sub_file.split("!", 1)[0].strip().strip("/"))

    # 4) 最后再看一眼是否有嵌套的 image 字段
    nested = item.get("image")
    if isinstance(nested, Mapping):
        return _token_from_item(nested, whitelist=whitelist)

    return ""


def extract_file_id(item: Any) -> str:
    """从 ``imageList`` 的单个元素中提取图片标识（token，白名单过滤后）。

    Args:
        item: imageList 的一个元素。

    Returns:
        token；全部失败返回空字符串。
    """
    return _token_from_item(item, whitelist=True)


def _fallback_thumb(item: Mapping[str, Any]) -> str:
    """找到可直接访问的图片直链，作为缩略图兜底。"""
    for key in IMAGE_URL_KEYS:
        value = _first_string(item, (key,))
        if value.startswith(("http://", "https://", "//")):
            return ("https:" + value) if value.startswith("//") else value

    for list_key in IMAGE_INFO_LIST_KEYS:
        info_list = item.get(list_key)
        if isinstance(info_list, (list, tuple)):
            for sub in info_list:
                if isinstance(sub, Mapping):
                    value = _first_string(sub, IMAGE_URL_KEYS)
                    if value.startswith(("http://", "https://", "//")):
                        return ("https:" + value) if value.startswith("//") else value
    return ""


def _find_image_list(note: Mapping[str, Any]) -> list | tuple:
    """在 note 节点中定位图片列表，兼容字段名变化与浅层嵌套。"""
    if not isinstance(note, Mapping):
        return []
    # 1) 顶层候选字段：必须是**非空**列表才命中，空列表继续找下一个候选
    #    （P2 修复：改版后可能出现 imageList=[] 但真数据在 imageListV2 的情况）
    for key in IMAGE_LIST_KEYS:
        value = note.get(key)
        if isinstance(value, (list, tuple)) and value:
            return value
    # 2) 浅层嵌套：新版可能把图片塞进 image / imageGroup / noteCard 等包裹层
    for wrapper in ("image", "imageGroup", "noteCard", "note", "data"):
        inner = note.get(wrapper)
        if isinstance(inner, Mapping):
            for key in IMAGE_LIST_KEYS:
                value = inner.get(key)
                if isinstance(value, (list, tuple)) and value:
                    return value
    return []


def build_images(note: Mapping[str, Any]) -> tuple[list[ImageEntry], int]:
    """把 note 的 ``imageList`` 转成 ImageEntry 列表。

    Args:
        note: ``noteDetailMap[id].note`` 节点。

    Returns:
        (图片列表, 被跳过的条目数)。跳过的条目不会让整篇失败。
    """
    raw_list = _find_image_list(note)
    if not isinstance(raw_list, (list, tuple)) or not raw_list:
        return [], 0

    images: list[ImageEntry] = []
    seen: set[str] = set()
    skipped = 0

    for item in raw_list:
        # 未过滤的 token 保留 CDN 上观察到的目录前缀，用来生成「另一种拼法」
        raw_token = _token_from_item(item, whitelist=False)
        token = _with_scene_prefix(raw_token)
        if not token:
            skipped += 1
            continue
        pure = pure_file_id(token)
        if not pure or pure in seen:
            continue
        seen.add(pure)

        # 兜底地址永远填「另一种拼法」：
        #   * 主地址带白名单前缀 → 兜底用纯 id；
        #   * 主地址是纯 id 但观察到了目录前缀（未来新增场景）→ 兜底用带前缀形态。
        alt_token = ""
        if raw_token:
            raw_prefix, _ = _split_token(raw_token)
            if token != pure:
                alt_token = pure
            elif raw_prefix:
                alt_token = raw_token

        fallback = _fallback_thumb(item) if isinstance(item, Mapping) else ""
        images.append(
            ImageEntry(
                index=len(images),
                file_id=pure,
                token=token,
                original_url=build_original_url(token),
                original_url_fallback=build_original_url(alt_token) if alt_token else "",
                thumb_url=build_thumb_url(token),
                fallback_thumb_url=fallback,
            )
        )

    return images, skipped


def _video_cover_source(note: Mapping[str, Any]) -> str:
    """按顺序找视频封面地址：firstFrame → thumbnail → originVideoKey。

    Args:
        note: ``noteDetailMap[id].note`` 节点。

    Returns:
        封面 URL（或可拼成原图地址的 key）；找不到返回空字符串。
    """
    if not isinstance(note, Mapping):
        return ""
    video = note.get("video")
    if not isinstance(video, Mapping):
        return ""

    image = video.get("image")
    if isinstance(image, Mapping):
        for key in ("firstFrame", "thumbnail"):
            value = _first_string(image, (key,))
            if value.startswith("//"):
                return "https:" + value
            if value.startswith(("http://", "https://")):
                return value

    consumer = video.get("consumer")
    if isinstance(consumer, Mapping):
        key = _first_string(consumer, ("originVideoKey",))
        if key.startswith("//"):
            return "https:" + key
        if key.startswith(("http://", "https://")):
            return key
        _, pure = _split_token(key)
        if _FILE_ID_RE.match(pure):
            return build_original_url(_with_scene_prefix(key))

    return ""


def build_video_cover(note: Mapping[str, Any]) -> list[ImageEntry]:
    """视频笔记没有 ``imageList`` 时，用封面兜底出一张可下载的图。

    能反推出 file_id 就用原图地址（画质最好）；反推不出来就**直接把封面 URL
    当原图地址用**，保证整条链路不会因为缺 file_id 而失败。

    Args:
        note: ``noteDetailMap[id].note`` 节点。

    Returns:
        0 或 1 个 ImageEntry。
    """
    source = _video_cover_source(note)
    if not source:
        return []

    token = token_from_url(source)
    if token:
        pure = pure_file_id(token)
        return [
            ImageEntry(
                index=0,
                file_id=pure,
                token=token,
                original_url=build_original_url(token),
                original_url_fallback=build_original_url(pure) if token != pure else "",
                thumb_url=build_thumb_url(token),
                fallback_thumb_url=source,
            )
        ]

    return [
        ImageEntry(
            index=0,
            file_id="",
            token="",
            original_url=source,
            thumb_url="",
            fallback_thumb_url=source,
        )
    ]


# ---------------------------------------------------------------------------
# __INITIAL_STATE__ 解析
# ---------------------------------------------------------------------------


def _coerce_state(raw: Any) -> tuple[Any, str]:
    """把 evaluate_js / push_state 拿到的原始值转成 dict。

    Returns:
        (state_dict, error_code)。error_code 为空表示成功。
    """
    if isinstance(raw, Mapping):
        return raw, ""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8", "ignore")
        except Exception:  # pragma: no cover - 理论上不会触发
            return None, "bad_json"
    if not isinstance(raw, str):
        return None, "no_state"

    text = raw.strip()
    if not text or text in ("null", "undefined", "None", "{}", '""'):
        return None, "no_state"

    # SSR 的 JSON 里可能出现 JS 字面量 undefined，先规范化
    text = sanitize_js_literals(text)

    # evaluate_js 有可能二次编码，最多解两层
    for _ in range(2):
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return None, "bad_json"
        if isinstance(parsed, Mapping):
            return parsed, ""
        if isinstance(parsed, str):
            text = sanitize_js_literals(parsed.strip())
            if not text:
                return None, "no_state"
            continue
        return None, "bad_json"

    return None, "bad_json"


def sanitize_js_literals(text: str) -> str:
    """把 JSON 文本里的 JS 字面量 ``undefined`` 换成 ``null``。

    Args:
        text: 疑似 JSON 的文本。

    Returns:
        规范化后的文本；非字符串输入返回空字符串。
    """
    if not isinstance(text, str):
        return ""
    return _UNDEFINED_RE.sub("null", text)


def _slice_balanced_json(text: str, start: int) -> str:
    """从 ``start`` 位置起截取一段括号配平的 JSON 文本。

    正确处理字符串内的括号与转义，避免把后续 JS 代码一起吞进来。

    Args:
        text: 源文本。
        start: 搜索起点（会跳过其后的非括号字符）。

    Returns:
        配平的 JSON 子串；找不到返回空字符串。
    """
    if not isinstance(text, str) or start < 0:
        return ""

    length = len(text)
    index = start
    while index < length and text[index] not in "{[":
        index += 1
    if index >= length:
        return ""

    open_char = text[index]
    close_char = "}" if open_char == "{" else "]"
    depth = 0
    in_string = False
    escaped = False
    begin = index

    while index < length:
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        else:
            if char == '"':
                in_string = True
            elif char == open_char:
                depth += 1
            elif char == close_char:
                depth -= 1
                if depth == 0:
                    return text[begin : index + 1]
        index += 1

    return ""


def _is_empty_state_json(snippet: str) -> bool:
    """判断一段 state JSON 是否为空（``{}`` / ``null``）。

    解析失败时返回 False（交由上层按 bad_json 处理），避免把可诊断的
    坏数据直接跳过。
    """
    try:
        parsed = json.loads(sanitize_js_literals(snippet))
    except (ValueError, TypeError):
        return False
    if parsed is None:
        return True
    return isinstance(parsed, Mapping) and not parsed


def extract_state_from_html(html: str) -> str:
    """从页面 HTML 源码里抠出 ``__INITIAL_STATE__`` 的 JSON 文本。

    用于「服务端直取」兜底通道：SSR 的 HTML 里内联了干净的 JSON，
    而运行时同名的 window 变量已被 Vue 接管成响应式代理（无法 stringify）。

    兼容多种注入形态（保持旧口径优先，均为纯函数）：
        1. ``window.__INITIAL_STATE__={...}``（含 globalThis./self./裸变量名）；
        2. 候选变量名 ``__INITIALSTATE__`` / ``__XHS_INITIAL_STATE__``；
        3. ``window.__INITIAL_STATE__=JSON.parse("{\\"...\\"}")``；
        4. ``<script type="application/json" id="__INITIAL_STATE__">{...}</script>``。

    页面里可能出现多处赋值，例如先有
    ``window.__INITIAL_STATE__=window.__INITIAL_STATE__||{}`` 再出现真数据；
    因此这里逐个赋值点扫描，跳过空 dict / null，取第一个非空结果。

    Args:
        html: 页面 HTML 源码。

    Returns:
        JSON 字符串；找不到返回空字符串。
    """
    if not isinstance(html, str) or not html:
        return ""

    position = 0
    while True:
        match = _STATE_ASSIGN_RE.search(html, position)
        if not match:
            # 兜底：赋值形态都没有时，尝试 <script type="application/json"> 注入
            return _extract_json_from_script_tag(html)
        tail = html[match.end() :]
        parse_match = _JSON_PARSE_RE.match(tail)
        if parse_match:
            decoded = _decode_js_string_literal(tail, parse_match.end())
            if decoded and not _is_empty_state_json(decoded):
                return decoded
        else:
            snippet = _slice_balanced_json(html, match.end())
            if snippet and not _is_empty_state_json(snippet):
                return snippet
        position = match.end()


def _extract_json_from_script_tag(html: str) -> str:
    """``extract_state_from_html`` 的 <script type="application/json"> 兜底通道。"""
    for tag in _SCRIPT_TAG_RE.finditer(html):
        attrs = tag.group("attrs") or ""
        body = (tag.group("body") or "").strip()
        if not body or not body.startswith(("{", "[")):
            continue
        if not any(name in attrs for name in _STATE_VAR_CANDIDATES):
            continue
        if _is_empty_state_json(body):
            continue
        return body
    return ""


def _decode_js_string_literal(text: str, start: int) -> str:
    """从 ``start`` 起解析一个 JS 字符串字面量（单/双引号），返回解码后文本。

    只处理 SSR 场景常见的转义：``\\"`` ``\\'`` ``\\\\`` ``\\/`` ``\\n``
    ``\\r`` ``\\t`` ``\\b`` ``\\f`` ``\\uXXXX``。解析失败返回空串。
    """
    index = start
    length = len(text)
    while index < length and text[index] in " \t\r\n":
        index += 1
    if index >= length or text[index] not in "\"'":
        return ""
    quote = text[index]
    index += 1
    out: list[str] = []
    simple = {
        "n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
        "/": "/", "\\": "\\", '"': '"', "'": "'",
    }
    while index < length:
        ch = text[index]
        if ch == quote:
            return "".join(out)
        if ch == "\\" and index + 1 < length:
            nxt = text[index + 1]
            if nxt == "u" and index + 5 < length:
                hex_part = text[index + 2 : index + 6]
                try:
                    out.append(chr(int(hex_part, 16)))
                    index += 6
                    continue
                except ValueError:
                    pass
            out.append(simple.get(nxt, nxt))
            index += 2
            continue
        out.append(ch)
        index += 1
    return ""


def logged_in_flag(state: Mapping[str, Any]) -> bool | None:
    """从 state 中读取登录标记。

    Returns:
        True/False 表示确定状态，None 表示无法判断。
    """
    if not isinstance(state, Mapping):
        return None
    user = state.get("user")
    if not isinstance(user, Mapping):
        return None
    for key in ("loggedIn", "isLoggedIn", "login", "isLogin"):
        if key in user:
            return bool(user.get(key))
    for key in ("userInfo", "user_info", "userPageData"):
        info = user.get(key)
        if not isinstance(info, Mapping) or not info:
            continue
        # 只有真的带上了用户标识才算已登录（未登录时 userInfo 里全是 null）
        for id_key in ("userId", "user_id", "redId", "red_id", "nickname"):
            if info.get(id_key):
                return True
    return None


# note 节点的候选"身份/内容"字段：命中任一即认为这是一个 note 字典。
_NOTE_LIKE_KEYS = ("noteId", "imageList", "images", "title", "desc", "video", "type")
# 从 noteDetailMap 的 value 里取 note 时，可能被包在这些字段下。
_NOTE_WRAPPER_KEYS = ("note", "noteDetail", "noteInfo", "data", "item")
# 承载 noteDetailMap 的根节点候选字段名。
_NOTE_ROOT_KEYS = ("note", "noteDetail", "noteData")
# noteDetailMap 本身的候选字段名（含单数/列表形态）。
_DETAIL_MAP_KEYS = ("noteDetailMap", "noteMap", "noteDetailMapV2", "noteDetailList")


def _is_note_like(value: Any) -> bool:
    """粗判一个 Mapping 是否像 note 节点（带标题/图片/视频等身份字段）。"""
    return isinstance(value, Mapping) and any(key in value for key in _NOTE_LIKE_KEYS)


def _pick_note_from_entry(entry: Any) -> Mapping[str, Any] | None:
    """从 noteDetailMap 的 value 中取出 note 字典，兼容有无包裹层。"""
    if not isinstance(entry, Mapping):
        return None
    # 新版/旧版常见的包裹字段
    for key in _NOTE_WRAPPER_KEYS:
        candidate = entry.get(key)
        if _is_note_like(candidate):
            return candidate
    # 没有包裹层：value 本身就是 note（顶层直挂形态）
    if _is_note_like(entry):
        return entry
    return None


def _iter_detail_maps(state: Mapping[str, Any]):
    """产出 state 中所有可能的 noteDetailMap（dict 或由 list 归一化而来）。"""
    roots: list[Mapping[str, Any]] = []
    for key in _NOTE_ROOT_KEYS:
        value = state.get(key)
        if isinstance(value, Mapping):
            roots.append(value)
    # 兜底：detail_map 也可能直接挂在 state 顶层
    roots.append(state)

    seen: set[int] = set()
    for root in roots:
        if id(root) in seen:
            continue
        seen.add(id(root))
        for key in _DETAIL_MAP_KEYS:
            value = root.get(key)
            if isinstance(value, Mapping) and value:
                yield value
            elif isinstance(value, (list, tuple)) and value:
                # 少数形态用列表承载，按 note_id 或序号做 key
                yielded: dict[str, Any] = {}
                for index, item in enumerate(value):
                    map_key = ""
                    if isinstance(item, Mapping):
                        map_key = _first_string(item, ("noteId", "id"))
                    yielded[map_key or str(index)] = item
                if yielded:
                    yield yielded


def find_note(
    state: Mapping[str, Any], note_id_hint: str = ""
) -> tuple[Mapping[str, Any] | None, str]:
    """在 state 中定位目标笔记。

    兼容多种结构（保持旧口径优先）：
        1. ``note.noteDetailMap[hint].note``（历史口径）；
        2. noteDetailMap 的包裹字段改名（``noteDetail`` / ``noteInfo`` / ``data``）；
        3. detail_map 的 value 本身就是 note（无包裹层）；
        4. noteDetailMap 改名（``noteMap`` / ``noteDetailList``）或挂到顶层；
        5. 顶层 / note 根节点直接就是一条 note。

    定位优先级：hint 精确匹配 → 遍历所有候选 map 的第一个有效项 → 根节点直挂。

    Args:
        state: 完整 __INITIAL_STATE__。
        note_id_hint: 优先匹配的 note_id，可为空。

    Returns:
        (note 字典 或 None, 实际命中的 note_id)。
    """
    if not isinstance(state, Mapping):
        return None, ""

    detail_maps = list(_iter_detail_maps(state))

    # 1) hint 精确匹配（在所有候选 map 里找）
    if note_id_hint:
        for detail_map in detail_maps:
            if note_id_hint in detail_map:
                note = _pick_note_from_entry(detail_map.get(note_id_hint))
                if note is not None:
                    return note, note_id_hint

    # 2) 遍历所有候选 map 的第一个有效项
    for detail_map in detail_maps:
        for key, entry in detail_map.items():
            note = _pick_note_from_entry(entry)
            if note is not None:
                resolved = _first_string(note, ("noteId", "id")) or str(key)
                return note, resolved

    # 3) note 根节点 / 顶层直接是一条 note（无 detail_map 形态）
    for key in _NOTE_ROOT_KEYS:
        root = state.get(key)
        if _is_note_like(root):
            return root, _first_string(root, ("noteId", "id"))
    if _is_note_like(state):
        return state, _first_string(state, ("noteId", "id"))

    return None, ""


def state_has_note_data(state: Any, note_id_hint: str = "") -> bool:
    """state 里是否真的含有一条可用 note（SSR 空壳检测，纯函数）。

    2026-12 实测：小红书 SSR 的 ``__INITIAL_STATE__`` 已不再注入 note 数据，
    note 由客户端脚本异步加载。采集窗口若把「只有 global/user/feed 的空壳」
    当成有效 state 提前返回，就会掩盖后续运行时填充的真实 note。

    这个函数供 JS 侧的 A1 空壳校验镜像实现参考，并让"空壳判定"在 Python
    层可单测。判定标准：``find_note`` 能定位到 note 即视为有数据。

    Args:
        state: 已解析的 state（dict）或 JSON 字符串。
        note_id_hint: 优先匹配的 note_id。

    Returns:
        True 表示 state 里确实有 note 数据。
    """
    if not isinstance(state, Mapping):
        state, _error = _coerce_state(state)
        if state is None:
            return False
    note, _resolved = find_note(state, note_id_hint)
    return note is not None


def _note_hint_text(state: Mapping[str, Any]) -> str:
    """收集页面里所有"为什么没笔记"的提示文案。"""
    hints: list[str] = []

    note_root = state.get("note")
    if isinstance(note_root, Mapping):
        detail_map = note_root.get("noteDetailMap")
        if isinstance(detail_map, Mapping):
            for entry in detail_map.values():
                if not isinstance(entry, Mapping):
                    continue
                for key in ("errorMsg", "msg", "toast", "errorMessage"):
                    value = entry.get(key)
                    if isinstance(value, str) and value.strip():
                        hints.append(value.strip())
                note = entry.get("note")
                if isinstance(note, Mapping):
                    for key in ("errorMsg", "title"):
                        value = note.get(key)
                        if isinstance(value, str) and value.strip():
                            hints.append(value.strip())
        info = note_root.get("serverRequestInfo")
        if isinstance(info, Mapping):
            for key in ("errorMsg", "msg"):
                value = info.get(key)
                if isinstance(value, str) and value.strip():
                    hints.append(value.strip())

    for key in ("errorMsg", "toast", "msg"):
        value = state.get(key)
        if isinstance(value, str) and value.strip():
            hints.append(value.strip())

    return " / ".join(hints[:3])


def _is_video_note(note: Mapping[str, Any]) -> bool:
    """判断是否视频笔记。"""
    if not isinstance(note, Mapping):
        return False
    if str(note.get("type", "")).lower() == "video":
        return True
    if isinstance(note.get("video"), Mapping) and note.get("video"):
        return True
    return False


def parse_note_state(raw: Any, note_id_hint: str = "") -> ParseResult:
    """解析笔记页的 ``__INITIAL_STATE__``。

    Args:
        raw: 已是 dict 的 state，或 JSON 字符串（evaluate_js / push_state 的原始返回）。
        note_id_hint: 期望的 note_id，可为空。

    Returns:
        ParseResult。失败时 error 为可直接展示给用户的中文文案。
    """
    state, error_code = _coerce_state(raw)
    if state is None:
        if error_code == "bad_json":
            return ParseResult(
                ok=False,
                error_code="bad_json",
                error="页面数据格式异常，没能解析出图片，请重试一次。",
            )
        return ParseResult(
            ok=False,
            error_code="no_state",
            error="没能读取到页面数据。若窗口里提示登录，请先扫码登录，然后重新点「解析」。",
        )

    is_logged_in = logged_in_flag(state)
    note, resolved_id = find_note(state, note_id_hint)

    if note is None:
        hints = _note_hint_text(state)
        for marker in _NOT_FOUND_MARKERS:
            if marker in hints:
                return ParseResult(
                    ok=False,
                    error_code="note_missing",
                    error="笔记不存在或已被删除（也可能是私密笔记）。",
                )
        if is_logged_in is False:
            return ParseResult(
                ok=False,
                error_code="login_required",
                error="登录态已失效。请在弹出的窗口里扫码登录，然后重新点「解析」。",
            )
        for marker in _LOGIN_MARKERS:
            if marker in hints:
                return ParseResult(
                    ok=False,
                    error_code="login_required",
                    error="需要登录才能查看这篇笔记。请在弹出的窗口里扫码登录后重新点「解析」。",
                )
        return ParseResult(
            ok=False,
            error_code="note_missing",
            error="没能在这篇笔记里找到数据。如果是私密笔记，请先登录；否则请确认链接可以正常打开。",
        )

    title_raw = _first_string(note, ("title", "desc"))
    is_video = _is_video_note(note)
    images, skipped = build_images(note)
    if not images and is_video:
        # 视频笔记常常没有 imageList，封面藏在 video.image / consumer 里
        images = build_video_cover(note)
    note_id = _first_string(note, ("noteId", "id")) or resolved_id or note_id_hint

    if not images:
        if is_video:
            return ParseResult(
                ok=False,
                error_code="no_image",
                error="视频笔记，但没能读取到封面图片，请重试一次。",
                note_id=note_id,
                is_video=True,
            )
        return ParseResult(
            ok=False,
            error_code="no_image",
            error="该笔记没有可下载的图片。",
            note_id=note_id,
            is_video=is_video,
        )

    notice = ""
    if is_video:
        notice = "视频笔记，仅下载封面"

    return ParseResult(
        ok=True,
        note_id=note_id,
        title=title_raw.strip(),
        stem=sanitize_title(title_raw, note_id),
        images=tuple(images),
        skipped=skipped,
        is_video=is_video,
        notice=notice,
    )


def detect_login_wall(page_text: str) -> bool:
    """从页面可见文本里粗略判断是否卡在登录墙。

    仅在拿不到 __INITIAL_STATE__ 时作为提示的补充依据。

    Args:
        page_text: 页面 innerText 片段。

    Returns:
        是否疑似登录墙。
    """
    if not isinstance(page_text, str) or not page_text:
        return False
    return any(marker in page_text for marker in _LOGIN_MARKERS)


_PAGE_ERROR_MSG_RE = re.compile(r"[?&]error_msg=([^&]+)")


def describe_page_url_error(url: str) -> str:
    """若浏览器最终落在 404 / 错误页，返回明确的中文提示。

    小红书在笔记不可见时会 302 到 ``/404?error_code=...&error_msg=...``，
    这比从 state 里猜原因更准确。

    Args:
        url: 采集窗口的最终 URL。

    Returns:
        中文提示；不是错误页返回空字符串。
    """
    if not isinstance(url, str) or not url:
        return ""
    if "/404" not in url and "error_code=" not in url:
        return ""

    message = ""
    match = _PAGE_ERROR_MSG_RE.search(url)
    if match:
        try:
            message = unquote(match.group(1)).strip()
        except Exception:  # pragma: no cover - 解码失败不影响主流程
            message = ""

    if message and any(key in message for key in ("无法浏览", "不存在", "删除", "私密")):
        return f"笔记无法查看：{message}（可能是笔记已删除、设为私密，或需要登录）"
    return "笔记无法查看（笔记不存在、已删除，或需要登录后查看）。"


# ---------------------------------------------------------------------------
# 文件名
# ---------------------------------------------------------------------------


def sanitize_title(title: Any, fallback: str = "") -> str:
    """清洗笔记标题，得到安全的文件名主干。

    规则：去换行/制表符、去 Windows 非法字符、压缩空白、去首尾点号、
    截断到 TITLE_MAX_LEN 个字符（中文按字符计）；为空时用 fallback。

    Args:
        title: 原始标题。
        fallback: 标题为空时的替代值（通常是 note_id）。

    Returns:
        可安全用于 Windows 文件名的字符串。
    """
    text = title if isinstance(title, str) else ""
    # 去换行 / 制表符 / 不可见控制字符
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    # 去 Windows 非法字符
    for char in INVALID_FILENAME_CHARS:
        text = text.replace(char, "")
    # 压缩空白
    text = re.sub(r"\s+", " ", text).strip()
    # Windows 不允许文件名以点或空格结尾
    text = text.strip(" .")

    if not text:
        text = (fallback or "").strip()
        for char in INVALID_FILENAME_CHARS:
            text = text.replace(char, "")
        text = text.strip(" .") or "xhs_note"

    return text[:TITLE_MAX_LEN].strip(" .") or "xhs_note"


def make_filename(stem: str, index: int, total: int = 1, suffix: str = ".png") -> str:
    """生成下载文件名，形如 ``标题_001.png``。

    Args:
        stem: 已清洗的标题主干。
        index: 序号，从 1 开始。
        total: 本次下载总数（保留参数，便于将来按总数调整格式）。
        suffix: 扩展名，含点。

    Returns:
        文件名。
    """
    safe_stem = sanitize_title(stem, "xhs_note")
    safe_index = index if isinstance(index, int) and index > 0 else 1
    safe_suffix = suffix if isinstance(suffix, str) and suffix else ".png"
    if not safe_suffix.startswith("."):
        safe_suffix = "." + safe_suffix
    return f"{safe_stem}_{safe_index:03d}{safe_suffix}"
