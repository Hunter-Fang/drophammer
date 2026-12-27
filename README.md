# 追更 · 飞牛 fnOS 夸克网盘自动追新 / 自动转存（fnos-quark-auto-save）

**关键词**：飞牛 fnOS · fnOS 夸克网盘 · 夸克自动转存 / 夸克自动追更 · 豆瓣 ID 追剧 · 只看增量集数 · 夸克资源搜索 · NAS 本地下载 · FPK 应用 · 免 Docker

装在飞牛 fnOS 上的个人追更工具：**录入豆瓣影音 ID → 自动找夸克资源 → 对比你网盘里已有的集数 → 只把缺失的增量转存进夸克 → 再下载到 NAS 本地**。一个页面管完，原生 FPK 安装，不需要 Docker，不需要 Agent / LLM。

**📦 下载**：[最新 Release](https://github.com/Hunter-Fang/fnos-quark-auto-save/releases/latest) → `zhuigeng-<版本>-x86.fpk`，安装步骤见下方「安装（飞牛 fnOS）」。

> 仅用于个人管理你有权保存的内容。不内置、不提供任何影视资源；搜索站是第三方站点，已内置低频限速。请勿公开暴露服务。

---

## 功能

| 模块 | 说明 |
| --- | --- |
| 夸克绑定 | 夸克 App 扫码或粘贴浏览器 Cookie；自动补全网页会话（`__puus`），失效会提示重绑 |
| 豆瓣解析 | 输入豆瓣 ID 或条目链接，自动带出片名 / 年份 / 类型 / 集数，生成关键词与目标目录 |
| 追更列表 | 一个追更 = 一部片子（目标目录、关键词、筛选词、清晰度偏好、间隔、自动转存开关） |
| 资源发现 | 第三方搜索站找夸克分享 → 过滤（关键词/年份/包含/排除词）→ 按“补缺能力 + 画质”排序 → 读取分享目录树 |
| 增量只补缺 | 读网盘目标目录已有文件解析已存集号，只转存缺失集；已存 1~3 集就只补 4~28 |
| 同集多版本去重 | 分享里同集有 DV / HDR / 1080P 多版本时只选一套（版本目录整体择优，可设画质偏好） |
| 多候选补齐 | 单个分享覆盖不全时按补缺能力合并第二、第三个分享 |
| 本地下载 | 转存成功后自动下载（默认关，可开）或手动点下载；Range 分片并发、自动按文件大小拆段、实时速度与剩余时间、重试 / 取消 / 全部取消 / 清空记录 |
| 下载设置 | 本地目录（只能从应用已授权目录里选）、同名处理（跳过/覆盖/保留两者）、同时下载文件数、分片数（默认自动）、硬盘预留空间、总限速、重试次数与间隔、仅指定时段下载 |
| 分类与目录 | 单一追更根目录（默认 `/自动追更`），新追更保存到 `根目录/片名 (年份)`；本地映射为 `<本地下载目录>/片名 (年份)` |
| 删除追更 | 四选一：仅删云盘目录 / 仅删 NAS 本地目录 / 全部删除 / 仅删追更记录 |
| 日志与诊断 | 顶部「日志」：运行环境/版本/磁盘占用/Cookie 状态信息卡 + 按分类、级别筛选 + 搜索 + 清空 + 下载诊断包（txt） |
| 运行记录 | 每次预览/追更完整回放：搜索条数、候选、补缺计算、将转存与已转存文件、失败原因、扫描日志 |
| 界面 | 响应式单页，手机可用；飞牛桌面图标点击后用浏览器新标签页打开 |

---

## 安装（飞牛 fnOS）

1. 到 [Releases](https://github.com/Hunter-Fang/fnos-quark-auto-save/releases/latest) 下载 `zhuigeng-<版本>-x86.fpk`（x86_64 架构，别的架构需自行换 arm64 运行时重打）。
2. 飞牛「应用中心 → 右上角设置/更多 → 手动安装应用」→ 选择 fpk → 选择存储空间 → 安装。
3. 完成后桌面出现「追更」图标，点开浏览器打开 `http://<NAS>:8668/`。

说明：

- 包内自带 Python 3.12 运行时与依赖，**不依赖 NAS 的 Python/pip/Docker/外网**；数据在应用专属目录（`/vol{n}/@appdata/zhuigeng`），卸载时选择保留即可保留账号与记录。
- 端口固定 **8668**（`manifest.service_port`，启动前检查占用）。
- 当前发布包是 `fnpack --nosign` 的**未签名包**，手动安装可用、不能提交应用中心上架。
- 最低系统版本声明为 fnOS `1.1.3100`（开发设备为 fnOS 1.2.1202 / x86_64）。
- 应用以专用低权限用户运行；读取本地目录需要你在「应用中心 → 追更 → 应用设置 → 授权目录」里授权，**授权后重启一次应用**生效。

---

## 快速上手

1. **绑定夸克**：右上角账号按钮 → 扫码（推荐）或粘贴浏览器 Cookie。
2. **添加追更**：点「添加追更」→ 填豆瓣 ID（如 `36678425`）→ 点「解析」→ 自动填好片名/年份/类型/关键词/目标目录（`/自动追更/新聊斋 (2026)`）→ 保存。
3. **先预览**：在追更列表点「预览」，看结果页的“已存 / 缺 / 本次将补”和将转存清单；确认后点「追更」真正转存。
4. **配置本地下载（可选）**：设置 → 本地下载 → 选本地目录（只列出应用已授权目录）→ 保存。然后可在追更卡片点「下载」，或在设置里打开「转存成功后自动下载到本地」。
5. **下载**：「下载」页看总速度、每个任务的进度 / 实时速度 / 剩余时间；失败可重试；右上角可全部取消或清空记录。

---

## 工作流程

```
① 搜索      关键词（片名/别名）→ 第三方搜索站（quark / 最新 / 精确；全局限速 ~1.3s/请求）
② 过滤粗排  标题包含关键词；年份匹配；包含/排除词；按标题进度与时间排序，取前 N 个候选
③ 读分享   拿到夸克分享链接 → 匿名读取分享目录树（递归、分页、跳过广告文件）
④ 读已有   读夸克目标目录文件 → 解析已存集号；目标目录不存在按空目录起算
⑤ 规划     按集号单元（SxxEyy / 电影 MOVIE）算差集；版本目录择优去重；多候选合并；单次上限截断
⑥ 转存     自动建目录 → 按分享内父目录分组调用夸克转存 → 轮询任务 → 记 saved_items
⑦ 下载     （可选）列出夸克目标目录里本地还没有的文件 → Range 分片并发下载到本地 → 记 downloads
⑧ 记录     本次详情写 runs，关键事件写 logs；更新追更状态
```

下载细节（针对夸克实际行为做过实测调优）：

- 直链需要完整网页会话（`__pus` + `__puus`）：扫码换票后自动补请求，旧绑定也会在下载前自动续签；遇 412/403 自动续签并重取直链重试一次。
- 单条 Range 请求跨度超过约 400MB 时夸克会把该连接压到 ~100KB/s：因此分片数默认 **自动**（按文件大小每段约 300MB，4~32 段；<32MB 单连接）；手填数值只作下限并仍自动保证每段 ≤350MB。
- 同时下载文件数可调（1~4）。实测 100M 宽带下 2~3 个文件 × 自动分片即可跑满。

---

## 设置项

| 分组 | 项 | 默认 |
| --- | --- | --- |
| 追更 | 追更根目录（夸克） / 默认巡检间隔 / 抓取页数 / 扫描分享数 / 候选上限 / 单次转存上限 / 默认排除词 / 自动建目录 / 年份严格匹配 / 新追更默认自动转存 | `/自动追更`、360 分钟、2、6、4、30、`预告,花絮,解说,速看,片段,片花`、开、开、关 |
| 本地下载 | 本地下载目录（须在应用已授权目录内） | 未设置 |
| | 同名文件处理：跳过 / 覆盖 / 保留两者自动改名 | 跳过 |
| | 同时下载文件数 1~4 | 2 |
| | 单文件分片数：自动 / 1~16 | 自动 |
| | 硬盘预留空间（GB，低于该值+文件大小停止下载，0 关） | 10 |
| | 总下载限速（MB/s，0 不限） | 0 |
| | 网络重试次数 / 重试间隔（秒） | 5 / 15 |
| | 仅指定时段下载（`HH:MM-HH:MM`，支持跨午夜，空=全天） | 全天 |
| | 转存成功后自动下载到本地 | 关 |

环境变量（本地/Docker 跑时用；FPK 内由启动脚本自动设置）：

`ZHUIGENG_DATA_DIR`（数据目录）、`ZHUIGENG_HOST` / `ZHUIGENG_PORT`（默认 `0.0.0.0:8668`）、`ZHUIGENG_SCHEDULER`（0 关调度）、`ZHUIGENG_SEARCH_MIN_INTERVAL`（默认 1.3s）、`ZHUIGENG_QUARK_MIN_INTERVAL`（默认 0.35s）、`ZHUIGENG_LOCAL_ROOTS`（本地开发模拟“已授权目录”）。

---

## 常见问题

- **扫码提示二维码过期 / 登录请求过期**：二维码须用夸克 App 扫，且用官方 PC 扫码参数（`client_id=386`）；换票必须与申请二维码共用同一个会话。本项目已按此实现，如夸克改版以界面提示的原始信息为准。
- **下载报 412 / 403**：直链签名与 Cookie/UA/Referer 绑定且 `__puus` 会轮换；程序会自动续签重试一次。仍失败时重新扫码或粘贴浏览器 Cookie 即可。
- **下载一直只有几百 KB/s**：单一 Range 跨度过大会被夸克限速；分片数保持「自动」即可（见上）。另外 100M 宽带下总速度上限约 12 MB/s。
- **本地目录选择器里没有我的文件夹**：需先在「应用中心 → 追更 → 应用设置 → 授权目录」授权，**重启应用后**才会出现；也可以选应用数据目录下的 `downloads`（始终可用）。
- **下载慢/卡在 99%**：进度条是各分片合并统计，某个分片慢会拖尾；看「速度」与「剩余」判断，卡住超过读超时会自动续传重试。
- **换端口 / ARM 设备**：改 `manifest`、`app/ui/config` 两处 8668 并用 arm64 运行时重打（见下）。
- **升级后数据还在吗**：在。数据在 `@appdata/zhuigeng`，覆盖安装保留；升级重启时正在下载的任务会自动重新排队。
- **能否放公网**：不建议，本项目没有登录鉴权，仅面向可信局域网。

---

## 本地开发

```bash
python -m venv .venv
.venv/Scripts/python/pip install -r requirements-dev.txt   # Linux/macOS 用 .venv/bin/pip
.venv/Scripts/python run.py          # http://127.0.0.1:8668
.venv/Scripts/python -m pytest -q    # 105 项测试
```

主要 API：`GET /api/status`、`/api/quark/qr/start|qr/poll`、`POST /api/quark/cookie`、`/api/quark/dirs|mkdir`、`GET /api/douban/lookup`、`/api/watches`（CRUD，`DELETE ?scope=record|quark|local|all`）、`POST /api/watches/{id}/run|download`、`/api/runs/{id}`、`/api/settings`、`/api/fs/roots|dirs|check|mkdir`、`/api/downloads`（`cancel-all`、`clear`、`{id}/retry`、`{id}/cancel`）、`/api/logs`、`/api/logs/clear`、`/api/diagnostics/export`。

## 打 FPK

```bash
# 准备（三者不在仓库里，需自备）：
#   .build/python-runtime.tar.gz   python-build-standalone 3.12 install_only_stripped（x86_64-unknown-linux-gnu）
#   .build/site-packages/          pip install --target .build/site-packages --platform manylinux2014_x86_64 \
#                                    --platform manylinux_2_17_x86_64 --python-version 3.12 --implementation cp \
#                                    --abi cp312 --only-binary=:all: fastapi uvicorn httpx qrcode
#   tools/fnpack/fnpack.exe        官方 fnpack（https://developer.fnnas.com/docs/cli/fnpack/ ）
.venv/Scripts/python packaging/fnos/build_fpk.py
```

`build_fpk.py`：组装 `app/` → `fnpack build --nosign` → 修包（Windows 打包丢失执行位：外层 `cmd/*` 改 755；内层 `app.tgz` 并入运行时并保留 exec 位与符号链接；重算 `manifest.checksum`）→ 校验文件非空与关键内容 → 输出 `dist/fnos/zhuigeng-<版本>-x86.fpk`。

## 目录

```
app/                    后端（FastAPI + SQLite）
  config.py db.py http.py episode.py planner.py quark.py douban.py
  downloader.py watcher.py scheduler.py main.py
  sources/liumingye.py
  static/index.html     单页前端（原生 JS/CSS，无构建）
tests/                  105 项测试 + 真实分享目录树夹具
packaging/fnos/         原生 FPK 工程（manifest / cmd/main / ui/config / build_fpk.py）
run.py  Dockerfile  docker-compose.yml  requirements*.txt
```

---

## 已知限制与免责

- 夸克走网页端非公开接口、搜索站为第三方站点，均可能随时改版；失效时界面会给出 code/message，按提示重试或等适配更新。
- 扫码会话经自动补全 `__puus` 后可用于下载；若夸克调整策略，可能需改用浏览器 Cookie。
- 仅提供 x86_64 预构建包；未签名。
- 本项目**不提供、不存储、不分发任何影视资源**，不绕过付费/版权保护；请确保你有权保存所下载内容，并遵守当地法律法规及网盘服务条款。使用产生的任何后果由使用者自行承担。

## 致谢

- [kaixin88/kuaiying](https://github.com/kaixin88/kuaiying)（MIT）：夸克下载直链 / Range 分片 / 会话补全 `__puus` 的做法参考。
- [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save)：夸克转存接口与参数对照。
- [astral-sh/python-build-standalone](https://github.com/astral-sh/python-build-standalone)：内置 Python 运行时。
- 飞牛 fnOS 官方开发者文档与 `fnpack`。

## License

[MIT](LICENSE)
