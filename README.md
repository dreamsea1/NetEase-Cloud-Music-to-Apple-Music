# 红心搬运 · 网易云音乐 → Apple Music
# 实际使用遇到的问题：网易云音乐的名字与Apple Music的名字不一样可能会搜索不到
把网易云音乐「我喜欢的音乐」里的红心歌曲，逐首匹配到 Apple Music 曲库，并在你的 Apple Music 资料库中创建一个歌单。

- **零第三方依赖**：只需要 Python 3.10+，不需要 `pip install` 任何包。
- **本机网页界面**：粘贴两段登录凭证，读取红心、逐首匹配、人工确认、写入歌单，全程点鼠标完成。
- **可解释的匹配**：按标题/别名、艺人、时长、专辑、版本标记综合打分；Live、伴奏、Remix、翻唱、其他语言版等不会被静默混用。
- **人工兜底**：待确认歌曲可逐首从候选里选，也可改搜索词重新搜索；未匹配歌曲可以手动搜索后加入。
- **断点续写**：匹配到一半遇到限流或断网，重试会从断点继续；写入歌单中途失败，会记住歌单 ID，再次写入只补缺失歌曲，不重复添加。
- **不下载、不解锁版权**：只做曲目匹配与歌单写入，不下载音频，也不绕过 VIP 或地区版权限制。

> 这是个人自用工具，使用网易云音乐网页端和 Apple Music 网页播放器所用的接口。Apple 的网页令牌路径属于社区做法，不是 Apple 官方支持的接入方式；如果 Apple 调整前端结构，需要更新程序。详见文末「验证范围与限制」。

---

## 快速开始

环境要求：Windows 10/11、macOS 或 Linux，**Python 3.10 或更高版本**（开发环境为 Windows + Python 3.13）。

### 方式一：双击启动（Windows）

双击 `start.bat`。它会启动本机服务并自动打开浏览器，地址形如 `http://127.0.0.1:8765/`。关闭黑色命令行窗口即退出程序。

### 方式二：命令行启动

```bash
cd netease-to-apple
python run.py
```

不带参数运行等价于 `python run.py web`。常用参数：

```bash
python run.py web --port 9000      # 指定起始端口；被占用时自动尝试后续端口
python run.py web --no-open        # 不自动打开浏览器
python -m netease_to_apple         # 也可以作为模块运行
```

> 服务只监听 `127.0.0.1`，不会暴露到局域网；每次启动生成一个随机接口令牌，页面脚本通过它访问本机接口。

---

## 第一次使用：准备两段凭证

程序不需要你的账号密码，只需要两段从已登录浏览器里复制出来的登录凭证。它们只保存在你的电脑上。

### 1. 网易云音乐 Cookie

1. 用电脑浏览器打开 `https://music.163.com` 并登录。
2. 按 `F12` 打开开发者工具，切到 **Network（网络）**，刷新页面。
3. 点任意一条发往 `music.163.com` 的请求，在 **Request Headers** 里找到 `Cookie:`，复制整行的值（必须包含 `MUSIC_U=...`）。
4. 也可以到 **Application（应用程序）→ Cookies → `https://music.163.com`**，只复制 `MUSIC_U` 那一项的值。

程序接受以上两种粘贴方式，并会自动补全 `os=pc` 等参数。UID 不需要填写，会由 Cookie 自动识别。

### 2. Apple Music 的 `media-user-token`

1. 用电脑浏览器打开 `https://music.apple.com`，登录你的 Apple ID（含双重认证）。账号需要能正常使用 Apple Music 资料库。
2. 按 `F12` 打开开发者工具，切到 **Application（应用程序）→ Cookies → `https://music.apple.com`**。
3. 找到名为 **`media-user-token`** 的一行，复制它的 **Value（值）**。
4. 或者在 Network 里点一条 `amp-api` 请求，从 Request Headers 里复制 `media-user-token` 的值。

不要把 `devToken` 当成 `media-user-token`：前者是网页播放器的开发者令牌，后者才是你个人音乐库的钥匙。`media-user-token` 约 6 个月有效，过期后重新复制一次即可。

### 3. 在网页界面里完成四步

1. **连接账号**：把上面两段凭证分别粘贴到「网易云音乐」和「Apple Music」输入框，点击 **保存并读取红心歌曲**。成功后输入框会清空，只显示「已保存，留空保持不变」，凭证不会回显到页面上。
2. **读取并匹配**：确认读取到的红心歌曲数量，点击 **开始匹配 Apple Music**。程序会逐首在 Apple Music 曲库中搜索候选并打分（默认每首间隔约 0.3 秒）。
3. **确认结果**：
   - **自动匹配**（绿色）：高置信度，已经自动选中；
   - **待确认**（黄色）：需要你从下拉框里选一个版本，或者点 **全部采纳建议** 一次性选中所有建议版本；
   - **未匹配**（灰色）：没有找到候选，可以点「手动搜索」，换成更短的关键词（例如只留歌名和歌手）再搜；
   - 任意一行都可以点 **换词搜索** 改用其它关键词；下拉框选「不添加」即跳过这首歌。
4. **写入歌单**：填写歌单名称（默认带当天日期）和可选描述，点击 **创建 Apple Music 歌单**。成功后页面会显示写入数量、歌单 ID 和打开链接。新歌单同步到手机或其它设备可能需要几十秒到几分钟。

---

## 匹配规则

每一首候选歌曲都会得到一个 0–100 分的可解释评分：

| 维度 | 最高加分 | 说明 |
|---|---:|---|
| 标题 / 别名 | 60 | 比较时忽略大小写、重音符号、标点、括号内容和空格；会同时使用网易云的译名/别名（`tns`、`alia`） |
| 艺人 | 28 | 支持多位艺人、`&`/`,`/`、`/feat.` 等写法；主艺人与合作艺人分别计分 |
| 时长 | 15 | 差值越小越高；相差超过 15 秒开始扣分，超过 40 秒重扣 |
| 专辑 | 8 | 专辑名一致或互相包含时加分，用来区分精选集、现场专辑 |
| 版本标记 | 奖励 / 最高扣 24 | Live、现场、演唱会、伴奏、纯音乐、Remix、DJ 版、Acoustic、Demo、Cover、加速/降速、其他语言/人声版等；`Remastered` 重制版额外标记不扣分 |
| Part/篇章编号 | 奖励 / 最高扣 20 | `Pt. 1` 与 `Pt. 2`、`第一部` 与 `Part 1` 会单独比较，不会把续篇当成同一首 |

**自动匹配（高置信度）必须同时满足**：

- 标题（或别名）标准化后完全一致；
- 艺人一致，或艺人相似度 ≥ 85%；
- 时长差 ≤ 8 秒；
- 没有任何版本标记冲突（Live、伴奏、Remix、翻唱、语言版、Part 编号等）；
- 总分 ≥ 80。

其余情况会进入 **待确认**，由你决定；明显不靠谱的候选进入 **未匹配**，不会自动选中。

**已知限制**：

- Apple Music 曲库没有的歌曲（地区版权、下架、独立音乐等）只能标为未匹配，程序无法凭空创建曲目。
- 艺人名跨语言转写（例如网易云写「周杰伦」而某个地区曲库写「Jay Chou」）可能只能进入待确认；此时手动选一下即可。
- 网易云返回的时长与 Apple 曲库版本略有差异很常见；只要版本标记一致，通常仍能自动匹配。
- 匹配完全基于元数据，不分析音频指纹；极端情况下同歌名、同艺人、同时长的不同录音可能仍需你扫一眼确认。

---

## 限流与断点续写

- **匹配阶段**：每完成一首就把进度写入计划（网页界面存在内存中，CLI 写入计划文件）。遇到 429 限流、断网或手动取消后，已完成的候选和你的手动选择都会保留；再次点击匹配会跳过已完成歌曲，只补缺失部分。
- **写入阶段**：Apple Music 每批最多 100 首。程序把首批 100 首随「创建歌单」一起提交，其余分批追加。如果中途失败：
  - 网页界面会出现黄色提示，记住已创建的歌单 ID；再次点击 **继续写入剩余歌曲** 会先读取该歌单已有曲目并跳过，只补写缺失歌曲。
  - 命令行会打印可直接复制执行的续写命令（带 `--playlist-id`）。
  - 如果「创建歌单」这一步本身就因网络超时失败，Apple 服务端可能已经创建成功；请先到 Apple Music 里确认是否已有同名歌单，再决定是否重试，避免重复创建。
- 网页播放器开发者令牌的配额是共享的。大量匹配时如果遇到 `429`，请等待约 1 小时再继续，不要高频重试。若你有自己的 Apple MusicKit 开发者令牌，可通过环境变量 `NTA_APPLE_DEVELOPER_TOKEN` 使用独立配额。
- Apple 限制只有创建该歌单的客户端才能通过接口修改它，因此 `--playlist-id` 主要用于续写**由本工具创建**的歌单；拿它去改你在 iPhone 上手动创建的歌单大概率会得到 403。

---

## 命令行用法（可选）

网页界面是推荐入口；也提供无界面命令，方便脚本化或排查问题。`plan` 生成计划文件（只读），`apply` 才真正写入 Apple Music。

```bash
# 查看本机凭证和令牌状态（不显示密钥）
python run.py status

# 读取红心并匹配，生成 transfer-plan.json（不写入歌单）
python run.py plan \
  --netease-cookie "MUSIC_U=...; __csrf=..." \
  --apple-token "<media-user-token>" \
  --out transfer-plan.json

# 或者凭证通过环境变量传入；--save 可把凭证保存到本机配置
export NTA_NETEASE_COOKIE="MUSIC_U=...; __csrf=..."
export NTA_APPLE_MUSIC_USER_TOKEN="<media-user-token>"
python run.py plan --save

# 先看看计划摘要和预览；确认后再写入
python run.py apply --plan transfer-plan.json --name "我的网易云红心" --yes

# 自动采纳所有“待确认”歌曲的建议版本，再写入
python run.py apply --plan transfer-plan.json --name "我的网易云红心" --accept-review --yes
```

`plan` 的其它参数：

| 参数 | 说明 |
|---|---|
| `--refresh` | 忽略已有计划，全部重新匹配 |
| `--delay 0.3` | 每两次 Apple 搜索的间隔秒数 |
| `--uid` | 手动指定网易云 UID（通常不需要） |
| `--developer-token` | 手动指定 Apple 开发者令牌 |
| `--save` | 把本次使用的登录凭证保存到本机配置 |

`plan` 会把进度逐首保存到计划文件；中途按 `Ctrl+C` 或遇到限流后，重新执行同一条命令会接着跑，已做的选择不会丢失。计划文件包含你的红心歌单信息，已在 `.gitignore` 中排除。

网页界面里才能逐首人工选择候选、改搜索词；命令行默认只自动选中高置信度结果，`--accept-review` 可批量采纳建议。

---

## 环境变量

| 变量 | 作用 |
|---|---|
| `NTA_NETEASE_COOKIE` | 网易云 Cookie（含 `MUSIC_U`），优先于配置文件 |
| `NTA_NETEASE_UID` | 网易云 UID（可选，通常自动识别） |
| `NTA_APPLE_MUSIC_USER_TOKEN` | Apple `media-user-token` |
| `NTA_APPLE_DEVELOPER_TOKEN` | 自定义 MusicKit 开发者令牌；不设置时自动从 `music.apple.com` 网页播放器脚本中获取 |
| `NTA_CONFIG_DIR` | 覆盖配置文件目录（测试或便携使用时有用） |

---

## 配置、凭证与安全

- 默认配置文件位置：
  - Windows：`%APPDATA%\netease-to-apple\config.json`
  - macOS / Linux：`~/.config/netease-to-apple/config.json`
- 只有在勾选 **在本机记住登录凭证**（网页界面默认勾选）或命令行加 `--save` 时，Cookie 和 `media-user-token` 才会写入配置文件；取消勾选会移除已保存的登录凭证。未保存时，凭证只留在当前进程的内存里。
- 写入使用临时文件 + 替换，创建时尽量设置 `0600` 权限。Windows 上 `%APPDATA%` 目录本身按用户隔离；请不要把配置文件复制到共享目录或提交到 Git。
- 网页界面不会回显密钥；`/api/state` 只返回「是否已配置」等状态。页面配置了 `no-store`、`nosniff`、`X-Frame-Options: DENY` 和 CSP，并且每个 `/api/*` 请求都要校验随机 `X-API-Token`。
- 点击 **清除凭证** 会清空内存和配置文件里的登录凭证，以及当前读取/匹配结果。
- 程序只会访问：`music.163.com`、`music.apple.com`（获取网页开发者令牌）、`amp-api.music.apple.com`（Apple Music API）。没有遥测、统计或第三方服务。

---

## 项目结构

```text
netease-to-apple/
├── run.py                     # 启动入口
├── start.bat                  # Windows 双击启动
├── pyproject.toml             # 可选：pip install -e . 后可用 netease-to-apple 命令
├── netease_to_apple/
│   ├── cli.py                 # 命令行：web / plan / apply / status
│   ├── config.py              # 配置读写、Cookie/Token 格式清洗
│   ├── http.py                # 标准库 HTTP 封装（gzip、超时、幂等重试）
│   ├── netease.py             # 网易云：账号校验、红心歌单、歌曲详情
│   ├── apple.py               # Apple：网页开发者令牌、目录搜索、歌单写入
│   ├── matching.py            # 打分与版本/Part 规则、别名匹配
│   ├── transfer.py            # 匹配计划、断点续跑、分批写入
│   ├── web.py                 # 本机 HTTP 服务与任务状态机
│   └── webui.html             # 单页前端（无外部依赖）
└── tests/                     # 88 个 unittest（全部使用假服务，不访问网络）
```

---

## 测试与验证范围

```bash
python -m unittest discover -s tests -t . -v
```

开发过程中做过以下验证：

- **实时只读验证**（2026-12-17）：
  - 从 `music.apple.com` 当前前端脚本中成功提取 `AMPWebPlay` 开发者令牌，并用它调用 Apple 目录搜索；
  - 用公开的「我喜欢的音乐」歌单验证了网易云歌单定位、`trackIds` 顺序读取、批量歌曲详情解析；
  - 用真实候选跑了多组匹配（含 Live、伴奏、翻唱、重制、别名等场景），确认 studio 版不会被 Live 候选替换。
- **自动化测试**：88 个单元测试覆盖打分规则、Cookie/Token 清洗、Apple 请求与错误映射、令牌刷新、分批写入、断点续写、Web 接口与完整状态流。
- **浏览器端到端检查**：用无头 Edge 实际打开本机页面，走通「填凭证 → 读取 → 匹配 → 手动选择 → 自定义搜索 → 全部采纳 → 创建歌单」以及「写入中途 429 → 继续写入不重复」的界面流程（上游服务为假数据）。
- **未验证的部分**：当前环境没有真实的 Apple Music 账号凭证，因此 **`POST /v1/me/library/playlists` 和追加曲目没有对真实 Apple 账号执行过**；实现依据官方 API 契约、公开实测资料和假服务测试。首次真实使用时请先看一眼结果；若 Apple 调整了写入接口，按报错信息调整即可。

---

## 常见问题

**提示「网易云 Cookie 无效或已过期」**
Cookie 过期或复制不完整。重新登录 `music.163.com`，从请求头复制整段 Cookie，确认其中包含 `MUSIC_U=...`。

**提示「Apple Music 登录凭证无效或已过期」**
`media-user-token` 过期（约 6 个月）或复制成了 `devToken`。重新在 `music.apple.com` 登录并复制 `media-user-token` 的 Value。

**提示无法从 music.apple.com 获取网页播放器令牌**
网络无法访问 `music.apple.com`，或 Apple 调整了前端脚本。稍后重试；如有自己的 MusicKit 开发者令牌，可设置 `NTA_APPLE_DEVELOPER_TOKEN` 绕过自动抓取。

**匹配到一半 429 了怎么办？**
等约 1 小时后再点「继续匹配剩余 N 首」。进度和手动选择都在，不会从头开始。

**歌单显示创建成功，但手机上还没有？**
Apple 的新歌单同步有延迟，等几十秒到几分钟，在 Apple Music App 的「资料库 → 歌单」里下拉刷新。

**为什么有些红心歌曲没进歌单？**
可能是 Apple Music 曲库没有该版本、账号地区无版权，或歌曲处于「待确认 / 未匹配」而你没有选择它。可以在界面里手动搜索候选。

**端口被占用？**
程序会从 8765 起自动尝试后续端口；也可以在 `python run.py web --port 9000` 指定起始端口。

**怎么彻底卸载？**
删除项目文件夹，并删除 `%APPDATA%\netease-to-apple`（macOS/Linux 为 `~/.config/netease-to-apple`）下的配置文件即可。

---

## 使用须知

- 本工具仅供个人学习与自用，请遵守网易云音乐、Apple Music 的服务条款；不要用于商业分发或批量账号操作。
- 登录凭证等同于你音乐库的读写权限，请勿截图分享、发给他人或提交到代码仓库。
- 程序不会下载歌曲、解除 VIP/地区限制，也不会修改你的红心列表；它只读取红心，并在你的 Apple Music 资料库中创建/追加歌单。
