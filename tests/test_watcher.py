"""巡检引擎端到端（使用假搜索源 + 假夸克客户端，不发真实网络请求）。"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import db
from app.planner import ShareFile
from app.sources.liumingye import SourceItem
from app.watcher import Watcher

FIXTURE = Path(__file__).parent / "fixtures" / "quark_share_demo.json"


def fixture_files():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return [
        ShareFile(fid=f["fid"], fid_token=f["token"], name=f["name"], path=f["path"],
                  parent_fid=f["parent"], size=f["size"])
        for f in raw
    ]


class FakeSource:
    def __init__(self, results=None):
        self.results = results if results is not None else [
            SourceItem(id="cand1", title="新聊斋 (2026) 4K 60FPS 高亮 [更新28集]", snippet="",
                       created_at="2026-12-27T06:29:19.000Z"),
        ]
        self.resolve_calls = 0

    def search(self, keyword, page=1, pan="quark", exact=True):
        return self.results if page == 1 else []

    def resolve_url(self, item, pan="quark", use_cache=True):
        self.resolve_calls += 1
        return "https://pan.quark.cn/s/c2c8044e601d"


class FakeQuark:
    instances = []
    names = ["S01E01.mkv", "S01E02.mkv", "S01E03.mkv"]     # list_paths_recursive：目录里已有的
    dir_listing: list[str] = []                              # list_dir：转存之后目录里的

    def __init__(self, cookie=""):
        self.cookie = cookie
        self.save_calls = []
        self.renamed = []
        FakeQuark.instances.append(self)

    def account_info(self):
        return {"nickname": "测试号", "uid": "u-1", "member_type": "VIP"}

    def share_token(self, pwd_id, passcode=""):
        return {"code": 0, "status": 200, "data": {"stoken": "st-demo", "title": "X）亲斤丨L丨斋（2026）"}}

    def share_tree(self, pwd_id, stoken, title="", **kw):
        return SimpleNamespace(files=fixture_files(), title=title, truncated=False, dirs_scanned=2)

    def resolve_dir(self, path):
        return "target-fid"

    def list_dir(self, pdir_fid="0", max_pages=30):
        # 目标目录「当前」的文件（转存之后的内容），供统一命名时按名字找 fid
        return [{"file_name": n, "fid": "fid-" + n, "dir": False, "size": 100}
                for n in FakeQuark.dir_listing]

    def rename_file(self, fid, new_name):
        self.renamed.append((fid, new_name))
        return True

    def list_paths_recursive(self, fid, **kw):
        return list(self.names), False

    def mkdir(self, path):
        return "new-fid"

    def save_share(self, pwd_id, stoken, fid_list, fid_token_list, to_pdir_fid, pdir_fid="0"):
        assert len(fid_list) == len(fid_token_list)
        self.save_calls.append({
            "pwd_id": pwd_id, "stoken": stoken, "fids": list(fid_list), "tokens": list(fid_token_list),
            "to_pdir_fid": to_pdir_fid, "pdir_fid": pdir_fid,
        })
        return "task-1"

    def query_task(self, task_id, timeout=90.0):
        return {"status": 2, "save_as": {"save_as_top_fids": ["new1", "new2"]}}


@pytest.fixture
def patched(monkeypatch):
    FakeQuark.instances.clear()
    FakeQuark.names = ["S01E01.mkv", "S01E02.mkv", "S01E03.mkv"]
    src = FakeSource()
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", FakeQuark)
    return src


def make_watch(**kw):
    data = {
        "title": "新聊斋", "douban_id": "36678425", "year": "2026", "kind": "tv",
        "keywords": "新聊斋", "target_dir": "/影视/剧集/新聊斋 (2026)",
        "auto_save": 1, "max_candidates": 4, "max_saves_per_run": 30,
    }
    data.update(kw)
    return db.create_watch(data)


def test_dry_run_unbound_uses_local_records(patched):
    w = make_watch()
    for n in (1, 2, 3):
        db.upsert_saved_item(w["id"], f"S01E{n:02d}", 1, n, f"S01E{n:02d}.mkv",
                             "https://pan.quark.cn/s/old", "旧记录", 30, 100)
    run = Watcher().run_watch(w["id"], dry_run=True)
    assert run["status"] == "ok"
    assert "本次将补" in run["message"]
    d = run["detail"]
    assert d["existing_source"] == "local"
    units = [s["unit"] for s in d["plan"]["saves"]]
    assert "S01E01" not in units and "S01E03" not in units
    assert len(units) == 25
    assert all(inst.save_calls == [] for inst in FakeQuark.instances)


def test_real_run_saves_only_missing(patched):
    w = make_watch()
    db.save_account("fake-cookie-string", "测试号", "u-1")
    run = Watcher().run_watch(w["id"], dry_run=False)
    assert run["status"] == "ok", run["message"]
    d = run["detail"]
    assert d["existing_source"] == "quark"
    assert d["plan"]["existing_units"] == ["S01E01", "S01E02", "S01E03"]
    assert d["plan"]["missing_units"] == [f"S01E{n:02d}" for n in range(4, 29)]

    fq = FakeQuark.instances[-1]
    # 缺失 25 集全部被安排转存，且按分享内目录分组（主版本一个目录，个别集来自备用版本目录）
    total_saved = sum(len(c["fids"]) for c in fq.save_calls)
    assert total_saved == 25
    assert 1 <= len(fq.save_calls) <= 2
    assert all(c["to_pdir_fid"] == "target-fid" for c in fq.save_calls)
    assert all(c["pwd_id"] == "c2c8044e601d" and c["stoken"] == "st-demo" for c in fq.save_calls)
    assert all(fid for c in fq.save_calls for fid in c["fids"])
    assert all(tok for c in fq.save_calls for tok in c["tokens"])

    # 记账：25 条 saved_items，且下次会被识别为已存
    saved = db.saved_units(w["id"])
    assert len(saved) == 25
    assert "S01E04" in saved and "S01E28" in saved
    # 写回 last_run / target_fid
    w2 = db.get_watch(w["id"])
    assert w2["last_status"] == "ok"
    assert w2["target_fid"] == "target-fid"
    assert "已转存 25 个" in w2["last_message"]

    # 第二次运行：网盘目录已有全部集 → 不再转存
    FakeQuark.names = [f"S01E{n:02d}.mkv" for n in range(1, 29)]
    run2 = Watcher().run_watch(w["id"], dry_run=False)
    assert run2["status"] == "ok"
    assert "无需补更" in run2["message"]
    assert len(FakeQuark.instances[-1].save_calls) == 0
    assert run2["detail"]["plan"]["saves"] == []


def test_empty_target_dir_ignores_stale_local_records(patched, monkeypatch):
    """网盘里目标目录还没建：要按空目录起算，不能被旧的本地记录挡住。"""

    class NoDirQuark(FakeQuark):
        def resolve_dir(self, path):
            return None

    monkeypatch.setattr("app.watcher.QuarkClient", NoDirQuark)
    w = make_watch()
    db.save_account("fake-cookie-string", "测试号", "u-1")
    for n in range(1, 29):
        db.upsert_saved_item(w["id"], f"S01E{n:02d}", 1, n, f"{n:02d}.mkv", "u", "旧记录", 0, 1)
    run = Watcher().run_watch(w["id"], dry_run=False)
    d = run["detail"]
    assert d["existing_source"] == "empty_dir"
    assert len(d["plan"]["saves"]) == 27          # 夹具里可解析出的 27 个单元
    assert d["target_fid"] == "new-fid"           # 自动建目录后的 fid


def test_real_run_unbound_errors(patched):
    w = make_watch()
    run = Watcher().run_watch(w["id"], dry_run=False)
    assert run["status"] == "error"
    assert "绑定" in run["message"]


def test_no_search_results(monkeypatch):
    src = FakeSource(results=[])
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", FakeQuark)
    w = make_watch()
    run = Watcher().run_watch(w["id"], dry_run=True)
    assert run["status"] == "empty"
    assert "没找到" in run["message"]          # 面向用户的说法


def test_year_filter_excludes_old_show(monkeypatch):
    src = FakeSource(results=[
        SourceItem(id="old", title="新聊斋 (2005) 全40集", snippet="", created_at="2026-12-01T00:00:00Z"),
        SourceItem(id="tr", title="新聊斋 (2026) 预告片", snippet="", created_at="2026-12-02T00:00:00Z"),
    ])
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", FakeQuark)
    w = make_watch(target_dir="/x")
    run = Watcher().run_watch(w["id"], dry_run=True)
    assert run["status"] == "empty"
    assert "筛掉" in run["message"]            # 面向用户的说法


def test_same_word_short_drama_is_never_scanned(monkeypatch):
    """关键词只做子串包含时，「词条神祇天赋无上限 (305集)」会被当成正片抓下来。

    现在标题主干不是《天赋》就整条排除，连分享链接都不去取。
    """
    src = FakeSource(results=[
        SourceItem(id="junk1", title="词条神祇天赋无上限 (305集)", snippet="", created_at="2026-12-28T09:26:13Z"),
        SourceItem(id="junk2", title="窥见众人天赋我桃李满天下 (102集)", snippet="", created_at="2026-12-28T08:35:16Z"),
        SourceItem(id="junk3", title="天赋异禀 第二季", snippet="", created_at="2026-12-28T08:00:00Z"),
    ])
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", FakeQuark)
    w = make_watch(title="天赋", keywords="天赋", target_dir="/x")
    run = Watcher().run_watch(w["id"], dry_run=True)
    assert run["status"] == "empty"
    assert "都不是《天赋》" in run["message"]
    d = run["detail"]
    assert d["search"]["off_topic_count"] == 3
    assert d["search"]["filtered_count"] == 0
    assert d["candidates"] == []            # 一条分享都没去抓
    assert src.resolve_calls == 0


def test_real_share_still_passes_the_subject_check(monkeypatch):
    src = FakeSource(results=[
        SourceItem(id="junk", title="用天赋打造可持续的商业模式", snippet="", created_at="2026-12-28T09:00:00Z"),
        SourceItem(id="real", title="天赋（2026）S01E01 - E08 1080p", snippet="", created_at="2026-12-28T02:25:28Z"),
    ])
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", FakeQuark)
    w = make_watch(title="天赋", keywords="天赋", target_dir="/x")
    run = Watcher().run_watch(w["id"], dry_run=True)
    assert run["status"] == "ok", run["message"]
    d = run["detail"]
    assert d["search"]["off_topic_count"] == 1
    assert d["search"]["filtered_count"] == 1
    assert len(d["candidates"]) == 1 and d["candidates"][0]["id"] == "real"


def test_oversized_episode_count_candidate_is_skipped(monkeypatch):
    """同名短剧混进来时：集数远超豆瓣标注 → 规划阶段整条跳过，不进转存清单。"""
    class ShortDramaQuark(FakeQuark):
        def share_tree(self, pwd_id, stoken, title="", **kw):
            files = [ShareFile(fid=f"f{n}", fid_token=f"t{n}", name=f"{n}.mp4", path=f"{n}.mp4",
                               parent_fid="0", size=100 * 1024 * 1024) for n in range(1, 306)]
            return SimpleNamespace(files=files, title=title, truncated=False, dirs_scanned=1)

    src = FakeSource(results=[
        SourceItem(id="junk", title="天赋 (305集)", snippet="", created_at="2026-12-28T09:26:13Z"),
    ])
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", ShortDramaQuark)
    w = make_watch(title="天赋", keywords="天赋", target_dir="/x", expected_episodes=12)
    run = Watcher().run_watch(w["id"], dry_run=True)
    d = run["detail"]
    assert d["plan"]["saves"] == []
    assert any("集数远超豆瓣标注" in c["skip_reason"] for c in d["plan"]["candidates"])


def test_cross_share_naming_is_aligned_before_planning(monkeypatch):
    """已存 1~5 集（集号命名），新分享整季按日期命名：靠首播日期 + 日更规律对齐，只补 6 集之后。"""
    src = FakeSource(results=[
        SourceItem(id="date", title="天赋（2026）更新至12集", snippet="", created_at="2026-12-28T00:00:00Z"),
    ])
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", FakeQuark)

    class DateShareQuark(FakeQuark):
        def share_tree(self, pwd_id, stoken, title="", **kw):
            files = [ShareFile(fid=f"f{d}", fid_token=f"t{d}", name=f"2026.12.{d:02d}.mp4",
                               path=f"2026.12.{d:02d}.mp4", parent_fid="0", size=1 << 30)
                     for d in range(5, 13)]
            return SimpleNamespace(files=files, title=title, truncated=False, dirs_scanned=1)

    monkeypatch.setattr("app.watcher.QuarkClient", DateShareQuark)
    w = make_watch(title="天赋", keywords="天赋", target_dir="/x",
                   expected_episodes=12, pubdate="20261205")
    db.save_account("fake-cookie-string", "测试号", "u-1")
    # 目录里已经有 1~5 集（用集号命名）
    DateShareQuark.names = ["01.mp4", "02.mp4", "03.mp4", "04.mp4", "05.mp4"]
    run = Watcher().run_watch(w["id"], dry_run=True)
    d = run["detail"]
    assert d["align"]["step_days"] == 1
    units = [s["unit"] for s in d["plan"]["saves"]]
    assert units == ["S01E06", "S01E07", "S01E08"]      # 分享只到 12-12（第 8 集）
    # 学到的对齐关系落库，下次直接复用
    assert db.list_aliases(w["id"])["D20261205"] == "S01E01"


def test_saved_files_are_renamed_to_canonical_names(monkeypatch):
    """转存后把网盘里的文件改成规范名，两边命名统一。"""
    src = FakeSource(results=[
        SourceItem(id="c1", title="新聊斋 (2026) 4K 60FPS 高亮 [更新28集]", snippet="",
                   created_at="2026-12-27T06:29:19.000Z"),
    ])
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", FakeQuark)
    w = make_watch()
    db.save_account("fake-cookie-string", "测试号", "u-1")
    FakeQuark.names = []
    FakeQuark.dir_listing = [f.name for f in fixture_files()]
    run = Watcher().run_watch(w["id"], dry_run=False)
    assert run["status"] == "ok", run["message"]
    fq = FakeQuark.instances[-1]
    # 目录里的新文件会被改成「剧名 (年份) SxxEyy」
    renamed = dict((fid, new) for fid, new in fq.renamed)
    assert renamed, "应该发生改名"
    assert all("新聊斋 (2026) S01E" in new for new in renamed.values())
    assert run["detail"]["rename"]["renamed"] >= 1


def test_rename_can_be_switched_off(monkeypatch):
    src = FakeSource(results=[
        SourceItem(id="c1", title="新聊斋 (2026) 4K 60FPS 高亮 [更新28集]", snippet="",
                   created_at="2026-12-27T06:29:19.000Z"),
    ])
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", FakeQuark)
    db.update_settings({"rename_after_save": False})
    w = make_watch()
    db.save_account("fake-cookie-string", "测试号", "u-1")
    FakeQuark.names = []
    FakeQuark.dir_listing = [f.name for f in fixture_files()]
    run = Watcher().run_watch(w["id"], dry_run=False)
    assert FakeQuark.instances[-1].renamed == []
    assert "rename" not in run["detail"]


def test_watched_episodes_are_not_transferred(monkeypatch):
    """追更里标记「已看」的集：这次巡检不会再转存它们。"""
    src = FakeSource(results=[
        SourceItem(id="c1", title="新聊斋 (2026) 4K 60FPS 高亮 [更新28集]", snippet="",
                   created_at="2026-12-27T06:29:19.000Z"),
    ])
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", FakeQuark)
    w = make_watch(skip_units="1-5")
    db.save_account("fake-cookie-string", "测试号", "u-1")
    FakeQuark.names = []
    FakeQuark.dir_listing = []
    run = Watcher().run_watch(w["id"], dry_run=True)
    units = [s["unit"] for s in run["detail"]["plan"]["saves"]]
    assert units and all(u not in {f"S01E{n:02d}" for n in range(1, 6)} for u in units)
    assert run["detail"]["skip_units"][:2] == ["S01E01", "S01E02"]
    assert any("已看" in n for n in run["detail"]["plan"]["notes"])


def test_saved_unit_is_dropped_when_cloud_file_is_gone(patched):
    """云端把文件删了：转存记录不再无条件认回，这些集重新算缺失（否则永远不会补转存）。"""
    w = make_watch()
    db.save_account("fake-cookie-string", "测试号", "u-1")
    for n in (1, 2, 3):
        db.upsert_saved_item(w["id"], f"S01E{n:02d}", 1, n, f"S01E{n:02d}.mkv",
                             "https://pan.quark.cn/s/old", "旧记录", 30, 100)
    FakeQuark.names = ["S01E01.mkv"]                 # 云端只剩第 1 集
    run = Watcher().run_watch(w["id"], dry_run=True)
    d = run["detail"]
    assert d["existing_source"] == "quark"
    assert d["cloud_state"] == "ok"
    assert d["cloud_units"] == ["S01E01"]
    assert d["recorded_units"] == ["S01E01", "S01E02", "S01E03"]
    units = [s["unit"] for s in d["plan"]["saves"]]
    assert "S01E01" not in units                    # 云端还在 → 不转存
    assert "S01E03" in units                        # 记录有、云端没了 → 重新算缺失（夹具里没有第 2 集）
    assert d["cloud_units"] == ["S01E01"]           # 记录里的第 2、3 集不再被无条件认回
    assert d["recorded_units"] == ["S01E01", "S01E02", "S01E03"]


def test_saved_unit_is_kept_when_cloud_file_exists_but_name_unparsable(patched):
    """目录里文件还在、但命名解析不出单元：仍然靠转存记录认回，不重复转存。"""
    w = make_watch()
    db.save_account("fake-cookie-string", "测试号", "u-1")
    db.upsert_saved_item(w["id"], "S01E01", 1, 1, "01.mp4", "https://pan.quark.cn/s/old", "旧记录", 30, 100)
    FakeQuark.names = ["01.mp4"]
    run = Watcher().run_watch(w["id"], dry_run=True)
    d = run["detail"]
    assert d["cloud_units"] == ["S01E01"]
    assert "S01E01" not in [s["unit"] for s in d["plan"]["saves"]]


def test_second_run_after_rename_does_not_transfer_again(monkeypatch):
    """转存后统一命名过：下次巡检既不重复转存，也不会把改过名的文件当成缺失。"""
    src = FakeSource(results=[
        SourceItem(id="c1", title="新聊斋 (2026) 4K 60FPS 高亮 [更新28集]", snippet="",
                   created_at="2026-12-27T06:29:19.000Z"),
    ])
    monkeypatch.setattr("app.watcher.get_source", lambda: src)
    monkeypatch.setattr("app.watcher.QuarkClient", FakeQuark)
    w = make_watch()
    db.save_account("fake-cookie-string", "测试号", "u-1")
    FakeQuark.names = []
    FakeQuark.dir_listing = [f.name for f in fixture_files()]
    run = Watcher().run_watch(w["id"], dry_run=False)
    assert run["status"] == "ok", run["message"]
    saved = db.saved_units(w["id"])
    assert saved, "第一次应该转存了文件"

    # 第二次：云端目录里已经是改名后的规范名（记录里存的还是原名）
    FakeQuark.names = [f"新聊斋 (2026) {u}.mkv" for u in saved]
    FakeQuark.dir_listing = list(FakeQuark.names)
    run2 = Watcher().run_watch(w["id"], dry_run=True)
    d2 = run2["detail"]
    assert d2["existing_source"] == "quark"
    assert d2["cloud_state"] == "ok"
    assert d2["plan"]["saves"] == [], "改过名的文件不该被当成缺失重新转存"
    assert set(d2["cloud_units"]) == set(saved)


def test_cloud_state_unknown_when_quark_unavailable(patched):
    """读不到云端（未绑定）时标未知，不把「读不到」当成「缺失」。"""
    w = make_watch()
    for n in (1, 2):
        db.upsert_saved_item(w["id"], f"S01E{n:02d}", 1, n, f"S01E{n:02d}.mkv",
                             "https://pan.quark.cn/s/old", "旧记录", 30, 100)
    run = Watcher().run_watch(w["id"], dry_run=True)
    d = run["detail"]
    assert d["cloud_state"] == "unknown"
    assert d["cloud_units"] == []


def test_unexpected_error_keeps_traceback_in_run_detail(patched, monkeypatch):
    """意外异常：运行详情里要留完整堆栈（不然用户只看到一句 Python 报错，没法排查）。"""
    w = make_watch()

    def boom(*a, **kw):
        raise AttributeError("'NoneType' object has no attribute 'group'")

    monkeypatch.setattr(Watcher, "_do_run", boom)
    run = Watcher().run_watch(w["id"], dry_run=True)
    assert run["status"] == "error"
    d = run["detail"]
    assert "NoneType" in d["traceback"] and "Traceback" in d["traceback"]
    assert any("程序缺陷" in x for x in d["errors"])
    rows = [r for r in db.list_logs(limit=20) if "巡检失败" in r["title"]]
    assert rows and "NoneType" in rows[0]["detail"]


def test_quality_pref_follows_global_unless_watch_overrides():
    """画质偏好：追更里显式设过就尊重它，否则跟随全局设置（默认 4K 优先）。"""
    from app.watcher import quality_pref_of
    assert quality_pref_of({"quality_pref": "auto"}, {"quality_pref": "4k"}) == "4k"      # 老数据 auto = 没设过
    assert quality_pref_of({"quality_pref": ""}, {"quality_pref": "1080p"}) == "1080p"
    assert quality_pref_of({"quality_pref": "1080p"}, {"quality_pref": "4k"}) == "1080p"  # 显式设置不被覆盖
    assert quality_pref_of({"quality_pref": "auto"}, {}) == "auto"                        # 全局也没配时兜底


def test_default_quality_pref_is_4k():
    from app import config
    assert config.DEFAULT_SETTINGS["quality_pref"] == "4k"
