# 四端对账（片单 / 追更 / 云端 / 本地）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让片单、追更、夸克云端、本地磁盘四端的差异可被检测、报告和一键修复，且不再把数据库当唯一权威。

**Architecture:** 新增纯函数对账引擎 `app/reconcile.py`（采集四端快照 → 算差异，不写库）；病根改动落在 `watcher`（云端为准、认回需文件在场）、`db.delete_watch`（片单标记）、`subscription`（不重建已删追更 + 重新关联）、`downloader.sync_watch`（文件缺失可重新排队）；API 三个；前端卡片差异小标 + 「立即对账」+ 片单新页签。

**Tech Stack:** Python 3.12 / FastAPI / SQLite；前端单文件 `app/static/index.html`（原生 JS/CSS，无构建）；测试 pytest。

## Global Constraints

- 差异**只报告不自动动作**；只有用户显式点「补转存」「重下缺失」「下载」才动数据。
- 「读不到」一律标未知，绝不当成「缺失」。
- 云端缺失需双重确认：单元不在 `cloud_units` 里，且记录文件（原名或规范名）在云端文件列表里也找不到。
- 「已看集数」不参与补转存 / 重下，保持现状。
- 现有 307 项测试必须全绿；`tests/test_watcher.py` 里"目录命名解析不出来时靠转存记录认回"的能力不能丢。
- 前端任何绝对路径必须带 `S.base`（网关前缀），改完必须在网关路径下验证。
- 交付前用 ego-browser 在 NAS 网关地址做三视口（1920×1080 / 1000×750 / 375×812）× 深浅色视觉验收。

---

### Task 1: 云端为准 + 记录云端快照（watcher）

**Files:**
- Modify: `app/watcher.py`（`existing` 合并段、detail 落字段）
- Test: `tests/test_watcher.py`、`tests/test_reconcile.py`（后续任务用）

**Interfaces:**
- Consumes: `db.saved_units(watch_id) -> dict[unit, row]`（row 含 `file_name`）；`existing_paths: list[str]`（云端相对路径）；`align.resolve(unit, align_res)`
- Produces: `detail["cloud_units"]: list[str]`、`detail["cloud_state"]: "ok" | "unknown"`、`detail["recorded_units"]: list[str]`

- [ ] **Step 1: 写失败测试**（`tests/test_watcher.py` 追加）

```python
def test_saved_unit_is_dropped_when_cloud_file_is_gone(gateway_run):
    """云端删了文件：转存记录不再无条件认回，该集应被判成缺失。"""
    ...
    assert "S01E05" in detail["plan"]["missing_units"]
    assert "S01E05" not in detail["cloud_units"]

def test_saved_unit_is_kept_when_cloud_file_exists_but_name_unparsable(gateway_run):
    """目录里文件在、但命名解析不出单元：仍然认回，不重复转存。"""
    ...
    assert "S01E05" not in detail["plan"]["missing_units"]
```

- [ ] **Step 2: 跑测试确认失败** — `pytest tests/test_watcher.py -q`（新用例 FAIL）
- [ ] **Step 3: 改认回规则**

```python
# 云端可读时：以云端为准。转存记录只在「文件确实还在云端」时认回
# （原意：目录里命名解析不出来时靠它认回来），云端删了就不再认回。
cloud_basenames = {basename(p) for p in existing_paths}
recorded = sorted(saved_units)
for unit, row in saved_units.items():
    u = resolve(unit, align_res)
    if u in existing.units:
        continue
    orig = basename(str(row.get("file_name") or ""))
    canon = safe_file_name(canonical_file_name(watch["title"], str(watch.get("year") or ""), u, orig))
    if orig and (orig in cloud_basenames or canon in cloud_basenames):
        existing.units.add(u)
detail["recorded_units"] = recorded
detail["cloud_units"] = sorted(existing.units)
detail["cloud_state"] = "ok" if existing_source in ("quark", "empty_dir") else "unknown"
```

（`basename` / `safe_file_name` / `canonical_file_name` 按 `app/episode.py`、`app/downloader.py` 现有实现导入。）

- [ ] **Step 4: 跑测试确认通过** — `pytest tests/test_watcher.py -q`（全绿）
- [ ] **Step 5: 提交** — `git commit -m "fix: 云端为准——转存记录只在文件仍在云端时认回（1.8.0）"`

---

### Task 2: 片单悬空标记与重新关联（db + subscription）

**Files:**
- Modify: `app/db.py`（`delete_watch`）、`app/subscription.py`（新增 `relink_orphans`、ingest 保留新状态）
- Modify: `app/main.py`（`GET /api/watchlist`、`GET /api/subscriptions`、`POST /api/watches`、`DELETE /api/watches/{id}` 调用 `relink_orphans`）
- Test: `tests/test_subscription.py`

**Interfaces:**
- Produces: `subscription.relink_orphans() -> dict`（`{"orphans": n, "relinked": n}`）；新状态常量 `subscription.STATUS_WATCH_DELETED = "watch_deleted"`

- [ ] **Step 1: 写失败测试**

```python
def test_deleting_watch_marks_watchlist_item(db):
    ...  # 建追更 + 片单 added 关联 → 删追更
    assert db.list_watchlist(sid, "watch_deleted")[0]["title"] == "某剧"

def test_relink_orphan_when_watch_recreated(db):
    ...  # 同豆瓣 ID 重建追更 → relink_orphans()
    assert item["status"] == "added" and item["watch_id"] == new_id

def test_watch_deleted_is_not_auto_rebuilt(db):
    ...  # auto_add=1，同步后仍是 watch_deleted，不新建追更
```

- [ ] **Step 2: 跑测试确认失败** — `pytest tests/test_subscription.py -q`
- [ ] **Step 3: 实现**

```python
# db.delete_watch 同一事务里
conn.execute("UPDATE douban_watchlist SET status='watch_deleted', updated_at=? "
             "WHERE watch_id=? AND status='added'", (now_iso(), watch_id))

# subscription.py
STATUS_WATCH_DELETED = "watch_deleted"

def relink_orphans() -> dict:
    """片单与追更对齐：追更没了 → 标 watch_deleted；同豆瓣 ID 追更又有了 → 改回 added。"""
    watches = {int(w["id"]): w for w in db.list_watches()}
    by_subject = {str(w.get("douban_id") or ""): int(w["id"]) for w in watches.values() if (w.get("douban_id") or "").strip()}
    orphans = relinked = 0
    for it in db.list_watchlist():
        wid = int(it.get("watch_id") or 0)
        if it["status"] == "added" and wid not in watches:
            db.update_watchlist_item(int(it["id"]), status=STATUS_WATCH_DELETED, watch_id=0)
            orphans += 1
        elif it["status"] == STATUS_WATCH_DELETED:
            new_id = by_subject.get(str(it.get("subject_id") or ""))
            if new_id:
                db.update_watchlist_item(int(it["id"]), status="added", watch_id=new_id)
                relinked += 1
    return {"orphans": orphans, "relinked": relinked}
```

`ingest` 重新分类时把 `watch_deleted` 与 `added` / `ignored` 一起视为「不动」。

- [ ] **Step 4: 跑测试确认通过** — `pytest tests/test_subscription.py tests/test_api.py -q`
- [ ] **Step 5: 提交** — `git commit -m "feat: 删追更后片单标记「追更已删除」，重建同豆瓣 ID 时自动重新关联"`

---

### Task 3: 对账引擎 `app/reconcile.py`

**Files:**
- Create: `app/reconcile.py`
- Test: `tests/test_reconcile.py`

**Interfaces:**
- Consumes: `db.list_watches()`、`db.saved_units()`、`db.list_downloads(watch_id, limit)`、`db.latest_run(watch_id)`、`downloader.local_dir_for_watch(watch, settings)`、`episode.parse_media / media_unit / is_video / is_archive`
- Produces:
  - `cloud_snapshot(watch_id) -> tuple[set[str] | None, str]`（读最近一次巡检的 `cloud_units` / `cloud_state`）
  - `local_snapshot(watch, settings) -> LocalSnapshot`（`units: set[str]`、`missing: list[dict]`、`extra: list[str]`、`known: bool`）
  - `diff(recorded, cloud_units, cloud_state, local) -> dict`
  - `for_watch(watch, settings) -> dict`（轻量，卡片用；只含该追更自己的云端/本地差异，**不含**片单悬空——悬空条目已经没有追更可挂）
  - `report(refresh_cloud=False) -> dict`（全量：`{"watches": [...], "orphans": [片单悬空条目], "summary": {...}}`）

- [ ] **Step 1: 写失败测试**（覆盖：本地缺失 / 本地多出 / 云端缺失 / 云端未知 / 读不到不算缺失 / 已看不参与）

```python
def test_local_missing_when_file_deleted(tmp_path, db):
    ...  # downloads 里 done 记录指向不存在的文件
    r = reconcile.for_watch(watch, settings)
    assert r["local_missing"] == ["S01E05"] and r["local_state"] == "ok"

def test_local_extra_is_recognised(tmp_path, db):
    ...  # 目录里有规范名文件、无记录
    assert "S01E07" in r["local_extra"]

def test_cloud_unknown_never_reports_missing(db):
    ...  # 没有巡检记录
    assert r["cloud_state"] == "unknown" and r["cloud_missing"] == []

def test_cloud_missing_needs_ok_state(db):
    ...  # 有巡检、cloud_units 缺某集、cloud_state=ok
    assert r["cloud_missing"] == ["S01E05"]
```

- [ ] **Step 2: 跑测试确认失败** — `pytest tests/test_reconcile.py -q`
- [ ] **Step 3: 实现引擎**（要点）

```python
def _resolve_unit(unit: str, aliases: dict[str, str]) -> str:
    seen: set[str] = set()
    while unit in aliases and unit not in seen:
        seen.add(unit)
        unit = aliases[unit]
    return unit

def local_snapshot(watch, settings) -> LocalSnapshot:
    root = (settings.get("download_root") or "").strip()
    if not root:
        return LocalSnapshot(known=False, units=set(), missing=[], extra=[])
    local_dir = downloader.local_dir_for_watch(watch, settings) or root
    aliases = db.list_aliases(int(watch["id"]))
    kind = "movie" if watch.get("kind") == "movie" else "tv"
    season = int(watch.get("season") or 1)
    recorded_paths = {str(r["local_path"]) for r in db.list_downloads(watch_id=int(watch["id"]), limit=2000)}
    units, missing = set(), []
    for r in db.list_downloads(watch_id=int(watch["id"]), limit=2000):
        if r["status"] != "done":
            continue
        p = str(r["local_path"] or "")
        if p and os.path.exists(p):
            u = media_unit(kind, parse_media(p, season))
            if u:
                units.add(_resolve_unit(u, aliases))
        elif p:
            missing.append({"id": int(r["id"]), "unit": r.get("unit") or "", "file_name": r["file_name"], "local_path": p})
    extra = []
    if os.path.isdir(local_dir):
        for name in sorted(os.listdir(local_dir))[:5000]:
            full = os.path.join(local_dir, name)
            if not os.path.isfile(full) or full in recorded_paths:
                continue
            if not (is_video(name) or is_archive(name)):
                continue
            u = media_unit(kind, parse_media(name, season))
            if u and _resolve_unit(u, aliases) not in units:
                units.add(_resolve_unit(u, aliases))
                extra.append(_resolve_unit(u, aliases))
    return LocalSnapshot(known=True, units=units, missing=missing, extra=extra)
```

`diff()`：`cloud_missing = sorted(recorded - cloud_units)` 仅当 `cloud_state == "ok"`；`local_missing = sorted({m["unit"] for m in local.missing})`；`local_extra = sorted(local.extra)`；`local_state = "ok" | "unknown"`。

- [ ] **Step 4: 跑测试确认通过** — `pytest tests/test_reconcile.py -q`
- [ ] **Step 5: 提交** — `git commit -m "feat: 四端对账引擎（纯函数，不写库）"`

---

### Task 4: 修复动作 + API

**Files:**
- Modify: `app/downloader.py`（`sync_watch` 文件缺失时 `force=True` 重新排队；新增 `requeue_missing(watch_id)`）
- Modify: `app/main.py`（`_decorate_watch` 附带 `reconcile`；`POST /api/reconcile/refresh`；`POST /api/watches/{id}/repair`）
- Test: `tests/test_api.py`、`tests/test_reconcile.py`

**Interfaces:**
- Produces:
  - `downloader.requeue_missing(watch_id) -> int`（把文件不存在的 done/canceled/failed 记录重新排队并入队）
  - `POST /api/reconcile/refresh` → `{"watches": [...], "summary": {"with_diff": n, "cloud_missing": n, "local_missing": n, "orphans": n}}`
  - `POST /api/watches/{id}/repair` body `{"cloud": bool, "local": bool}` → `{"ok": true, "requeued": n, "run_started": bool}`

- [ ] **Step 1: 写失败测试**（requeue 幂等、repair 只在显式调用时动数据、refresh 返回汇总）
- [ ] **Step 2: 跑测试确认失败**
- [ ] **Step 3: 实现**

```python
# downloader.sync_watch：文件不在了 → 允许覆盖 done 记录重新排队
row, created = db.upsert_download(watch_id, unit, name, str(it.get("fid") or ""), size, lp,
                                 force=(prev is not None and prev.get("status") == "done"))

# downloader.requeue_missing
def requeue_missing(self, watch_id: int) -> int:
    n = 0
    for r in db.list_downloads(watch_id=watch_id, limit=2000):
        p = str(r["local_path"] or "")
        if r["status"] not in ("done", "canceled", "failed") or not p or os.path.exists(p):
            continue
        db.update_download(int(r["id"]), status="queued", downloaded=0, speed=0, error="",
                           started_at="", finished_at="")
        self.enqueue(int(r["id"]))
        n += 1
    return n
```

`POST /api/watches/{id}/repair`：`local` → `downloader.requeue_missing(id)`；`cloud` → 后台起一次 `watcher.run_watch(id, dry_run=False, trigger="manual")`（云端为准的认回规则已在 Task 1 生效）。

- [ ] **Step 4: 跑测试确认通过** — `pytest -q`
- [ ] **Step 5: 提交** — `git commit -m "feat: 对账 API 与一键修复（补转存 / 重下缺失）"`

---

### Task 5: 前端（卡片差异小标、立即对账、片单新页签、运行详情）

**Files:**
- Modify: `app/static/index.html`
- Test: 手动 + ego-browser 视觉验收（Task 6）

**Interfaces:**
- Consumes: `watches[].reconcile`（`cloud_state` / `cloud_missing` / `local_missing` / `local_extra` / `local_state` / `orphans`）、`POST /api/reconcile/refresh`、`POST /api/watches/{id}/repair`、片单 `status="watch_deleted"`

- [ ] **Step 1: 卡片**：`wmeta` 里在「本地 N 集」后追加差异小标（`.pill.warn` / `.pill`），只在有差异时出现；`wact` 第三行（仅在有差异时）加「补转存」「重下缺失」按钮（`.btn.sm`）。
- [ ] **Step 2: 页头**：`page-head .right` 加「立即对账」按钮 → `refreshReconcile()` → toast 汇总。
- [ ] **Step 3: 片单**：`WL_TABS` 增加 `["watch_deleted", "追更已删除"]`；`subStatusLabel` 同步；该状态条目给「重新加入」（`addWatchlistItem`）与「忽略」。
- [ ] **Step 4: 运行详情**：`renderRun` 增加「四端对账」区块（云端 / 记录 / 云端缺，数据来自 `detail.cloud_units` / `recorded_units`）。
- [ ] **Step 5: 提交** — `git commit -m "feat: 界面展示四端差异与一键修复入口"`

---

### Task 6: 全面测试与视觉验收

**Files:** 无代码改动（发现问题回到 Task 1-5 修）

- [ ] **Step 1:** `pytest -q` 全绿（307 + 新增）
- [ ] **Step 2:** 升版本 1.8.0：`app/config.py` APP_VERSION、`manifest` version/changelog/desc（desc 增加「四端对账」一段）
- [ ] **Step 3:** `packaging/fnos/build_fpk.py --signed` 构建签名包
- [ ] **Step 4:** 上传开发者中心（不提交审核）→ `fnos-cli app update com.drophammer.app --version 1.8.0 --yes` → `app status` 确认版本
- [ ] **Step 5:** ego-browser 视觉验收：NAS 网关地址，三视口 × 深浅色，逐页看卡片差异小标 / 新按钮 / 「立即对账」/ 片单新页签 / 运行详情区块 / toast；回归 1.7.x 修过的导航、卡片、图表、片单封面；发现问题改完重看
- [ ] **Step 6:** 重新生成商店截图（桌面 8 / 手机 8 / 平板 8）并替换开发者中心截图
- [ ] **Step 7:** 提交审核 + 推 GitHub + 建 GitHub Release（v1.8.0）
