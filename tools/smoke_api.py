"""本地冒烟：对运行中的服务创建追更并跑一次真实 dry-run，轮询到结束打印摘要。

用法：python tools/smoke_api.py [base_url]
"""
import http.cookiejar
import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8668"

_jar = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_jar))


def call(path, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, headers={"Content-Type": "application/json"},
        method="POST" if body is not None else "GET",
    )
    try:
        with _opener.open(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise SystemExit(f"{path} -> HTTP {e.code}: {detail}") from e


# 追更 + 预览
w = call("/api/watches", {
    "title": "新聊斋", "douban_id": "36678425", "year": "2026", "kind": "tv",
    "keywords": "新聊斋", "target_dir": "/影视/剧集/新聊斋 (2026)",
    "max_candidates": 4, "max_saves_per_run": 30, "auto_save": False,
})
print("watch", w["id"], w["target_dir"])
r = call("/api/watches/%d/run" % w["id"], {"dry_run": True})
rid = r["run_id"]
t0 = time.time()
d = {}
while time.time() - t0 < 150:
    d = call("/api/runs/%d" % rid)
    if d["status"] != "running":
        break
    time.sleep(2)
print("run #%s status=%s in %.0fs | %s" % (rid, d.get("status"), time.time() - t0, d.get("message")))
print("busy after:", call("/api/status")["busy"])
detail = d.get("detail") or {}
plan = detail.get("plan") or {}
print("existing_source:", detail.get("existing_source"), "| existing:", plan.get("existing_pretty"))
print("missing:", len(plan.get("missing_units") or []), "| saves:", len(plan.get("saves") or []))
for s in (plan.get("saves") or [])[:4]:
    print("  save:", s["unit_pretty"], s["file_name"][:40], "|", s["quality_text"], "|", s["share_url"])
for c in (plan.get("candidates") or []):
    print("  cand:", c["units_covered"], "/", c["units_total"], "|", c["quality_text"], "|",
          c["skip_reason"][:24], "|", c["title"][:34])
print("search:", detail.get("search", {}).get("keywords"), "raw", detail.get("search", {}).get("raw_count"),
      "filtered", detail.get("search", {}).get("filtered_count"))
print("notes:", plan.get("notes"))
print("errors:", detail.get("errors"))
