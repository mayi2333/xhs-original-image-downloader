# 小红书原图下载器

粘贴一个笔记链接，勾选想要的图，一键下载**原始画质**图片。Windows 桌面小工具，双击即用，无需安装 Python。

---

## 功能

- 支持四种输入：`http://xhslink.com/xxx` 短链、`https://www.xiaohongshu.com/explore/<id>?xsec_token=...`、`https://www.xiaohongshu.com/discovery/item/<id>`，以及**纯 24 位笔记 ID**（如 `65f1a2b3c4d5e6f7a8b9c0d1`，程序会自动补成 explore 地址）；也可以直接粘贴 App 里的整段分享文案，程序会自动抠出链接。
- 缩略图网格预览，点击卡片切换选中（蓝色边框 + ✓），支持全选 / 取消全选。**解析后默认一张都不选**，避免手快误下整篇。
- 选择保存文件夹后批量下载原图，进度条实时显示，结束弹窗汇总「成功 N 张，失败 M 张」，失败的会列出文件名与原因。
- 进度条**单张和多张一个逻辑**：都按「已接收字节 / 预估总字节」算。多张时右下角形如 `8.11 MB / 8.11 MB（62%） · 2.63 MB/s · 2 / 4 张`，同时给出总进度、实时速度和已完成张数；结束后变成 `8.11 MB · 4 / 4 张 · 用时 2.2 s`。
- 尚未开始的图拿不到 `Content-Length`，用已经拿到的那几张的平均大小外推总量，避免第 4 张刚开始时进度条从 75% 忽然掉回去；进度只增不减。
- 完全拿不到总大小时退化为流动条纹的不确定进度 + 「已接收 X MB」，不会看起来像卡死。
- 视频笔记自动取封面（`video.image.firstFrame` → `thumbnail` → `consumer.originVideoKey`），提示「视频笔记，仅下载封面」。
- 内置浏览器登录：扫码或账号登录一次，登录态持久保存（`%APPDATA%\XhsImageDownloader`），关掉软件下次不用重登。

界面只有一屏，刻意不做设置页、历史记录、队列管理、主题切换。

---

## 使用

**直接运行 exe**

双击 `dist\小红书原图下载器.exe`。（仓库不提交 exe / `build/` / `dist/`，需要 exe 请按下方「打包」自己构建。）

**从源码运行（克隆后）**

仓库已包含 `assets/app.ico` 与 `assets/app.png`，克隆后可直接运行：

```bash
git clone https://github.com/mayi2333/xhs-original-image-downloader.git
cd xhs-original-image-downloader
pip install -r requirements.txt
python main.py
```

若 `assets/` 下的图标缺失（或想改图标），先跑一遍图标脚本再启动 / 打包：

```bash
pip install pillow
python tools/make_icon.py   # 生成 assets/app.png + assets/app.ico
pip install -r requirements.txt
python main.py              # 或运行 build.bat 打包 exe
```

仅支持 Windows（依赖 pywebview + WebView2 + pythonnet，`requirements.txt` 已固定版本）；登录态与日志会写到 `%APPDATA%\XhsImageDownloader`。`build.bat` 为 GBK 编码，命令行里不要额外加 `chcp`。

跑测试（可选，需要额外装 `pip install pytest`；前端回归需要 Node）：

```bash
python -m pytest tests -q          # parser / fetcher 单元测试
node tests/ui_progress.test.js     # 前端进度逻辑回归
```

**操作流程**

1. 粘贴链接 → 点「解析」（或直接回车）。
2. 弹出的采集窗口会加载笔记页，等客户端把 note 数据加载出来后自动提取并关闭（一般几秒），主窗口出现缩略图。
3. 点击卡片勾选想要的图（默认全不选；要全部就点「全选」）。
4. 点「下载原图」→ 选择文件夹 → 等待进度条走完。

> 第一次用建议先点右上角「登录」，在弹出的窗口里扫码登录，之后解析成功率更高（部分笔记不登录看不到）。

---

## 实现原理

### 为什么不调 `edith.xiaohongshu.com/api/sns/web/v1/feed`

那个接口要求 `X-s` / `X-t` 签名，签名算法写死在代码里会很快失效，用户自己也没法修。所以本工具**完全不碰签名接口**，改成「用真实浏览器拿页面数据」：

1. 用系统 WebView2 打开笔记页（就是正常的浏览器行为，不需要任何签名）。
2. 等页面把 note 数据加载出来，从页面里读 `note.noteDetailMap[noteId].note.imageList`（字段形态有多套兼容，见下）。
3. 用 `file_id` 拼出原图地址，Python 侧下载。

### 2026-12 改版与当前数据提取方式

2026-12 实测确认：小红书改版后，SSR 的 `window.__INITIAL_STATE__`（约 12.7KB）**不再注入 note 数据**，只剩 `global` / `user` / `board` / `feed` 等约 19 个 store 的空壳；note 数据改由客户端 JS 异步加载后挂进运行时 state。旧实现只要在内联 script 里抓到长度 > 32 的 SSR JSON 就立刻返回，于是永远只拿到空壳，读运行时 store 的通道根本没机会执行，表现为 `note_missing` / 解析失败。

修复后的取值逻辑（`api.py` 的 `_GRAB_FN`，每次轮询重新执行）：

| 通道 | 做法 | 说明 |
| --- | --- | --- |
| A1 | `evaluate_js` 扫内联 `<script>` 里的 SSR JSON，但先用 `stateHasNote` / `noteMapHasData` 校验是否**真的含 note** | 只把空壳记下来（`shell`），**不提前返回**，放行给 A2 |
| A2 | `runtimeNoteJson` 每次轮询重读运行时 state：先试 `__INITIAL_STATE__`（及 `__INITIALSTATE__` / `__XHS_INITIAL_STATE__` 变体）、`$pinia`、`__PINIA__`、`__NUXT__`、`__NEXT_DATA__`，再兜底扫描所有 `__` / `$` 开头的全局对象；`digForNote` 支持 Pinia `_s` Map，用 `prune` 只序列化 note 子树并断开循环引用 | **当前主力通道** |
| B | `evaluate_js` 触发页面调用 `pywebview.api.push_state(...)` 把数据推回 Python（内部复用同一套 A1/A2 取值函数） | 桥接兜底 |
| C | Python `requests` 直接拉页面 HTML，正则 + 括号配平抠 JSON | ⚠️ SSR 已无 note，**当前已不再有效**，代码保留但别指望它兜底 |

- A1 与 A2 都拿不到 note 时，`_GRAB_FN` 返回 `ok=false`、`stage="shell-only"`（连空壳都没有则是 `no-note`），上层继续轮询等客户端加载完成。
- `_collect` 轮询循环增加守卫：`parser.state_has_note_data(raw)` 为假（state 里没有 note 数据）就视为「还没就绪」，继续轮询——空壳里的 `user.loggedIn` 往往是过期的 `false`，不能让它提前触发 `login_required` 或 `note_missing`。
- Python 侧 `parser.state_has_note_data` 是与 JS `stateHasNote` 镜像的纯函数，可单测；`_find_image_list` 遇到 `imageList: []` 时不再抢占后面有数据的候选字段（如 `imageListV2`）。

**诚实说明**：运行时 note 具体挂在哪个全局对象 / Pinia store 上，是小红书前端实现细节，A2 的「多路径 + 全局扫描」是通用 SPA 模式兜底，无法保证长期有效，**以真机登录态实测为准**；如果日后又改版，优先调 `_GRAB_FN` 里的候选路径和 `parser.py` 的字段兼容。

**踩坑记录**：运行时 `window.__INITIAL_STATE__` 已经被 Vue 3 接管成响应式对象，内部 `dep -> computed`（`dep` / `__v_*` / `self` 等）存在循环引用和超深嵌套，直接 `JSON.stringify` 必然抛 `Converting circular structure to JSON` 或 `Maximum call stack size exceeded`。A2 的做法是先定位承载 note 的节点，再用 `prune` 只裁剪 note 子树（跳过 `dep` / `effect` / `vm` / `__ob__` / `__v_*` 键、`seen` 去重、深度上限 12、对象 300 键 / 数组 400 项封顶），序列化后再校验一次确实含 note 才返回。

### file_id 提取的兜底顺序

`imageList[i]` 的结构在不同时期不一样，按顺序尝试：

1. `fileId` 字段 —— **注意**：部分图片（HDR）该字段带场景前缀，如 `notes_pre_post/1040g3k0325...`，这类前缀是原图地址的一部分。
2. `urlDefault` / `url` / `urlPre` 直链 —— 取路径最后一段，去掉 `!nd_dft_wlteh_webp_6` 这类样式后缀。

直链里的目录段只有精确命中场景白名单（`notes_pre_post` / `spectrum` / `notes_uhdr`）才会被保留为前缀；`20240101`、`abcdefg` 这类日期 / hash / 随机目录都是 CDN 路径噪音，会被丢掉，否则会拼出 `https://ci.xiaohongshu.com/abcdefg/1040g...` 这种必然 404 的地址。每张图同时生成「另一种拼法」作为兜底：主地址带前缀就用纯 id 兜底，主地址是纯 id 就用观察到的前缀兜底，将来出现白名单外的新场景前缀时第一次 404、第二次仍能命中。
3. `infoList[*].url` —— 取第一张。

三条都失败就跳过该图并计数，不会让整篇解析失败。

### URL 规则

```
原图   https://ci.xiaohongshu.com/{file_id}?imageView2/2/format/png
缩略图 https://ci.xiaohongshu.com/{file_id}?imageView2/2/w/400/format/jpg
```

请求头带桌面 Chrome `User-Agent` + `Referer: https://www.xiaohongshu.com/`。缩略图由 Python 下载后转 base64 data URI 交给前端渲染（本地页面直连 CDN 会因 Referer 缺失被拦）。下载并发上限 3，全程在后台线程，不阻塞界面。

---

## 文件说明

| 文件 | 作用 |
| --- | --- |
| `main.py` | 入口：创建主窗口、`webview.start(private_mode=False, storage_path=...)`、日志与全局异常兜底 |
| `api.py` | `js_api`：`parse` / `download` / `pick_folder` / `get_status` / `login` / `push_state`；采集窗口轮询与取值脚本 `_GRAB_FN`（A1 空壳校验 → A2 运行时 state） |
| `parser.py` | **纯函数**（无 Qt、无网络、无 webview 依赖）：链接归一化、note_id 提取、file_id 提取、URL 拼接、文件名清洗，以及 `state_has_note_data`（空壳判定）、`find_note`（多形态 note 定位）。可直接 `import parser` 做单测 |
| `fetcher.py` | 网络层：缩略图转 base64、原图落盘、UA/Referer、403 换 Referer 重试、并发控制 |
| `ui/index.html` | 主界面结构 |
| `ui/app.js` | 原生 JS 交互，接收 Python 的 `window.__xhs.*` 回调 |
| `ui/style.css` | 样式 |
| `assets/app.ico` | 应用图标（窗口图标；`main.py` 的 `webview.start(icon=...)` 只认 `.ico`，传 png 会让 WebView2 后端崩溃） |
| `assets/app.png` | 同一图标的 PNG 版本（`ui/index.html` 的 favicon 用 `../assets/app.png`，由 `tools/make_icon.py` 一并生成） |
| `tools/make_icon.py` | 纯 PIL 生成 `assets/app.png` + `assets/app.ico` |
| `tools/_verify_exe.py` / `_verify_ui.py` / `_verify_progress.py` | 开发期自测：打包 exe 启动截图、假 bridge 驱动前端、模拟 4 张并发下载抓进度文案（依赖 Windows 桌面环境；后两者还需本地调试页 `_harness.html`，该文件不入库，普通用户可忽略） |
| `tools/_shot_screen.py` / `_shot_win.py` / `_explorer_shot.py` / `_shell_icon.py` | 开发期自测：截屏 / 窗口截图、核对资源管理器实际显示的图标（辅助脚本，普通用户可忽略） |
| `tests/test_parser.py` | `parser.py` 单元测试（含空壳检测、`imageList` 为空回退、A1/A2 静态约束等） |
| `tests/test_fetcher_progress.py` | `fetcher.py` 字节进度相关测试 |
| `tests/ui_progress.test.js` | 前端进度逻辑回归（`node tests/ui_progress.test.js`） |
| `requirements.txt` | 依赖（已固定 pywebview / pythonnet 版本，避免装到需要编译的版本） |
| `build.bat` | 一键打包成 exe（GBK 编码，脚本内不写 `chcp`） |
| `LICENSE` | MIT 许可证 |

---

## 打包

```bat
build.bat
```

等价命令：

```bat
python -m PyInstaller --noconfirm --clean --onefile --noconsole ^
  --name "小红书原图下载器" --add-data "ui;ui" --add-data "assets;assets" ^
  --icon "assets\app.ico" ^
  --hidden-import clr --hidden-import clr_loader --hidden-import pythonnet ^
  --collect-all webview ^
  --exclude-module tkinter --exclude-module PyQt5 --exclude-module PyQt6 ^
  --exclude-module PySide2 --exclude-module PySide6 ^
  --exclude-module matplotlib --exclude-module numpy ^
  main.py
```

产物：`dist\小红书原图下载器.exe`。

要点：
- `--add-data "ui;ui"` 必须加，否则界面白屏；代码里用 `sys._MEIPASS` 定位资源。
- `--add-data "assets;assets"` 带上图标（`main.py` 的 `webview.start(icon=...)` 传 `assets/app.ico`，WebView2 后端只认 `.ico`；缺了只是没有图标，不拖垮启动）。
- `--icon "assets\app.ico"` 决定 exe 在资源管理器 / 任务栏里的图标。
- `--collect-all webview` 收集 pywebview 自带的 JS 资源。
- `clr` / `clr_loader` / `pythonnet` 是 Windows（WebView2）后端必需，缺了会启动即报错。

**改图标**：图标是纯 PIL 画的，没有外部素材。改 `tools/make_icon.py` 里的配色或形状，重跑：

```bash
pip install pillow
python tools/make_icon.py   # 生成 assets/app.png + assets/app.ico
```

然后重新打包即可。

---

## 常见问题

**启动报「未能初始化 WebView2 内核」**

系统缺少 Microsoft Edge WebView2 Runtime。Win11 与较新的 Win10 一般自带；否则到微软官网下载「WebView2 Runtime（Evergreen Bootstrapper）」安装后重试。

**解析提示「登录态已失效 / 需要登录」**

点右上角「登录」，在弹出的窗口扫码登录，**关掉窗口后重新点「解析」**。

**解析提示「笔记无法查看：当前笔记暂时无法浏览」**

这篇笔记已删除、作者设为私密，或需要登录。登录后重试一般可解决前两种之外的情况。

**登录状态要重新扫**

登录态存在 `%APPDATA%\XhsImageDownloader`，删掉该目录等于清空登录。别在清理软件里把它一并清掉。

**下载卡住 / 很慢**

原图单张常有 1~3MB，并发上限 3 是刻意压低的（避免被限流）。网络差时耐心等，进度条会走。

---

## 已知限制

- 依赖系统 WebView2 运行时（Win11 / 新版 Win10 自带）。
- 视频笔记只下载封面，不下载视频本身；封面优先从 `video.image` 取，取不到会退回 `consumer.originVideoKey`，两者都没有时才会报「没能读取到封面图片」。
- 笔记里的纯文字（无图无视频）没有可下载内容，会提示「该笔记没有可下载的图片」。
- 下载进度通过 `evaluate_js` 推送到前端，主窗口被关闭后进度不再显示（不影响已开始的下载完成）。
- 小红书前端结构若改版，note 数据的挂载路径和字段可能还要跟着调整：数据提取相关的改 `api.py` 的 `_GRAB_FN` 候选路径 + `parser.py` 的字段兼容（改 `parser.py` 即可，无需动界面）。2026-12 改版后 A2 运行时读取依赖「通用 SPA 模式兜底」，不保证长期有效，以真机登录态实测为准。

---

## 更新日志

- **2026-12**：适配小红书改版。SSR `window.__INITIAL_STATE__` 不再注入 note（只剩约 19 个 store 的空壳），note 改为客户端异步加载。新增 A2 运行时 state 多路径读取（`__INITIAL_STATE__` / `$pinia` / `__PINIA__` / `__NUXT__` / 全局扫描 + Pinia `_s` Map），A1 抓到的 SSR 必须经 `stateHasNote` 空壳校验才返回，`prune` 裁剪 note 子树断开 Vue 3 循环引用；`_collect` 对不含 note 的 state 继续轮询，避免空壳里过期的 `loggedIn=false` 提前触发 `login_required`；`parser.state_has_note_data` 与 `_find_image_list` 空列表不抢占修复。通道 C 因 SSR 已无 note 不再有效（代码保留）。
