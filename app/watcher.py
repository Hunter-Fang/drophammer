"""巡检引擎：把搜索站、夸克网盘、增量规划器串成一条硬编码 SOP。

单次巡检（run）流程：
  1. 用关键词（来自豆瓣片名，可多个）在搜索站搜夸克资源，去重、按年份/排除词过滤、粗排
  2. 取前 N 个候选 → 换夸克分享链接 → 匿名读取分享目录树（递归、限速）
  3. 读取目标网盘目录已有文件名（或本地记录兜底）→ 解析已保存的集号
  4. planner 计算"只补缺失集"的方案（版本去重、多候选合并、单次上限）
  5. 非 dry-run：创建目标目录（如需要）→ 按分享内目录分组发起转存 → 轮询任务 → 记账
每一步的中间结果都会写进 runs.detail，前端可完整回放。
"""
from __future__ import annotations

import re
import threading
import traceback

from . import config, db, douban
from .align import align, items_from_paths, resolve
from .episode import (
    basename,
    canonical_file_name,
    format_skip_units,
    parse_skip_text,
    parse_title_progress,
    title_matches_subject,
    year_matches,
)
from .planner import (
    Candidate,
    Existing,
    build_plan,
    existing_from_paths,
)
from .quark import QuarkApiError, QuarkClient, parse_share_url
from .sources import get_source

_MB = 1024 * 1024
# 单集体积下限的参考码率：低于 150 kbps 的「剧集」基本是短剧/引流片段/样片。
_MIN_BITRATE_BPS = 150_000
_DEFAULT_MIN_BYTES = {"movie": 200 * _MB, "tv": 20 * _MB}


def rename_saved_files(quark, watch: dict, to_fid: str, entries: list[tuple[str, str]]) -> dict:
    """转存后把网盘里的文件改成规范名（剧名 (年份) S01E01.mkv），两边命名统一。

    只改我们刚转存进去的文件；目标名已存在或找不到文件就跳过，接口失败也只是记数，不影响转存结果。
    """
    out = {"renamed": 0, "skipped": 0, "failed": 0}
    if not entries:
        return out
    try:
        listing = quark.list_dir(to_fid)
    except Exception:  # noqa: BLE001
        return out
    by_name = {str(it.get("file_name") or ""): str(it.get("fid") or "")
               for it in listing if not it.get("dir")}
    names = set(by_name)
    title = str(watch.get("title") or "")
    year = str(watch.get("year") or "")
    for name, unit in entries:
        new_name = canonical_file_name(title, year, unit, name)
        if new_name == name:
            continue
        fid = by_name.get(name)
        if not fid or new_name in names:
            out["skipped"] += 1
            continue
        if quark.rename_file(fid, new_name):
            out["renamed"] += 1
            names.discard(name)
            names.add(new_name)
            by_name[new_name] = fid
            by_name.pop(name, None)
        else:
            out["failed"] += 1
    return out


class BusyError(Exception):
    pass


class WatchNotFound(Exception):
    pass


def _split_words(text: str) -> list[str]:
    return [w.strip() for w in re.split(r"[,，;；\n、]+", text or "") if w.strip()]


def min_file_bytes(kind: str, duration_minutes: int) -> int:
    """单文件体积下限：按豆瓣单集时长 × 150 kbps 换算；没有时长时用保守默认值。

    65 分钟的剧集下限约 73 MB —— 5~17 MB 的「剧集」是短剧，不是我们要的剧。
    """
    if duration_minutes and duration_minutes > 0:
        return int(duration_minutes * 60 * _MIN_BITRATE_BPS / 8)
    return _DEFAULT_MIN_BYTES.get(kind, 20 * _MB)


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", (s or "").lower())


def quality_pref_of(watch: dict, settings: dict) -> str:
    """这次按什么画质挑：追更里显式设过（4k / 1080p）就尊重它，否则跟随全局设置。

    老数据里的 "auto" 等同于「没设过」，所以现在会跟随全局（默认 4K 优先）。
    """
    v = str(watch.get("quality_pref") or "").strip().lower()
    if v in ("4k", "1080p"):
        return v
    g = str(settings.get("quality_pref") or "").strip().lower()
    return g if g in ("4k", "1080p") else "auto"


def summarize_message(plan_dict: dict, executed: bool, saved_count: int, save_errors: int) -> str:
    existing_n = len(plan_dict.get("existing_units") or [])
    available_n = len(plan_dict.get("available_units") or [])
    missing_n = len(plan_dict.get("missing_units") or [])
    saves_n = len(plan_dict.get("saves") or [])
    head = f"已存 {existing_n} · 资源共 {available_n} · 缺 {missing_n}"
    if not executed:
        return f"{head} · 本次将补 {saves_n} 个" if saves_n else f"{head} · 无需补更"
    if saved_count:
        tail = f"已转存 {saved_count} 个"
        if save_errors:
            tail += f"（{save_errors} 组失败）"
        return f"{head} · {tail}"
    if missing_n == 0:
        return f"{head} · 已是最新"
    return f"{head} · 未转存（{plan_dict.get('notes') and plan_dict['notes'][0] or '无可执行项'}）"


class Watcher:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.active_run_id: int | None = None
        self.active_watch_id: int | None = None

    def is_busy(self) -> bool:
        return self._lock.locked()

    def run_watch(self, watch_id: int, dry_run: bool = False, trigger: str = "manual",
                  run_id: int | None = None) -> dict:
        if not self._lock.acquire(blocking=False):
            raise BusyError("已有巡检任务在运行，请稍后再试")
        try:
            return self._run(watch_id, dry_run, trigger, run_id)
        finally:
            self._lock.release()

    # ------------------------------------------------------------------ 主流程
    def _run(self, watch_id: int, dry_run: bool, trigger: str, run_id: int | None) -> dict:
        watch = db.get_watch(watch_id)
        if not watch:
            if run_id:
                db.finish_run(run_id, "error", "追更不存在", {})
            raise WatchNotFound(f"追更 #{watch_id} 不存在")
        settings = db.get_settings()
        if run_id is None:
            run_id = db.create_run(watch_id, trigger, dry_run)
        self.active_run_id = run_id
        self.active_watch_id = watch_id
        detail: dict = {
            "watch": {"id": watch["id"], "title": watch["title"], "kind": watch["kind"],
                      "target_dir": watch["target_dir"], "keywords": watch["keywords"]},
            "search": {},
            "candidates": [],
            "plan": None,
            "execution": None,
            "errors": [],
        }
        try:
            result = self._do_run(watch, settings, detail, dry_run)
            status = result["status"]
            message = result["message"]
            db.finish_run(run_id, status, message, detail)
            # 定时巡检的"只检查不转存"也要推进 last_run_at，否则会每轮重复触发
            if dry_run and trigger != "schedule":
                db.set_watch_status(watch_id, status, message)
            else:
                db.touch_watch_result(watch_id, status, message)
            lvl = "success" if status == "ok" else ("warn" if status in ("empty", "partial") else "error")
            db.add_log("system", lvl, f"追更巡检：{watch['title']}",
                       f"{'预览' if dry_run else '执行'} · {message}")
        except Exception as e:  # noqa: BLE001
            # 意外异常：把完整堆栈留在运行详情与应用日志里，排查时不用再让用户复现
            tb = traceback.format_exc()[-3000:]
            detail["errors"].append(str(e))
            detail["errors"].append("这是程序缺陷，完整堆栈已写入运行详情与应用日志（导出诊断包可见）")
            detail["traceback"] = tb
            db.finish_run(run_id, "error", f"检查失败：{e}", detail)
            db.touch_watch_result(watch_id, "error", f"检查失败：{e}")
            db.add_log("system", "error", f"追更巡检失败：{watch['title']}", f"{e}\n{tb[:1200]}")
        finally:
            self.active_run_id = None
            self.active_watch_id = None
        return db.get_run(run_id) or {"id": run_id, "status": "error", "detail": detail}

    def _enrich_from_douban(self, watch: dict) -> dict:
        """按豆瓣 ID 补齐「别名 / 集数 / 单集时长」——老追更没有这些字段时现取一次并写回。

        只在三项都缺时请求一次；失败不影响巡检（退回只用片名匹配、不设体积/集数门槛）。
        """
        sid = (watch.get("douban_id") or "").strip()
        if not sid or watch.get("aliases") or watch.get("expected_episodes") or watch.get("duration_minutes") or watch.get("pubdate"):
            return watch
        if config.env("DOUBAN_ENRICH", "1") == "0":
            return watch
        try:
            info = douban.lookup(sid)
        except Exception:  # noqa: BLE001
            return watch
        patch = {
            "aliases": "，".join(info.get("aliases") or []),
            "expected_episodes": int(info.get("episodes_count") or 0),
            "duration_minutes": int(info.get("duration_minutes") or 0),
            "pubdate": str(info.get("pubdate") or ""),
        }
        if not any(patch.values()):
            return watch
        try:
            fresh = db.update_watch(int(watch["id"]), patch)
        except Exception:  # noqa: BLE001
            return {**watch, **patch}
        return fresh or {**watch, **patch}

    def _do_run(self, watch: dict, settings: dict, detail: dict, dry_run: bool) -> dict:
        source = get_source()
        errors: list[str] = detail["errors"]
        watch = self._enrich_from_douban(watch)

        # ---------- 账号状态
        acct = db.get_account(include_cookie=True)
        cookie = acct.get("cookie") or ""
        bound = bool(cookie) and acct.get("status") == "ok" and bool(acct.get("bound"))
        if not bound and not dry_run:
            raise QuarkApiError("尚未绑定夸克网盘，请先在右上角完成扫码绑定")
        quark = QuarkClient(cookie if bound else "")
        if bound:
            try:
                info = quark.account_info()
                detail["account"] = {"nickname": info.get("nickname", "")}
            except QuarkApiError as e:
                if e.code is not None:
                    db.set_account_status("invalid", f"登录态失效: {e}")
                raise QuarkApiError(f"夸克登录态已失效，请重新扫码绑定（{e}）") from e

        kind = watch["kind"] if watch["kind"] in ("tv", "movie", "anime") else "tv"
        # 动漫按剧集处理（多数是番剧，有集号）；有集号就按 TV 逻辑走
        plan_kind = "movie" if kind == "movie" else "tv"

        # ---------- 1. 搜索
        keywords = _split_words(watch["keywords"]) or [watch["title"]]
        pages = max(1, int(settings.get("search_pages", 2)))
        all_items = []
        seen_ids: set[str] = set()
        for kw in keywords[:3]:
            for page in range(1, pages + 1):
                try:
                    rows = source.search(kw, page=page, pan="quark", exact=True)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"搜索「{kw}」第 {page} 页失败: {e}")
                    break
                if not rows:
                    break
                new_n = 0
                for it in rows:
                    if it.id in seen_ids or it.type != "quark":
                        continue
                    seen_ids.add(it.id)
                    all_items.append(it)
                    new_n += 1
                if new_n == 0:
                    break
        detail["search"] = {"keywords": keywords[:3], "pages": pages, "raw_count": len(all_items)}

        if not all_items:
            detail["search"]["filtered_count"] = 0
            return {"status": "empty", "message": f"来源站正常，但确实没找到《{watch['title']}》的可用资源（换个关键词，或者等更新后再试）"}

        # ---------- 2. 过滤 + 粗排
        exclude_words = _split_words(watch["exclude_words"]) or _split_words(settings.get("default_exclude_words", ""))
        include_words = _split_words(watch["include_words"])
        year = watch["year"] or ""
        year_strict = bool(settings.get("year_strict", True))
        # 相关性：标题主干必须就是这部剧（片名 + 豆瓣别名/原名 + 用户自定义关键词）。
        # 只做子串包含会把「天赋」匹配到「词条神祇天赋无上限」「窥见众人天赋我桃李满天下」。
        subject_names = [watch["title"], *_split_words(watch.get("aliases") or ""), *keywords]

        filtered = []
        excluded = 0
        off_topic = 0
        off_topic_samples: list[str] = []
        for it in all_items:
            t_norm = _norm(it.title)
            if not title_matches_subject(it.title, subject_names):
                off_topic += 1
                if len(off_topic_samples) < 8:
                    off_topic_samples.append(it.title)
                continue
            if exclude_words and any(_norm(w) in t_norm for w in exclude_words):
                excluded += 1
                continue
            if include_words and not any(_norm(w) in t_norm for w in include_words):
                excluded += 1
                continue
            if year_strict and year and not year_matches(it.title, year):
                excluded += 1
                continue
            filtered.append(it)
        detail["search"]["filtered_count"] = len(filtered)
        detail["search"]["excluded_count"] = excluded
        detail["search"]["off_topic_count"] = off_topic
        detail["search"]["off_topic_samples"] = off_topic_samples
        detail["search"]["subject_names"] = subject_names

        if not filtered:
            if off_topic and not excluded:
                return {"status": "empty",
                        "message": f"搜到 {len(all_items)} 条，但标题都不是《{watch['title']}》"
                                   "（同名短剧/无关剧集已被排除）"}
            return {"status": "empty", "message": "找到的来源都被筛掉了（关键词 / 年份 / 排除词，可以到追更设置里放宽）"}

        ranked = sorted(
            filtered,
            key=lambda it: (parse_title_progress(it.title) or 0, it.created_at or ""),
            reverse=True,
        )
        scan_n = max(1, int(settings.get("scan_candidates", 6)))
        detail["search"]["ranked"] = [
            {"id": it.id, "title": it.title, "created_at": it.created_at,
             "progress": parse_title_progress(it.title)} for it in ranked[:scan_n + 4]
        ]

        # ---------- 3. 抓取分享目录树
        scanned: list[Candidate] = []
        attempts = 0
        for it in ranked:
            if len(scanned) >= scan_n or attempts >= scan_n + 3:
                break
            attempts += 1
            cand_log = {"id": it.id, "title": it.title, "created_at": it.created_at,
                        "progress": parse_title_progress(it.title), "url": "", "ok": False,
                        "reason": "", "files": 0}
            detail["candidates"].append(cand_log)
            try:
                url = source.resolve_url(it)      # 全网搜结果要整条回传才能取到链接
            except Exception as e:  # noqa: BLE001
                cand_log["reason"] = f"取分享链接失败: {e}"
                continue
            cand_log["url"] = url
            try:
                pwd_id, passcode = parse_share_url(url)
                tok = quark.share_token(pwd_id, passcode)
                tdata = tok.get("data") or {}
                stoken = str(tdata.get("stoken") or "")
                if not stoken:
                    cand_log["reason"] = "分享未返回 stoken"
                    continue
                scan = quark.share_tree(pwd_id, stoken, title=str(tdata.get("title") or it.title))
            except (QuarkApiError, ValueError) as e:
                cand_log["reason"] = f"分享不可用: {e}"
                continue
            except Exception as e:  # noqa: BLE001
                cand_log["reason"] = f"读取分享失败: {e}"
                continue
            cand_log.update({"ok": True, "files": len(scan.files),
                             "share_title": scan.title or it.title,
                             "truncated": scan.truncated})
            scanned.append(Candidate(
                candidate_id=it.id, title=it.title, share_url=url, pwd_id=pwd_id,
                stoken=stoken, created_at=it.created_at, files=scan.files,
                health=db.share_health_score(url),      # 失效过的来源自动降权
            ))

        # 来源成败落库：下次选源时失效过的自动降权
        for c in detail["candidates"]:
            key = str(c.get("url") or c.get("id") or "")
            if key:
                db.record_share_result(key, bool(c.get("ok")))

        if not scanned:
            reasons = [str(c.get("reason") or "") for c in detail["candidates"] if not c.get("ok")]
            net = sum(1 for r in reasons if any(k in r.lower() for k in ("timeout", "超时", "连接", "connection", "429")))
            gone = sum(1 for r in reasons if "404" in r or "失效" in r or "不可用" in r)
            if net > gone:
                return {"status": "empty", "message": "来源站暂时连不上（网络或限流），稍后会自动重试"}
            return {"status": "empty",
                    "message": f"找到 {len(detail['candidates'])} 个来源，但都已经失效，稍后会自动再找"}

        # ---------- 4. 读取目标目录现状
        existing = Existing()
        existing_source = "none"
        existing_paths: list[str] = []
        target_dir = watch["target_dir"].strip()
        if bound and target_dir:
            try:
                fid = quark.resolve_dir(target_dir) or ""
                if fid:
                    paths, truncated = quark.list_paths_recursive(fid)
                    existing_paths = list(paths)
                    existing_source = "quark"
                    detail["target_fid"] = fid
                    detail["existing_files"] = len(paths)
                    if truncated:
                        detail["existing_truncated"] = True
                        errors.append("目标目录文件过多，只读取了前 5000 个文件，增量判断可能不完整")
                else:
                    existing_source = "empty_dir"
            except QuarkApiError as e:
                errors.append(f"读取目标目录失败: {e}")
                existing_source = "error"
        if existing_source in ("none", "local", "error"):
            saved = db.saved_units(watch["id"])
            if saved:
                units = set(saved.keys())
                existing = Existing(
                    units=units,
                    has_video=(plan_kind == "movie" and "MOVIE" in units),
                    names=set(),
                )
                if existing_source == "none":
                    existing_source = "local"
        elif existing_source == "empty_dir":
            # 目标目录是真的不存在/为空：要以空目录起算，不能被旧记录挡住
            existing = Existing()
        detail["existing_source"] = existing_source

        # ---------- 4.5 跨分享命名对齐
        # 同一集在不同分享里命名不同（集号 vs 日期、季号写法、上/下、目录里解析不出集号），
        # 不对齐就会被判成「缺」而重复转存。这里把已存文件与候选文件放在一起找规律。
        default_season = int(watch["season"] or 1)
        items = items_from_paths(existing_paths, plan_kind, default_season, "existing")
        for c in scanned:
            items += items_from_paths([f.path for f in c.files], plan_kind, default_season, c.candidate_id)
        stored_aliases = db.list_aliases(int(watch["id"]))
        align_res = align(
            items,
            default_season=default_season,
            pubdate=str(watch.get("pubdate") or ""),
            expected_episodes=int(watch.get("expected_episodes") or 0),
            stored_aliases=stored_aliases,
            stored_mode=str(watch.get("unit_mode") or ""),
        )
        learned_new = [(a, c, why) for a, c, why in align_res.learned if a not in stored_aliases]
        if learned_new:
            db.save_aliases(int(watch["id"]), learned_new)
        if not (watch.get("unit_mode") or ""):
            db.update_watch(int(watch["id"]), {"unit_mode": align_res.mode})
        detail["align"] = {
            "mode": align_res.mode,
            "anchors": align_res.anchors[:12],
            "step_days": align_res.step_days,
            "learned": [{"alias": a, "canonical": c, "why": w} for a, c, w in align_res.learned[:40]],
            "unaligned": align_res.unaligned[:40],
            "notes": align_res.notes[:10],
        }

        saved_units = db.saved_units(int(watch["id"]))
        if existing_source == "quark":
            existing = existing_from_paths(existing_paths, plan_kind, default_season, align=align_res)
            # 云端为准：转存记录只在「文件确实还在云端」时认回（原意是目录里命名解析不出单元时
            # 靠它认回来）。云端把文件删了就不认回，否则这些集永远不会被补转存。
            cloud_basenames = {basename(p) for p in existing_paths}
            for unit, row in saved_units.items():
                u = resolve(unit, align_res)
                if u in existing.units:
                    continue
                orig = basename(str(row.get("file_name") or ""))
                canon = canonical_file_name(str(watch.get("title") or ""),
                                            str(watch.get("year") or ""), u, orig or "x.mkv")
                if orig and (orig in cloud_basenames or canon in cloud_basenames):
                    existing.units.add(u)
            existing.has_video = existing.has_video or plan_kind == "movie"
        elif existing_source in ("none", "local", "error") and saved_units:
            units = {resolve(u, align_res) for u in saved_units}
            existing = Existing(units=units,
                                has_video=(plan_kind == "movie" and "MOVIE" in units),
                                names=set())

        # 四端对账要用的快照：云端实际有什么、我们记录了什么
        detail["recorded_units"] = sorted(saved_units)
        if existing_source in ("quark", "empty_dir"):
            detail["cloud_units"] = sorted(existing.units)
            detail["cloud_state"] = "ok"
        else:
            # 读不到云端（未绑定 / 接口失败 / 只有本地记录）一律标未知，绝不当成「缺失」
            detail["cloud_units"] = []
            detail["cloud_state"] = "unknown"

        # 用户标记「已看」的集：后续不再转存、也不再下载
        skip_units = set(parse_skip_text(watch.get("skip_units") or "", default_season))
        detail["skip_units"] = sorted(skip_units)

        # ---------- 5. 规划
        plan = build_plan(
            kind=plan_kind,
            default_season=int(watch["season"] or 1),
            pref=quality_pref_of(watch, settings),
            allow_archive=bool(watch["allow_archive"]),
            candidates=scanned,
            existing=existing,
            max_candidates=int(watch["max_candidates"] or 4),
            max_saves=int(watch["max_saves_per_run"] or 0),
            expected_episodes=int(watch.get("expected_episodes") or 0),
            min_file_bytes=min_file_bytes(plan_kind, int(watch.get("duration_minutes") or 0)),
            align=align_res,
            skip_units=skip_units,
        )
        plan_dict = plan.to_dict()
        detail["plan"] = plan_dict

        # ---------- 6. dry-run 直接返回
        if dry_run:
            msg = summarize_message(plan_dict, executed=False, saved_count=0, save_errors=0)
            return {"status": "ok", "message": msg}

        if not plan.saves:
            msg = summarize_message(plan_dict, executed=False, saved_count=0, save_errors=0)
            return {"status": "ok", "message": msg}

        if not target_dir:
            raise QuarkApiError("这个追更没有设置目标目录")

        # ---------- 7. 执行转存
        to_fid = detail.get("target_fid") or ""
        if not to_fid:
            if settings.get("auto_create_dir", True):
                to_fid = quark.mkdir(target_dir)
            else:
                found = quark.resolve_dir(target_dir) or ""
                if not found:
                    raise QuarkApiError(f"目标目录不存在：{target_dir}（可在设置里开启自动创建）")
                to_fid = found
        detail["target_fid"] = to_fid
        if to_fid != (watch.get("target_fid") or ""):
            db.update_watch(watch["id"], {"target_fid": to_fid})

        groups: dict[tuple[str, str], list] = {}
        for entry in plan.saves:
            key = (entry.pwd_id, entry.file.parent_fid or "0")
            groups.setdefault(key, []).append(entry)

        exec_detail = {"saved": [], "failed": [], "groups": len(groups)}
        saved_count = 0
        notes: list[str] = []
        saved_entries: list[tuple[str, str]] = []

        # 每个 pwd_id 的 stoken / 标题
        cand_by_pwd = {c.pwd_id: c for c in scanned}

        for (pwd_id, parent_fid), entries in groups.items():
            cand = cand_by_pwd.get(pwd_id)
            if not cand or not cand.stoken:
                for e in entries:
                    exec_detail["failed"].append(
                        {"unit": e.unit, "file": e.file.name, "error": "找不到对应分享令牌"})
                continue
            for i in range(0, len(entries), 100):
                chunk = entries[i:i + 100]
                fids = [e.file.fid for e in chunk]
                tokens = [e.file.fid_token for e in chunk]
                try:
                    try:
                        task_id = quark.save_share(pwd_id, cand.stoken, fids, tokens, to_fid, parent_fid)
                    except QuarkApiError as e:
                        if parent_fid != "0":
                            # 子目录参数不被接受时退回分享根目录参数再试一次
                            notes.append(f"子目录转存参数被拒（{e.message}），已改用根目录参数重试")
                            task_id = quark.save_share(pwd_id, cand.stoken, fids, tokens, to_fid, "0")
                        else:
                            raise
                    quark.query_task(task_id)
                    for e in chunk:
                        db.upsert_saved_item(
                            watch["id"], e.unit, e.season, e.episode, e.file.name,
                            cand.share_url, cand.title, e.quality, e.file.size,
                        )
                        exec_detail["saved"].append({"unit": e.unit, "file": e.file.name,
                                                     "title": cand.title, "url": cand.share_url})
                        saved_entries.append((e.file.name, e.unit))
                    saved_count += len(chunk)
                except QuarkApiError as e:
                    for en in chunk:
                        exec_detail["failed"].append(
                            {"unit": en.unit, "file": en.file.name, "error": str(e)})
                    errors.append(f"转存失败（目录 {parent_fid}，{len(chunk)} 个文件）: {e}")
        detail["execution"] = exec_detail
        # 回读验证：转存完再读一遍网盘目录，确认文件真的在（竞品靠这个拉开差距）
        if saved_entries:
            try:
                listing = quark.list_dir(to_fid)
                names = {str(it.get("file_name") or "") for it in listing if not it.get("dir")}
                gone = [n for n, _ in saved_entries if n not in names]
                detail["verify"] = {"checked": len(saved_entries),
                                    "ok": len(saved_entries) - len(gone), "missing": gone[:20]}
                if gone:
                    errors.append(f"回读验证：有 {len(gone)} 个文件在网盘里没找到（{gone[0]}）")
            except Exception as e:  # noqa: BLE001
                detail["verify"] = {"checked": 0, "skipped": str(e)[:200]}
        # 转存后统一命名：网盘与本地用同一套名字，以后增量比对不再依赖分享怎么命名
        if saved_entries and settings.get("rename_after_save", True):
            rn = rename_saved_files(quark, watch, to_fid, saved_entries)
            detail["rename"] = rn
            if rn["renamed"] or rn["failed"] or rn["skipped"]:
                notes.append(f"统一命名：改名 {rn['renamed']} 个，跳过 {rn['skipped']} 个，失败 {rn['failed']} 个")
        if notes:
            detail["plan"]["notes"].extend(notes)

        msg = summarize_message(plan_dict, executed=True, saved_count=saved_count,
                                save_errors=len(exec_detail["failed"]))
        status = "ok" if not exec_detail["failed"] else ("partial" if saved_count else "error")

        # 转存成功且开启了「自动下载到本地」：把新集加入本地下载队列
        if saved_count and settings.get("download_auto") and (settings.get("download_root") or "").strip():
            try:
                from .downloader import downloader
                sync = downloader.sync_watch(watch["id"])
                detail["download"] = sync
                if sync.get("enqueued"):
                    msg += f" · 已加入本地下载 {sync['enqueued']} 个"
            except Exception as e:  # noqa: BLE001
                detail["download"] = {"error": str(e), "enqueued": 0, "skipped": 0}
                errors.append(f"加入本地下载队列失败: {e}")
        return {"status": status, "message": msg}
