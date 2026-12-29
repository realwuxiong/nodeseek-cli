# nodeseek-cli

轻量级、零第三方依赖（纯 Python 3 标准库）的 NodeSeek 论坛命令行 & 全屏交互工具（支持鼠标单击）。

## 核心特性

- **全屏交互界面（直接输入 `nodeseek` 或 `ns` 启动）**：
  - 首页与板块列表**默认直连主站全量列表**（支持 1~100 页翻页、置顶标记 `[顶]`、回复/浏览数统计与实时最后回复）。主站返回 HTTP 403 或要求验证时，改为显示公开 RSS 摘要，关键词仅筛选该摘要列表
  - 顶部状态栏实时显示 **登录状态**（用户名、等级、鸡腿数）与可点击的 **未读通知提醒徽标（`🔔 N未读`）**
  - 底部常驻 **输入框** + 输入 `/` 实时弹出 **斜杠命令补全菜单**
  - **方向键浏览**：`↑`/`↓`（及鼠标滚轮）选帖或滚动评论，`←`/`→` 首页切板块、帖子页翻评论页，`PgUp`/`PgDn` 或 `/next`、`/prev`、`/page` 跨页翻看，`Enter` 打开帖子或直接发表评论，`Tab` 自动补全命令或在帖子页选中楼层快速 `@回复`
- **通知中心 & 实时未读提醒**：支持查看 `@我`、`主题回复`、`私信 / 系统通知`，支持一键跳转至通知对应帖子及精确楼层、查看并回复私信对话、单条/分类/全部标记已读；TUI 内默认每 60 秒后台静默轮询未读数，收到新通知时在顶部徽标与状态栏实时高亮并触发终端响铃提醒（可用 `/notify bell` 开关），也支持命令行 `nodeseek notify watch` 持续监听与桌面提醒
- **看帖子 & 发新帖 & 发评论**：支持查看主楼及全部评论楼层、**Markdown 富文本终端渲染**（标题、粗斜体、删除线、行内代码、代码块边框、引用块、列表/任务列表、Unicode 表格、OSC 8 可点击链接与 `/jump?to=` 还原）与**原生终端图片协议高清看图**（自动检测 Kitty / iTerm2 / Sixel，不支持时回退链接；一键安装脚本默认自动安装 `Pillow` 解码 WebP/JPEG/GIF/PNG）；支持多页评论翻页、直接输入内容回车发表评论、回复指定楼层（`/reply #2 内容` 或按 `Tab` 选楼层）；支持发布新帖子（TUI `/new` 交互编辑器与命令行 `nodeseek new`，支持选板块、可见权限、Markdown 多行正文、文件/管道输入与 `$EDITOR` 外部编辑器）
- **每日签到 & 后台定时自动签到**：支持 `/checkin`（随机鸡腿）与 `/checkin fixed`（固定 5 鸡腿）；支持基于 `systemd timer` 的零常驻后台定时自动签到（默认每天北京时间 `00:00` + `0~30` 分钟随机延迟），TUI 内支持 `/autocheckin` 快捷查看与一键开关，所有本地日志总大小严格限制在 20 MB 以内
- **一键安装 & 更新检查**：提供 `install.sh` 一键安装/升级/卸载脚本（默认在隔离环境中自动安装 `Pillow` 以支持高清看图，也可加 `--no-pillow` 保持零第三方依赖），用 `ns update --check` 或 TUI 的 `/update` 手动检查更新，启动时的后台检查默认关闭
- **命令行子命令模式**：同样保留 `list` / `search` / `post` / `new` / `comment` / `notify` / `checkin` / `auto-checkin` / `update` / `whoami` / `watch` / `config`，方便脚本与定时任务调用

## 一键安装

支持 Linux / macOS：
- 本机已有 Python 3.10+ 时直接复用（0 额外 Python 下载）；
- 缺少或版本过低（如 Ubuntu 20.04 / Debian 11 / CentOS 7）或无 root 权限时，脚本会优先尝试系统包管理器，若仍不满足则自动安装隔离便携版 Python 到安装目录内（不修改系统自带 Python，卸载时一并清理）；
- **默认自动安装 `Pillow`**（优先安装到安装目录内的隔离 `.venv` 环境，不污染系统 Python，卸载时一并清理），开箱即支持 WebP / JPEG / GIF / PNG 原生终端高清看图；如不需要可附加 `--no-pillow` 参数保持纯标准库零依赖。

```bash
curl -fsSL https://raw.githubusercontent.com/realwuxiong/nodeseek-cli/master/install.sh | bash
```

或使用 `wget`：

```bash
wget -qO- https://raw.githubusercontent.com/realwuxiong/nodeseek-cli/master/install.sh | bash
```

升级与卸载：

```bash
nodeseek update --check                                                                                 # 检查是否有新版本
nodeseek update                                                                                         # 一键更新到最新版本
curl -fsSL https://raw.githubusercontent.com/realwuxiong/nodeseek-cli/master/install.sh | bash -s -- --uninstall          # 卸载程序与定时任务（保留本地配置）
curl -fsSL https://raw.githubusercontent.com/realwuxiong/nodeseek-cli/master/install.sh | bash -s -- --uninstall --purge  # 彻底卸载（含配置、Cookie、日志与缓存）
```

Git 安装的 `ns update` 会将安装目录中受 Git 管理的文件同步到远端分支，覆盖本地修改。开发时请先备份改动，或只运行 `ns update --check`。通过 pip 等包管理器安装的版本，请用原包管理器升级。

## 快速开始

### 1. 直接启动全屏交互界面（推荐）
<img width="1838" height="1042" alt="image" src="https://github.com/user-attachments/assets/905e8e35-660e-41b6-a0f2-c3eeb8ff7f9f" />


```bash
nodeseek   # 也可使用快捷命令 ns 或 nscli
```

#### 交互界面常用操作
- `↑` / `↓` / 鼠标滚轮：首页选择帖子；帖子页滚动正文与评论；命令菜单上下选择
- `←` / `→`：首页切换板块（全部/日常/技术/交易/测评/情报等）；帖子页切换上一页/下一页评论
- `Enter`：首页空输入打开选中帖子（有输入时按关键词搜索）；帖子页直接发送输入框中的评论
- `Tab`：斜杠命令自动补全；帖子页按 `Tab` 循环选中楼层并自动填入 `@作者 #楼层 `
- `Esc`：清空输入框 / 从帖子详情返回首页列表
- `Ctrl+R`：刷新当前列表或评论

#### 内置斜杠命令（输入 `/` 弹出实时菜单）
| 命令 | 说明 |
| --- | --- |
| `/new [板块]` | 打开发帖编辑器（选择板块与可见权限、多行 Markdown 或调用 `$EDITOR`、`/send` 发布） |
| `/edit [#楼层] [新内容]` | 编辑自己的帖子（改标题/正文/权限）或修改指定楼层评论（自动预填原 Markdown，支持 `$EDITOR`） |
| `/user [用户名或UID]` | 查看用户主页、资料、过往发帖与历史评论（也可直接单击列表/帖子中的用户名查看） |
| `/notify [at\|reply\|msg\|read\|bell]` | 打开通知中心（查看 `@我` / 主题回复 / 私信与系统通知、标记已读、开关响铃提醒） |
| `/checkin [fixed]` | 每日签到领鸡腿（加 `fixed` 为固定 5 鸡腿） |
| `/autocheckin [on\|off\|HH:MM]` | 后台定时自动签到快捷查看与开关（默认每天 00:00 + 0~30 分随机） |
| `/reply [#楼层] <内容>` | 在当前帖子发表评论（帖子页也可直接输入文字回车发送） |
| `/image [编号\|协议]` | 原生协议（Kitty / iTerm2 / Sixel）高清预览帖子图片，或切换图片协议（`auto/kitty/iterm2/sixel/off`） |
| `/login [Cookie或cURL]` | 导入登录凭证（支持直接粘贴浏览器 `Copy as cURL` 或 Cookie） |
| `/status` | 刷新并查看当前账号登录状态、等级与鸡腿 |
| `/cat <分类>` | 切换板块（如 `/cat tech`、`/cat 交易`、`/cat all`） |
| `/search [关键词]` | 调用官方 `/search` 全站搜索帖子（支持当前板块、排序与翻页；未登录回退本页筛选，留空清除） |
| `/open <ID或编号>[#楼层] [页码\|last]` | 直接打开指定帖子 ID（支持 `#楼层` 或 `last` 直达尾页） |
| `/op [on\|off\|next\|prev]` | 只看楼主开关（`/op next` 自动向后查找下一处楼主回复，也可直接点顶部 `[只看楼主]`） |
| `/floor <#楼层\|0\|last>` | 直达当前帖子指定楼层（如 `/f 88`、`/f #0`、`/f last`） |
| `/last` / `/first` | 直达尾页（帖子页自动定位最新楼层）/ 直达第 1 页顶部 |
| `/lottery` | 查看/刷新当前抽奖贴的开奖倒计时、参与人数、是否已参与及中奖名单 |
| `/page <页码>` | 跳转到指定页（首页列表翻页 / 帖子评论翻页） |
| `/next` / `/prev` | 下一页 / 上一页（首页列表或帖子评论均可） |
| `/theme [light\|dark\|auto]` | 切换白底/黑底/自动检测主题 |
| `/refresh` | 刷新当前列表或帖子评论 |
| `/history` | 查看本地签到记录 |
| `/update [now]` | 检查版本更新（`/update now` 一键更新到最新版） |
| `/back` | 返回上一级页面 |
| `/home [all]` | 一键直接回到主页列表（加 `all` 重置分类与搜索回第 1 页） |
| `/logout` | 清除本地 Cookie |
| `/help` | 查看快捷键与命令帮助 |
| `/exit` / `/quit` | 退出（首页也可直接输入 `exit`） |

### 2. 登录配置（签到、发表评论、显示登录状态）

1. 在浏览器打开 `https://www.nodeseek.com` 并登录。
2. 按 `F12` 打开开发者工具 -> `Network`，刷新页面，右键 `https://www.nodeseek.com` 主站页面请求 -> **Copy -> Copy as cURL (bash)**。
3. 在 `nodeseek` 交互界面中输入 `/login`，直接粘贴（支持多行粘贴）后按 `Enter` 即可自动提取 Cookie 和 User-Agent 并立即刷新顶部登录状态。
   也可以运行 `ns config import-curl`，粘贴后按回车，再按 `Ctrl+D`。终端会隐藏输入。程序只解析 Cookie 和 User-Agent，不执行粘贴的命令。

#### 登录信息和网络请求

- 完整 cURL 的请求地址必须与配置的主站同源，即协议、主机和端口一致。切换到其他来源时，请先退出登录并取消 `NODESEEK_COOKIE` 环境变量。主站的登录请求不会跟随跨站重定向，提交评论、签到等写入请求不会自动重定向。
- RSS、帖子图片和开奖使用的 drand 请求都不带论坛 Cookie、配置中的 User-Agent 或 Referer。请求 `https://cdn.nodeimage.com` 的图片时使用固定的通用浏览器 User-Agent。部分需要来源信息的图片可能无法预览。图片服务仍可看到访问的地址和来源 IP，主站也能通过网络和请求行为识别客户端。
- 启动 TUI 默认不访问 GitHub 检查更新。可用 `ns config set --update-check` 开启，也可用 `NODESEEK_UPDATE_CHECK=1` 临时开启。更新检查使用 `NodeSeek-Updater` 作为 User-Agent，不发送本机版本号或论坛登录信息。GitHub 仍可看到请求的仓库和分支。
- Cookie 保存在本地明文配置中，写入权限为 `0600`。用 `ns config path` 查看路径，`ns config show` 会隐藏 Cookie 值和代理密码。推荐使用交互式导入，避免 `--cookie` 的值出现在命令历史或进程参数里。
- `/logout` 会清除本地 Cookie，保留主题等偏好。如果在外部终端设置过 `NODESEEK_COOKIE`，请在该终端执行 `unset NODESEEK_COOKIE`，以免下次启动再次使用。

```bash
ns config set --no-update-check    # 关闭启动查更新，仍可手动检查
ns config set --notify-interval 0  # 关闭 TUI 未读通知轮询，默认每 60 秒一次
ns config set --image-protocol off # 关闭原生图片预览，保留链接
```

### 3. 非交互命令行用法（适合脚本/定时任务）

```bash
nodeseek list -c 交易 -s           # 查看交易区帖子及摘要
nodeseek search vps -c 交易        # 调用官方 /search 全站搜索交易区帖子（支持 -p 翻页与 --sort）
nodeseek post 1147531 -p 1         # 查看帖子详情与评论
nodeseek post 1147531 --only-op    # 只看楼主发言
nodeseek post 1147531 --last       # 直达帖子最后一页
nodeseek post 1147531 -f 88        # 直达 #88 楼所在页并高亮目标楼层
nodeseek new -c tech -t "标题" "Markdown正文"  # 发布新帖子（支持 -f 文件.md / --editor / --rank 1）
nodeseek edit 1147531 -e           # 用 $EDITOR 编辑自己的帖子（支持 -t 改标题 / -r 改权限 / --file）
nodeseek edit 1147531 -f 2 "修改后的评论"  # 修改自己在 2 楼发表的评论（留空配合 -e 打开外部编辑器）
nodeseek comment 1147531 前排支持  # 发表评论
nodeseek comment 1147531 同意 -f 2 # 回复 2 楼（自动 @作者 #2）
nodeseek notify                    # 查看通知中心（@我 / 主题回复 / 私信与系统通知）
nodeseek notify -u                 # 仅查看未读通知
nodeseek notify talk 5230          # 查看系统通知（UID 5230）或指定用户私信对话
nodeseek notify send 12345 你好    # 给指定 UID 发送私信
nodeseek notify read all           # 将全部通知标记为已读（也支持 at / reply / message）
nodeseek notify watch --desktop    # 后台实时监听新通知（终端响铃 + 桌面通知提醒）
nodeseek whoami                    # 查看当前登录状态与鸡腿
nodeseek user spiritnet            # 查看指定用户的资料与过往发帖（加 -t comments 查看历史评论）
nodeseek checkin                   # 每日随机鸡腿签到
nodeseek checkin --fixed           # 每日固定 5 鸡腿签到
nodeseek auto-checkin enable       # 开启后台定时自动签到（默认每天 00:00 + 0~30分随机）
nodeseek auto-checkin status       # 查看后台自动签到状态、下次执行时间与日志占用
nodeseek auto-checkin logs         # 查看本地签到日志（总日志限制 20MB）
nodeseek auto-checkin disable      # 关闭并移除后台定时任务
nodeseek update --check            # 检查是否有新版本
nodeseek update                    # 一键更新到最新版本
nodeseek watch -c trade -k 绿云    # 监控新帖
```

## 开发验证

在仓库根目录使用 Python 3.10 或更新版本运行测试。网络请求测试使用本机临时 HTTP 服务和模拟响应，无需配置论坛账号。

```bash
python3 -m unittest discover -s tests
bash -n install.sh
```
