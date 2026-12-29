# linovelib 轻小说 / 漫画下载器

将可访问的小说页面内容、封面和插图整理为 EPUB，并将漫画章节合成为 PDF。可按编号或书名定位，并选择一个或多个卷。

> 仅供个人学习与已获授权的内容处理使用，请尊重作者、译者和发布平台的版权与使用规则。

## 环境

- Python 3.10+
- 依赖见 `requirements.txt`
- `ddddocr`（含 onnxruntime）用于本地识别站点图片验证码；未安装或加载失败时会自动退回可见 Edge 窗口手动输入，不影响其余功能。

```bash
python -m pip install -r requirements.txt
```

## 操作设置（Windows）

### 第一次使用

1. 打开 PowerShell 或命令提示符，进入项目目录：

   ```powershell
   cd "轻小说下载爬虫"
   ```

2. 安装依赖（只需首次执行，或依赖更新后重新执行）：

   ```powershell
   python -m pip install -r requirements.txt
   ```

3. 选择一种启动方式：

   - **交互式（推荐）**：双击 `download.bat`，或在终端执行 `python launcher.py`。
   - **Windows WPF 图形界面**：双击 `轻小说下载器.exe`。它会构建并启动当前项目的 WPF 源码；界面会显示实际待下载章节、进度和安全取消状态。
   - **命令行**：在终端直接执行 `python main.py` 并附加参数，适合固定配置或批量运行。

### 交互式设置

启动 `launcher.py` 后，按提示依次填写：

1. **小说编号或书名**：取小说页面地址中的编号更稳。例如页面地址是
   `https://www.linovelib.com/novel/3095/181030.html`，应输入 `3095`；也可以直接输入书名（如 `败北女角太多了`），会自动搜索解析编号。
2. **卷数**：输入目录显示的卷序号，例如 `4`；多个卷用英文逗号分隔，例如 `1,3,5`；输入 `all` 下载全部卷。
3. 每个章节完成时会显示进度；本次任务结束后会回到编号/书名输入处，可继续下载另一部小说。输入 `q` 或直接回车退出。

默认生成的 EPUB 位于项目根目录下的 `download/小说/<小说名>/`；漫画 PDF 位于 `download/漫画/<漫画名>/`（小说与漫画分类存放）。若某个目标 EPUB 已存在会自动跳过（重新下载请加 `--force`；`--out` 与 `--merge` 同样适用）。缓存位于 `_tmp_dl/`，以上目录均不上传到 GitHub。

### Windows WPF 图形界面

双击项目根目录的 `轻小说下载器.exe` 启动桌面界面。它会使用本机 .NET SDK 构建项目中的 WPF 源码后独立打开窗口；若窗口已经打开，则会直接激活现有窗口而不会重复构建。该 EXE 不包含下载器代码或数据，下载、缓存和配置均继续使用当前项目目录。

点击右上角“打开下载目录”，可在资源管理器中查看当前项目 `download/` 下按书名存放的小说。目录不存在时会自动创建；自定义“输出 EPUB”的文件仍保存在自行选择的位置。界面背景为本地内嵌插画，离线可用；来源与授权见 [背景图片说明](wpf/LinovelibDesktop/Assets/BACKGROUND-LICENSE.md)。

界面默认下载全部卷；可把“卷号”改为 `1-3,5` 等范围。开始后，表格会列出未生成 EPUB 的剩余章节，并实时标为“等待中 / 下载中 / 已完成 / 失败”。点击“安全取消”会在准备阶段或当前章节边界停止，不会强制终止 Python。

#### 项目展示

![WPF 漫画下载界面示例](docs/images/wpf-comic-ui-v2.0.0.png)

> 上图：WPF 漫画模式。左侧功能导航可在「小说下载 / 漫画下载」间切换；漫画模式支持按编号直达，或按书名搜索并从候选列表点选，逐卷合成 PDF 到 `download/漫画/`。小说模式界面见 `docs/images/wpf-ui-example-v1.0.5.png`。

### 常用设置速查

| 目标 | 示例 | 作用 |
|---|---|---|
| 下载一卷 | `python main.py --novel 3095 --volumes 4` | 下载目录中第 4 个卷选项 |
| 按实际卷号下载 | `python main.py --novel 1667 --volume-numbers 29` | 按卷标题里的数字选卷（目录夹有特典/短篇时位置号会偏移，刀剑神域 29 是目录第 32 项） |
| 下载多卷 | `python main.py --novel 3095 --volumes 1,3,5` | 仅下载指定卷，逗号之间不加空格 |
| 下载全部 | `python main.py --novel 3095 --vol all` | 下载全部目录卷 |
| 自定义文件位置 | `python main.py --novel 3095 --volumes 4 --out output/book.epub` | 输出到相对项目目录的 `output/` 下 |
| 降低请求频率 | `python main.py --novel 3095 --volumes 4 --delay 2` | 每次请求至少间隔 2 秒，网络受限时建议使用 |
| 不弹出卷选择 | `python main.py --novel 3095 --vol all --no-interactive` | 适合脚本自动执行 |
| 重新下载已存在 | `python main.py --novel 3095 --volumes 4 --force` | 目标已存在时仍覆盖重下（默认自动跳过） |

## 用法

```bash
# 直接按编号处理第 1 卷；--out 可指定相对路径或绝对路径
python main.py --novel 3095 --volumes 1 --out output/book.epub

# 下载全部卷
python main.py --novel 3095 --vol all

# 按书名搜索（用真实浏览器渲染本站搜索 /S6/?searchkey= 解析编号；无浏览器时回退 Bing / DuckDuckGo 的 site: 搜索）
python main.py --name "败北女角太多了"

# --novel 也接受书名：非纯数字时自动按书名搜索
python main.py --novel "败北女角太多了"

# 不指定 --vol / --volumes 时会进入交互式卷多选
python main.py --novel 3095
```

## 漫画模式

漫画同样支持「编号 / 书名」两种定位，并逐卷合成 PDF 到 `download/漫画/<漫画名>/`。桌面 WPF 界面可在左侧「小说下载 / 漫画下载」间切换；命令行入口为 `python launcher.py`，选择漫画后按提示输入编号或书名。

> 漫画模块依赖 Playwright（懒加载，仅在进入漫画路径时启动浏览器），不会影响小说下载链。`bilimanga.net` 走移动端 UA + 首页暖机并对图片做同源解码，详见 `comic/` 包内说明。

## 参数

| 参数 | 说明 |
|---|---|
| `--novel` | 小说编号，如 `3095`（来自小说页 URL `/novel/3095.html`） |
| `--name` | 小说书名（用真实浏览器渲染本站搜索解析编号；无浏览器时回退 Bing / DuckDuckGo 的 `site:` 搜索） |
| `--volumes` | 选择卷（从 1 开始，逗号分隔，如 `1,3,5`） |
| `--volume-numbers` | 按卷标题里的实际卷号选择（如 `29`、`8.5`；支持逗号与 `-` 区间）。用于目录里夹有 BD 特典/同人志/短篇导致位置号与印刷卷号不一致的作品 |
| `--vol all` | 下载全部卷 |
| `--out` | 输出 `.epub` 路径；未传入时写入项目根目录的 `download/小说/<书名>/` |
| `--force` | 目标 EPUB 已存在时仍重新下载并覆盖（默认检测到已存在则跳过） |
| `--delay` | 请求间隔秒，默认 `0.4`，慢速限流设置 |
| `--no-interactive` | 未指定 `--vol/--volumes` 时不弹交互、下载全部 |

## 目录与相对路径

项目不包含机器专属的绝对路径。可整体复制、移动或 `git clone` 到任意目录后运行：

```text
轻小说下载爬虫/
├─ linovelib/             # 小说解析、下载与 EPUB 构建模块
├─ comic/                 # 漫画抓取与 PDF 合成模块（懒加载 Playwright）
├─ tests/                 # 离线单元测试与页面夹具
├─ docs/                  # 发布设计与实施记录
├─ main.py                # 命令行入口
├─ launcher.py            # Windows 交互式入口
├─ 轻小说下载器.exe          # Windows WPF 源码界面启动器
├─ download.bat           # Windows 批处理启动器
├─ wpf/                   # WPF 桌面界面项目
├─ requirements.txt       # Python 依赖
└─ README.md
```

运行产生的项目自有目录始终相对项目根目录：

- `_tmp_dl/`：页面和图片缓存；
- `download/小说/`：未传 `--out` 时的默认小说 EPUB 输出目录；
- `download/漫画/`：漫画模式的默认 PDF 输出目录。

三者均被 Git 忽略，不会上传。`--out` 是用户明确指定的输出位置，按其传入的相对路径或绝对路径处理。

## 输出

- 生成的 `.epub` 包含封面、书名页、目录，以及所选卷的章节正文与插图，并按轻小说规范排版：中文（`zh-CN`）、正文首行缩进两字、两端对齐、舒适行距、章节标题分页居中、封面/插图居中等比缩放。
- 下载的原始图片缓存于 `_tmp_dl/images/`（可手动删除）。
- 下载失败的章节会在结束时列出；受访问权限、频率限制或页面保护影响时，内容可能不完整。

## 说明

- 按书名搜索时用真实浏览器（`RenderFetcher`，系统 Edge，headless）渲染本站搜索 `/S6/?searchkey=书名` 解析编号——这是最可靠的来源（本站自搜、结果准确）。站点搜索只对真实浏览器返回结果，脚本化 `requests` 会拿到空页；而站外引擎 Bing / DuckDuckGo 的 `site:linovelib.com` 经常限流、索引缺失或静默放宽 `site:` 操作符，仅作无浏览器环境的兜底。搜出多个候选时（可通过 TTY）会把书名和编号列出来让你选。若浏览器不可用，稳定做法是直接给出 `--novel 编号`。
- **搜索验证**：站点对站内搜索增加了图片验证码页（「搜索验证」，通过后 30 分钟内搜索免验证）。程序优先在后台用本地 ddddocr 自动识别并提交（识别结果限制为 4 位字母数字；错误/非法会自动换图重试，最多 4 次），日志会打印 `[搜索验证] 本地 OCR 第 n/4 次：xxxx`；全部失败才弹出可见的 Edge 窗口手动输入。同一出口 IP 在短时间内错误尝试过多会收到「验证码尝试次数过多，请 5 分钟后重试」临时锁定页：程序会把它显示为明确的锁定错误（不再误报「未找到」），等待冷却后自动恢复；期间可直接输入小说编号并点「搜索」载入卷列表下载。验证状态（cookie 与当时的 User-Agent）保存在 `_tmp_dl/browser_session/linovelib_state.json`，30 分钟内在 CLI / 启动器 / WPF 之间重启程序也可复用；过期后再次自动识别。直接给 `--novel 编号` 不经过搜索，不触发搜索验证。
- **人机阅读验证**：短时间大量读取章节后，章节页会返回图片验证码页（「人机阅读验证」）。下载过程中遇到时同样先在无头 Edge 中用本地 ddddocr 自动识别提交（最多 6 次，日志 `[人机阅读验证] 本地 OCR 第 n/6 次：xxxx`），通过后拿到的 `jieqiReaderVerified` cookie（24 小时有效，与 User-Agent 绑定）保存在 `_tmp_dl/browser_session/reader_session.json`，同一台机器继续下载会复用；自动识别不可用或 6 次都失败才弹出可见 Edge 窗口手动输入。若手动窗口被关闭或等待超过 180 秒，本次下载会停止并返回非 0，重新运行即可再次验证。
- **退出码**：全部成功为 0；有章节下载失败、EPUB 合成失败或人机阅读验证未完成时为 1；参数错误或书名解析失败为 2；安全取消为 130。
- **WPF 按编号载入卷列表**：在桌面界面输入纯数字编号（如 `1667`）后点击「搜索」，会直接读取该作全部卷并以卷名列出（共 32 项），可按书名点选目标卷行内的「下载」。手填「卷号」框时按卷标题里的实际卷号优先解析（如 `29` 即实际第 29 卷，`8.5` 即 8.5 卷），找不到再按目录位置回退（如 `32` 也能命中《29 Unital Ring Ⅷ》）；点卷行「下载」/勾选/全选仍按目录位置传参。书名搜索冷却期间也可用这条路径。
- **章节备用源（bilinovel）**：2026-12 起 `linovelib.com` 桌面版对《刀剑神域》等部分作品的全部章节返回 HTTP 200 的「沒有可閱讀的章節 內容可能審核未通過或需要足夠的權限」页面（不是验证码、重试无意义）。程序检测到该页面后自动切换到同站 `www.bilinovel.com`（带 `night=1` cookie 取完整正文与插图；其原始 HTML 段落后缀是乱序并含隐藏诱饵段），用无头 Edge 执行页面自带还原脚本、剔除 `transform: matrix(0,0,0,0,0,0)` / 不可见诱饵后按真序取正文；插图仍走 `img3.readpai.com` 下载。备用源自身若返回「人机阅读验证」，会同样用本地 ddddocr 识别、提交 `search_challenge/search_code` 并重试（最多 4 次），失败则明确报错而不写入空页。桌面版正常可读的作品不受影响。
- 章节存在分页（`第X页`），已自动合并为单个 EPUB 章节。
- 请遵守目标网站的使用规则与版权要求，并设置合理请求间隔。
- 网站页面或保护策略变化时，生成结果应先自行核验；本项目不保证第三方网站内容的完整性或顺序正确性。

## 免安装分发包

如果不想在目标机器上装 Python 和 .NET，可以用构建脚本产出**开箱即用**的分发包：

```powershell
powershell -ExecutionPolicy Bypass -File tools/build_dist.ps1
```

产物在 `dist/`，整个文件夹拷到任意 Windows 10/11 机器上双击「轻小说下载器.exe」即可，
目标机器**无需安装 Python、.NET SDK 或 Runtime，也无需联网装依赖**。命令行用法为
`dist\download.bat`。

分发包构成（约 336MB）：

| 部分 | 体积 | 说明 |
|---|---|---|
| `runtime/python/` | ~174MB | python.org 嵌入式 Python 3.10.11，含全部依赖 |
| 自包含 WPF 发布 | ~162MB | 含 .NET 运行时，故目标机器无需装 .NET |

几点设计说明：

- **不打包 playwright 浏览器**：正文抓取走系统 Edge（`channel="msedge"`），
  省下约 1.4GB。目标机器需有 Windows 自带的 Edge。
- **不使用 venv**：venv 的 `pyvenv.cfg` 硬编码基础解释器路径，且 `Lib/` 不含标准库，
  无法跨机器搬运。嵌入式包自带标准库，可整体拷贝。
- **与源码版零分叉**：数据目录、桥接协议、路径推导完全相同——分发版同样把结果写到
  其所在目录下的 `download/小说/`、`download/漫画/`。这是刻意的约束：项目早期曾因
  便携版使用独立数据目录导致行为不一致而移除该方案。
- 构建脚本幂等，可重复执行；`runtime/` 会复用，加 `-Force` 可强制重建。

脚本须以 UTF-8 with BOM 保存（Windows PowerShell 5.1 对无 BOM 的 `.ps1` 按 ANSI
解码，中文会乱码并导致语法错误），`tests/test_bundled_runtime.py` 已锁定该约定。

## 开发与验证

```bash
python -m pytest -q
```

多数测试使用本地夹具，不会下载小说内容；`test_volume_row_fields_match_the_csharp_dto` 会联网检查小说目录的桥接字段。

Windows 桌面桥接与控件事件另有运行时回归测试（需要 .NET 8 SDK 和 Python，使用隔离的本地测试进程）：

```powershell
dotnet run --project tests/bridge_runtime/BridgeRuntime.csproj -c Release
```

该测试覆盖重复下载拦截、取消与重新启动、搜索错误诊断、启动失败恢复，以及换书后清除旧卷列表。

`tests/test_bilibili_bangumi_rank.py` 保留尚未实现的独立番剧排名功能测试。
仅当 Python 导入路径中不存在 `bilibili_bangumi_rank` 模块时，该文件在收集阶段带原因跳过，
不会阻断小说与漫画测试；这不表示番剧排名功能已经实现或通过验证。
模块存在时会正常导入并收集原有测试；模块自身的导入错误（包括缺失依赖）仍会报错，不会被跳过。
可运行 `python -m pytest -q -rs` 查看具体跳过原因。
