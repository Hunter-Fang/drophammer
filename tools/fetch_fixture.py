import json
import sys
import time
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
PWD = "c2c8044e601d"
STOKEN = sys.argv[1]
files = []


def ls(pdir):
    page = 1
    while True:
        q = urllib.parse.urlencode({
            "pr": "ucpro", "fr": "pc", "pwd_id": PWD, "stoken": STOKEN,
            "pdir_fid": pdir, "force": "0", "_page": page, "_size": "50",
            "_fetch_banner": "0", "_fetch_share": "0", "_fetch_total": "1",
            "_sort": "file_type:asc,updated_at:desc", "ver": "2",
        })
        req = urllib.request.Request(
            "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail?" + q,
            headers={"User-Agent": UA},
        )
        d = json.load(urllib.request.urlopen(req, timeout=20))
        lst = d["data"]["list"]
        if lst:
            yield from lst
        if not lst or page * 50 >= d["metadata"]["_total"]:
            break
        page += 1


def walk(pdir, prefix, depth):
    for it in ls(pdir):
        name = it["file_name"]
        if it.get("dir"):
            if depth < 4:
                walk(it["fid"], prefix + name + "/", depth + 1)
        else:
            files.append({
                "fid": it["fid"], "token": it.get("share_fid_token", ""),
                "name": name, "path": prefix + name, "parent": pdir,
                "size": it.get("size", 0),
            })
            time.sleep(0.15)


walk("0", "", 0)
print(len(files))
out = sys.argv[2] if len(sys.argv) > 2 else "share_fixture.json"
json.dump(files, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
for f in files[:6]:
    print(f["path"], f["size"])
print("...")
for f in files[-6:]:
    print(f["path"], f["size"])
