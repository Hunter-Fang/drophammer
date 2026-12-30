# 大锤追更 DropHammer — 飞牛 fnOS 夸克网盘自动追新 / 自动转存

**关键词**：飞牛 fnOS · fnOS 夸克网盘 · 夸克自动转存 / 夸克自动追更 · 豆瓣 ID 追剧 · 只看增量集数 · 夸克资源搜索 · NAS 本地下载 · FPK 应用 · 免 Docker

装在飞牛 fnOS 上的个人追更工具：**录入豆瓣影音 ID → 自动找夸克资源 → 对比你网盘里已有的集数 → 只把缺失的增量转存进夸克 → 再下载到 NAS 本地**。一个页面管完，原生 FPK 安装，不需要 Docker，不需要 Agent / LLM。

**📦 下载**：[最新 Release](https://github.com/Hunter-Fang/drophammer/releases/latest) → `com.drophammer.app-<版本>-x86.fpk`，安装步骤见下方「安装（飞牛 fnOS）」。

> 仅用于个人管理你有权保存的内容。不内置、不提供任何影视资源；搜索站是第三方站点，已内置低频限速。

---

## 功能

| 模块 | 说明 |
| --- | --- |
| 夸克绑定 | 夸克 App 扫码或粘贴浏览器 Cookie；自动补全网页会话（`__puus`），失效会提示重绑 |
| 豆瓣解析 | 输入豆瓣 ID 或条目链接（PC 条目页、移动端 App 分享链接都支持），自动带出片名 / 年份 / 类型 / 集数与**封面**，生成关键词与目标目录；已有追更会自动补封面 |
| 追更列表 | 一个追更 = 一部片子（目标目录、关键词、筛选词、清晰度偏好、间隔、自动转存开关） |
| 资源发现 | 第三方搜索站找夸克分享 → 过滤（关键词/年份/包含/排除词）→ 按“补缺能力 + 画质”排序 → 读取分享目录树 |
| 增量只补缺 | 读网盘目标目录已有文件解析已存集号，只转存缺失集；已存 1~3 集就只补 4~28 |
| 多季识别 | 已存判断按**完整相对路径**解析，`Season 2/EP05.mkv`、`第二季/第05集.mkv` 都能认成 S02E05 |
| 同集多版本去重 | 分享里同集有 DV / HDR / 1080P 多版本时只选一套（版本目录整体择优，可设画质偏好） |
| 多候选补齐 | 单个分享覆盖不全时按补缺能力合并第二、第三个分享 |
| 全自动下载 | 分片大小、并发连接数全部按文件大小自动计算，用户不用管；支持 100GB+ 大文件、断点续传、失败/取消/重启后自动续传 |
| 下载管理 | 实时速度与剩余时间、重试 / 取消 / 全部取消 / 清空记录、同名处理、限速、时段、硬盘预留 |
| 分类与目录 | 单一追更根目录（默认 `/自动追更`），新追更保存到 `根目录/片名 (年份)`；本地映射为 `<本地下载目录>/片名 (年份)` |
| 删除追更 | 四选一：仅删云盘目录 / 仅删 NAS 本地目录 / 全部删除 / 仅删追更记录 |
| 日志与诊断 | 顶部「日志」：运行环境/版本/磁盘占用/Cookie 状态信息卡 + 按分类、级别筛选 + 搜索 + 清空 + 下载诊断包（txt） |
| 运行记录 | 每次预览/追更完整回放：搜索条数、候选、补缺计算、将转存与已转存文件、失败原因、扫描日志 |
| 界面 | 响应式单页，手机可用；吉祥物「锤锤」出现在顶栏、空状态、加载失败与巡检中；飞牛桌面图标点击后用浏览器新标签页打开 |

---

## 界面与设计系统

界面按一套 token 体系搭起来，不靠零散魔法数字：

- **间距**：只用 `--s-1 … --s-12`（4/8/12/16/20/24/32/40/48）九个档位，卡片、弹窗、表单共享同一条左基准线；业务样式里不再出现裸写 px。
- **颜色**：中性阶承担 85% 以上面积；全站只有一个强调色（锤橙 `--accent`），每屏只出现在主焦点（主按钮、进度条、吉祥物）；状态色一律「浅底深字」，只出现在状态位置；追更类型用三个独立的分类色图标（剧集 / 电影 / 动漫）。
- **品牌**：自绘吉祥物「锤锤」（锤头 + 锤柄 + 一对叶形眼睛），不是通用图标方块；字标用小写 `drophammer`。
- **图标**：自绘语义图标，统一 24 网格 / 1.6 描边，不用默认图标库平铺。
- **动效**：150–200ms、ease-out，只做反馈与层级切换；`prefers-reduced-motion` 下吉祥物只画静帧。
- **信息架构**：设置按「追更 / 本地下载」折叠分组，每组带一句说明；导航带数量；下载页只有一个视觉焦点（当前总速度或排队数），其余指标降为次要。

吉祥物的做法借鉴了 [bloub](https://github.com/jeremy-prt/bloub)：身体是一条闭合轮廓，眼睛是 `<mask>` 上的两个洞（会被轮廓自然裁切），整只吉祥物是时间的纯函数——静止时的生命感只来自视线漂移与眨眼，不做漂浮。轮廓、配色与表情是本项目自己设计的。

## 安装（飞牛 fnOS）

1. 到 [Releases](https://github.com/Hunter-Fang/drophammer/releases/latest) 下载 `com.drophammer.app-<版本>-x86.fpk`（x86_64 架构，别的架构需自行换 arm64 运行时重打）。
2. 飞牛「应用中心 → 右上角设置/更多 → 手动安装应用」→ 选择 fpk → 选择存储空间 → 安装。
3. 完成后桌面出现「大锤追更」图标，点开浏览器打开 `http://<NAS>:8668/`。

说明：

- 包内自带 Python 3.12 运行时与依赖，**不依赖 NAS 的 Python/pip/Docker/外网**；数据在应用专属目录（`/vol{n}/@appdata/drophammer`），卸载时选择保留即可保留账号与记录。
- 端口固定 **8668**（`manifest.service_port`，启动前检查占用）。
- GitHub Release 上的是**未签名包**，手动安装可用；提交应用中心上架的**签名包**用 `build_fpk.py --signed` 产出（需先 `fnpack cert import`）。
- 最低系统版本声明为 fnOS `1.1.3100`（开发设备为 fnOS 1.2.1202 / x86_64）。
- 应用以专用低权限用户运行；读取本地目录需要你在「应用中心 → 大锤追更 → 应用设置 → 授权目录」里授权，**授权后重启一次应用**生效。

---

### 历代包名与数据迁移

应用唯一标识（manifest 的 `appname`）决定安装目录和数据目录，改名等于换了一个应用——**数据不会自动继承**。历史上有三个标识：

| 版本 | appname | 数据目录 |
| --- | --- | --- |
| v1.0.0（追更） | `zhuigeng` | `/vol{n}/@appdata/zhuigeng` |
| v1.1.0 ~ v1.1.2 | `drophammer` | `/vol{n}/@appdata/drophammer` |
| 上架版（应用中心） | `com.drophammer.app` | `/vol{n}/@appdata/com.drophammer.app` |

把旧数据接到新版本：

1. 在飞牛里停掉旧版，用 SSH 或文件管理把旧数据目录里的 `data.db` 复制到一个新应用读得到的位置（例如本地下载目录）。
2. 装好新版本，进「设置 → 数据与备份」，在「从备份恢复」里填这个路径，点恢复。追更计划、转存记录、下载记录、设置和夸克绑定都会回来。
3. 确认无误后卸载旧版。

（旧版如果是 Docker 跑的，环境变量 `ZHUIGENG_*` 仍然兼容，数据目录不变，直接换镜像即可。）

## 快速上手

1. **绑定夸克**：右上角账号按钮 → 扫码（推荐）或粘贴浏览器 Cookie。
3. **添加追更**：点「添加追更」→ 填豆瓣 ID（如 `36678425`）→ 点「解析」→ 自动填好片名/年份/类型/关键词/目标目录（`/自动追更/新聊斋 (2026)`）→ 保存。
4. **先预览**：在追更列表点「预览」，看结果页的“已存 / 缺 / 本次将补”和将转存清单；确认后点「追更」真正转存。
5. **配置本地下载（可选）**：设置 → 本地下载 → 选本地目录（只列出应用已授权目录）→ 保存。然后可在追更卡片点「下载」，或在设置里打开「转存成功后自动下载到本地」。
6. **下载**：「下载」页看总速度、每个任务的进度 / 实时速度 / 剩余时间；失败可重试；右上角可全部取消或清空记录。

---

## 工作流程

```
① 搜索      关键词（片名/别名）→ 第三方搜索站（quark / 最新 / 精确；全局限速 ~1.3s/请求）
② 过滤粗排  标题包含关键词；年份匹配；包含/排除词；按标题进度与时间排序，取前 N 个候选
③ 读分享   拿到夸克分享链接 → 匿名读取分享目录树（递归、分页、跳过广告文件）
④ 读已有   读夸克目标目录文件「相对路径」→ 解析已存集号（目录名带季号）；目标目录不存在按空目录起算
⑤ 规划     按集号单元（SxxEyy / 电影 MOVIE）算差集；版本目录择优去重；多候选合并；单次上限截断
⑥ 转存     自动建目录 → 按分享内父目录分组调用夸克转存 → 轮询任务 → 记 saved_items
⑦ 下载     （可选）列出夸克目标目录里本地还没有的文件 → 自动分片并发下载到本地 → 记 downloads
⑧ 记录     本次详情写 runs，关键事件写 logs；更新追更状态
```

### 下载引擎（为什么不用你配分片）

夸克 CDN 对单条 Range 请求的跨度很敏感（2026-12 实测 2.2~2.4GB 文件）：每段约 540MB / 450MB 时单连接被压到 ~100KB/s，每段 ≤388MB 才恢复正常。所以：

- 每段目标 **300MB**、硬上限 **350MB**，任何文件大小都不会突破；
- ≤16MB 的小文件走单连接（连接开销大于收益）；中大文件尽量凑够 8 段吃满带宽；
- **段数没有上限**：200GB 的电影会拆成约 683 段排队，但同时最多开 12 条连接（多文件同时下载时全进程共享 24 条预算），不会把 CDN 打成 429；
- **断点续传**：分段进度写进 `<文件>.part.json`，取消 / 失败 / 应用重启后重试都从断点继续，不会重下几百 GB；
- 服务端不支持 Range、忽略 Range（回 200）或返回 416 时自动降级成单连接；
- 直链需要完整网页会话（`__pus` + `__puus`）：扫码换票后自动补请求，旧绑定也会在下载前自动续签；遇 412/403 自动续签并重取直链重试一次。

用户侧只有这几个可选项：本地目录、同名处理、是否自动下载、同时下载文件数（默认自动）、总限速、硬盘预留、重试、时段。

---

## 设置项

| 分组 | 项 | 默认 |
| --- | --- | --- |
| 追更 | 追更根目录（夸克） / 默认巡检间隔 / 抓取页数 / 扫描分享数 / 候选上限 / 单次转存上限 / 默认排除词 / 自动建目录 / 年份严格匹配 / 新追更默认自动转存 | `/自动追更`、360 分钟、2、6、4、30、`预告,花絮,解说,速看,片段,片花`、开、开、关 |
| 本地下载 | 本地下载目录（须在应用已授权目录内） | 未设置 |
| | 同名文件处理：跳过 / 覆盖 / 保留两者自动改名 | 跳过 |
| | 同时下载文件数：自动 / 1~4（自动 = 1 个任务时 1、多文件大体积 2、多个小文件 3） | 自动 |
| | 硬盘预留空间（GB，低于该值+文件大小停止下载，0 关） | 10 |
| | 总下载限速（MB/s，0 不限） | 0 |
| | 网络重试次数 / 重试间隔（秒） | 5 / 15 |
| | 仅指定时段下载（`HH:MM-HH:MM`，支持跨午夜，空=全天） | 全天 |
| | 转存成功后自动下载到本地 | 关 |

分片大小、分段数、并发连接数**没有设置项**——全部自动。

环境变量（本地/Docker 跑时用；FPK 内由启动脚本自动设置；v1.0.0 用的 `ZHUIGENG_*` 前缀仍然兼容）：

`DROPHAMMER_DATA_DIR`（数据目录）、`DROPHAMMER_HOST` / `DROPHAMMER_PORT`（默认 `0.0.0.0:8668`）、`DROPHAMMER_SCHEDULER`（0 关调度）、`DROPHAMMER_SEARCH_MIN_INTERVAL`（默认 1.3s）、`DROPHAMMER_QUARK_MIN_INTERVAL`（默认 0.35s）、`DROPHAMMER_LOCAL_ROOTS`（本地开发模拟“已授权目录”）、`DROPHAMMER_TRUSTED_ORIGINS`（反代后浏览器域名与后端 Host 不一致时，把对外的 `域名:端口` 填进来，逗号分隔，否则写操作会被跨站保护拦掉）。

运维级调参（一般不用动）：`DROPHAMMER_SEGMENT_BYTES`（每段目标，默认 300MB）、`DROPHAMMER_SEGMENT_MAX_BYTES`（硬上限，默认 350MB）、`DROPHAMMER_MIN_SEGMENTS`（尽量凑的段数，默认 8）、`DROPHAMMER_SINGLE_STREAM_BYTES`（单连接阈值，默认 16MB）、`DROPHAMMER_FILE_CONNS`（单文件连接上限，默认 12）、`DROPHAMMER_TOTAL_CONNS`（全进程连接预算，默认 24）。

---

## 数据与备份

追更计划、转存记录、下载记录和设置都在 `data.db` 里。为了让「卸载 → 重装」「升级」「换盘」之后能接着用，做了三件事：

- **自动快照**：启动时、以及卸载前 / 升级前（fnOS 钩子）各打一份快照，每个位置滚动保留最近 5 份。快照用 SQLite 在线备份生成，是自包含的单文件。
- **两个位置**：① 应用数据目录内的 `backup/`（升级、回滚兜底）；② 本地下载目录下的 `.drophammer/backup/`——媒体目录不会被卸载删掉，所以重装后还能接回来。没设置本地下载目录时只有 ①。
- **自动接回**：启动时发现库是空的（全新安装），就按时间倒序找有效快照，也会看历代应用名（`zhuigeng`、`drophammer`）的 appdata 和所有已授权目录，找到就自动恢复，并在「追更」页顶部提示。

手动操作在「设置 → 数据与备份」：立即备份、导出备份文件、查看快照列表并恢复、或者直接填一个旧 `data.db` 的路径恢复。恢复前会自动给当前数据再打一份回退快照；恢复会拒绝「不是本项目的库」和损坏的文件，有巡检或下载在进行时也会拒绝。

**凭证不外流**：写在应用数据目录之外的快照和导出文件会抹掉夸克 Cookie，恢复后需要重新扫码绑定；应用数据目录内的快照保留绑定。

已经下载到本地的文件和没下完的 `.part` 断点都在媒体目录里，卸载应用不会动它们——接回下载记录后会自动从断点续传。

## 交互体验

- **命令面板**：⌘K / Ctrl+K（或顶栏「命令」）唤起，模糊搜索（支持跳字，如「天追」命中「追更《天赋》」），
  分组列出页面、每部追更的预览/追更/下载/编辑、常用操作与外观切换；↑↓ 选择、↵ 执行、Esc 关闭，
  带 `aria-combobox` / `listbox` 语义。
- **深浅色主题**：顶栏一键切换，「设置 → 外观」可选跟随系统 / 浅色 / 深色；图表配色跟着主题走。
- **数据可视化**（ECharts）：下载页有速度曲线与任务状态环图，运行记录页有巡检结果分布与各剧已存集数。
- **动效**：列表入场、数字滚动、按钮按压反馈；全部遵循 150–250ms 与 ease-out，
  系统开启「减少动态效果」时自动关闭。
- **键盘与无障碍**：弹窗焦点陷阱（Tab 只在当前弹窗内循环、关闭后还原焦点）、
  顶部导航左右方向键切换、开关/标签的 aria 状态。

第三方前端库**全部本地自带**（`app/static/vendor/`，不打 CDN，断网可用）：

| 库 | 版本 | 许可证 | 用途 |
| --- | --- | --- | --- |
| ECharts | 5.6.0 | Apache-2.0 | 图表 |
| anime.js | 5.1.0 | MIT | 列表入场、数字滚动 |
| Motion | 15.0.3 | MIT | 按钮按压反馈 |

许可证原文随包附带在 `app/static/vendor/*.LICENSE.*`。
命令面板、主题切换、键盘与无障碍是按 cmdk / react-toggle-dark-mode / Radix 的**交互规范**自行实现的
（它们本身是 React 组件，本项目是无构建的单文件前端）。

## 安全说明

**访问由飞牛统一网关把关，应用自己不再暴露端口**（1.3.0 起）：

- `app/ui/config` 用 `gatewayPrefix` + `gatewaySocket` 注册入口，应用只监听 `${TRIM_APPDEST}/app.sock` 这个 Unix Socket，
  manifest 里不再声明 `service_port`——**外部扫不到任何端口**。
- 飞牛 fnOS 先校验 NAS 登录态，再把请求转发到 socket，并附带 `X-Trim-Userid` / `X-Trim-Isadmin` / `X-Trim-Username`。
  应用把它们当作可信身份：**所有 NAS 用户都能用**（看、预览、追更、下载），**高危操作只允许管理员**
  （删除追更、重置追更、恢复备份、解绑夸克、清空日志、改访问密码）。
- 只有「请求确实是从网关 socket 进来的」才信任这三个头（按 `scope["server"]` 判断）；
  TCP 端口上它们可以被伪造，所以默认不认。自建反代透传网关头时用 `DROPHAMMER_TRUST_GATEWAY_HEADERS=1` 显式放行。
- 没有网关身份时回落到访问密码会话（`DROPHAMMER_AUTH=both`，默认；`gateway` = 只认网关，`password` = 只认密码），
  用于本地调试或直连场景。密码 PBKDF2-HMAC-SHA256（210 000 轮 + 随机盐）存储，登录失败限速。

应用自身还保留这些防护：

- **跨站写保护只作用于「浏览器能不经预检就跨站发出」的请求**（无请求体、无 JSON 头的 POST，如「全部取消」「清空记录」）：这类请求会校验 `Origin` 的主机名与 `Host` / `X-Forwarded-Host` / `Forwarded` 是否一致，不一致就拒绝，并写进应用日志。
  带 JSON 体或自定义头的写操作（保存追更、保存设置、删除追更等）浏览器必须先发 CORS 预检，而本项目从不返回 CORS 头，预检必然失败——**它们本来就不可能被跨站发出，所以不再查 Origin**，这样飞牛 APP 走外网中继（Origin 是中继域名、Host 被改写成内网地址）也不会被误拦。
  被中继误拦时可以在「设置 → 安全」里关掉跨站写保护；反代场景也可用 `DROPHAMMER_TRUSTED_ORIGINS` 显式放行，或 `DROPHAMMER_CSRF=0` 全局关闭。
- `/api/fs/check` 只对「应用已授权目录」内的路径返回探测结果，目录外不给存在性 / 可写性 / 磁盘信息。
- 本地文件操作全部限制在 fnOS 授权目录内（`realpath` 校验），删除本地目录还要求它是下载根目录下的剧集子目录。
- 数据目录权限 700、`data.db` 权限 600（夸克 Cookie 只允许应用用户读）。
- 页面与接口响应头 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: same-origin`。
- 第三方搜索站与夸克接口都有全局限速与退避重试（尊重 `Retry-After`）。

## 常见问题

- **扫码提示二维码过期 / 登录请求过期**：二维码须用夸克 App 扫，且用官方 PC 扫码参数（`client_id=386`）；换票必须与申请二维码共用同一个会话。本项目已按此实现，如夸克改版以界面提示的原始信息为准。
- **下载报 412 / 403**：直链签名与 Cookie/UA/Referer 绑定且 `__puus` 会轮换；程序会自动续签重试一次。仍失败时重新扫码或粘贴浏览器 Cookie 即可。
- **下载一直只有几百 KB/s**：分片与并发是自动算的，每段不会超过 350MB；如果整网都慢，多半是宽带或夸克侧限速（100M 宽带理论上限约 12 MB/s）。
- **取消后文件没删**：取消会保留已下载部分（`.part` + `.part.json`），点「重试」会从断点继续；空间紧张时手动删掉这两个文件即可。
- **本地目录选择器里没有我的文件夹**：需先在「应用中心 → 大锤追更 → 应用设置 → 授权目录」授权，**重启应用后**才会出现；也可以选应用数据目录下的 `downloads`（始终可用）。
- **下载慢/卡在 99%**：进度条是各分片合并统计，某个分片慢会拖尾；看「速度」与「剩余」判断，卡住超过读超时会自动续传重试。
- **换端口 / ARM 设备**：改 `manifest`、`app/ui/config` 两处 8668 并用 arm64 运行时重打。
- **升级后数据还在吗**：在。数据在 `@appdata/drophammer`，覆盖安装保留；升级重启时正在下载的任务会自动重新排队并从断点续传。

---

## 本地开发

```bash
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt        # Windows 用 .venv\Scripts\pip
.venv/bin/python run.py                              # http://127.0.0.1:8668
.venv/bin/python -m pytest -q                        # 125 项测试
```

主要 API：`GET /api/health`、`GET /api/status`、`GET /api/backup/status`、`POST /api/backup/run|restore`、`GET /api/backup/export`、`/api/quark/qr/start|qr/poll`、`POST /api/quark/cookie`、`/api/quark/dirs|mkdir`、`GET /api/douban/lookup`、`/api/watches`（CRUD，`DELETE ?scope=record|quark|local|all`）、`POST /api/watches/{id}/run|download`、`/api/runs/{id}`、`/api/settings`、`/api/fs/roots|dirs|check|mkdir`、`/api/downloads`（`cancel-all`、`clear`、`{id}/retry`、`{id}/cancel`）、`/api/logs`、`/api/logs/clear`、`/api/diagnostics/export`。

## 打 FPK

```bash
# 准备（三者不在仓库里，需自备）：
#   .build/python-runtime.tar.gz   python-build-standalone 3.12 install_only_stripped（x86_64-unknown-linux-gnu）
#   .build/site-packages/          pip install --target .build/site-packages --platform manylinux2014_x86_64 \
#                                    --platform manylinux_2_17_x86_64 --python-version 3.12 --implementation cp \
#                                    --abi cp312 --only-binary=:all: fastapi uvicorn httpx qrcode
#   tools/fnpack/fnpack.exe        官方 fnpack（https://developer.fnnas.com/docs/cli/fnpack/ ）
.venv/bin/python packaging/fnos/build_fpk.py
```

`build_fpk.py`：组装 `app/` → `fnpack build --nosign` → 修包（Windows 打包丢失执行位：外层 `cmd/*` 改 755；内层 `app.tgz` 并入运行时并保留 exec 位与符号链接；重算 `manifest.checksum`）→ 校验文件非空与关键内容 → 输出 `dist/fnos/com.drophammer.app-<版本>-x86.fpk`；加 `--signed` 则把运行时并进 `app/` 后由 fnpack 一次性产出**签名包**（不再修包）。

## 目录

```
app/                    后端（FastAPI + SQLite）
  config.py db.py http.py episode.py planner.py quark.py douban.py
  downloader.py watcher.py scheduler.py backup.py main.py
  sources/liumingye.py
  static/index.html     单页前端（原生 JS/CSS，无构建）
tests/                  125 项测试 + 真实分享目录树夹具
packaging/fnos/         原生 FPK 工程（manifest / cmd/main / ui/config / build_fpk.py）
run.py  Dockerfile  docker-compose.yml  requirements*.txt
```

---

## 已知限制与免责

- 夸克走网页端非公开接口、搜索站为第三方站点，均可能随时改版；失效时界面会给出 code/message，按提示重试或等适配更新。
- 扫码会话经自动补全 `__puus` 后可用于下载；若夸克调整策略，可能需改用浏览器 Cookie。
- 读取网盘目标目录时最多递归 4 层、5000 个文件；超出会在运行记录里提示“增量判断可能不完整”。
- 仅提供 x86_64 预构建包；GitHub Release 为未签名包，应用中心版本为签名包。
- 本项目**不提供、不存储、不分发任何影视资源**，不绕过付费/版权保护；请确保你有权保存所下载内容，并遵守当地法律法规及网盘服务条款。使用产生的任何后果由使用者自行承担。

## 致谢

- [kaixin88/kuaiying](https://github.com/kaixin88/kuaiying)（MIT）：夸克下载直链 / Range 分片 / 会话补全 `__puus` 的做法参考。
- [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save)：夸克转存接口与参数对照。
- [jeremy-prt/bloub](https://github.com/jeremy-prt/bloub)（MIT）：吉祥物引擎的手法参考——轮廓 + mask 镂空眼睛 + 时间的纯函数。本项目只借用**做法**，轮廓、配色、表情均为自行设计；bloub 本身是 x.ai 机器人头像的复刻，其 MIT 许可不覆盖它所模仿的造型，本项目未使用该造型。
- [astral-sh/python-build-standalone](https://github.com/astral-sh/python-build-standalone)：内置 Python 运行时。
- 飞牛 fnOS 官方开发者文档与 `fnpack`。

## License

[MIT](LICENSE)
