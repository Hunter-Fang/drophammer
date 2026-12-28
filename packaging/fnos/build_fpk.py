r"""把「大锤追更 DropHammer」打成飞牛 fnOS 原生 FPK（无 Docker）。

产物：dist/fnos/drophammer-<version>-x86.fpk

流程
  1. 组装工程目录 packaging/fnos/drophammer/app：后端代码 + 驱动依赖 + 桌面入口图标
  2. 调官方 fnpack（--nosign，未签名包；上架应用中心前需要签名）生成原始 fpk
  3. 修包（fnpack 在 Windows 上把所有文件写成 644/666，Linux 上无法执行）：
       - 外层 cmd/* 改成 755
       - 内层 app.tgz：并入 python-build-standalone 运行时（前缀 python/ → runtime/），
         可执行文件保留 755、符号链接保留；目录 755、普通文件 644
       - 重算 manifest.checksum（= md5(app.tgz)）
用法
  .venv/bin/python packaging/fnos/build_fpk.py            # 未签名包（本地调试）
  .venv/bin/python packaging/fnos/build_fpk.py --signed   # 签名包（提交应用中心；需先 fnpack cert import）
"""
from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FNOS = Path(__file__).resolve().parent
PKG = FNOS / "com.drophammer.app"
ASSETS = FNOS / "assets"
BUILD = ROOT / ".build"
DIST = ROOT / "dist" / "fnos"
RUNTIME_TGZ = BUILD / "python-runtime.tar.gz"
SITE_PACKAGES = BUILD / "site-packages"
FIXED_MTIME = 1798300800  # 固定时间戳，便于复现构建

# 运行时里用不到的东西（减小体积；tkinter/tcl 整套都不需要）
RUNTIME_EXCLUDE_PREFIXES = (
    "python/include/",
    "python/share/",
    "python/lib/python3.12/ensurepip",
    "python/lib/python3.12/idlelib",
    "python/lib/python3.12/tkinter",
    "python/lib/python3.12/turtledemo",
    "python/lib/python3.12/pydoc_data",
    "python/lib/python3.12/lib-dynload/_tkinter",
    "python/lib/python3.12/site-packages/",   # 运行时自带的 pip，用不到
    "python/lib/libtcl",
    "python/lib/libtk",
)
RUNTIME_EXCLUDE_PARTS = ("tcl8.6", "tk8.6", "tcl9.0", "tk9.0")


def find_fnpack() -> str:
    env = os.environ.get("FNPACK_BIN")
    if env and Path(env).exists():
        return env
    for cand in (
        ROOT / "tools" / "fnpack" / "fnpack.exe",
        ROOT / "tools" / "fnpack" / "fnpack",
        ROOT / "tools" / "fnpack" / "fnpack-1.3.4-windows-amd64",
    ):
        if cand.exists():
            return str(cand)
    exe = shutil.which("fnpack")
    if exe:
        return exe
    raise SystemExit("找不到 fnpack：请放到 tools/fnpack/fnpack.exe 或设置 FNPACK_BIN")


def manifest_appname() -> str:
    """包名（应用唯一标识）：fnpack 的产物文件名、以及应用中心校验的包名都由它决定。"""
    text = (PKG / "manifest").read_text(encoding="utf-8")
    m = re.search(r"^appname\s*=\s*(\S+)", text, re.M)
    if not m:
        raise SystemExit("manifest 缺少 appname")
    return m.group(1)


def manifest_version() -> str:
    text = (PKG / "manifest").read_text(encoding="utf-8")
    m = re.search(r"^version\s*=\s*(\S+)", text, re.M)
    if not m:
        raise SystemExit("manifest 缺少 version")
    return m.group(1)


def to_lf(path: Path) -> None:
    data = path.read_bytes().replace(b"\r\n", b"\n")
    path.write_bytes(data)


# --------------------------------------------------------------- 组装 app 目录
def copy_tree(src: Path, dst: Path, ignore_names: set[str]) -> None:
    for p in src.rglob("*"):
        if any(part in ignore_names for part in p.relative_to(src).parts):
            continue
        if p.is_file():
            out = dst / p.relative_to(src)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, out)


def assemble(with_runtime: bool = False) -> None:
    if not RUNTIME_TGZ.exists():
        raise SystemExit(f"缺少运行时包 {RUNTIME_TGZ}（先下载 python-build-standalone 到 .build/）")
    if not SITE_PACKAGES.exists():
        raise SystemExit(f"缺少依赖目录 {SITE_PACKAGES}（先 pip install --target 交叉安装）")

    app_dir = PKG / "app"
    for sub in ("app", "site-packages", "runtime"):
        shutil.rmtree(app_dir / sub, ignore_errors=True)
    for f in (app_dir / "run.py",):
        f.unlink(missing_ok=True)
    (app_dir / "ui" / "images").mkdir(parents=True, exist_ok=True)

    # 1) 后端代码
    copy_tree(ROOT / "app", app_dir / "app", {"__pycache__", ".DS_Store"})
    for p in (app_dir / "app").rglob("*.pyc"):
        p.unlink(missing_ok=True)
    shutil.copy2(ROOT / "run.py", app_dir / "run.py")
    if (ROOT / "LICENSE").exists():
        shutil.copy2(ROOT / "LICENSE", app_dir / "LICENSE")   # MIT 要求随分发附带许可证

    # 2) 依赖（去掉 __pycache__ / bin 之类）
    copy_tree(SITE_PACKAGES, app_dir / "site-packages", {"__pycache__", "bin", ".DS_Store"})
    for p in (app_dir / "site-packages").rglob("*.pyc"):
        p.unlink(missing_ok=True)

    # 3) 图标
    shutil.copy2(ASSETS / "icon_64.png", PKG / "ICON.PNG")
    shutil.copy2(ASSETS / "icon_256.png", PKG / "ICON_256.PNG")
    shutil.copy2(ASSETS / "icon_64.png", app_dir / "ui" / "images" / "icon_64.png")
    shutil.copy2(ASSETS / "icon_256.png", app_dir / "ui" / "images" / "icon_256.png")

    (PKG / "wizard").mkdir(exist_ok=True)

    # 3.1) 签名包必须「打包前」就把运行时放进 app/：签名之后不能再改包内容
    if with_runtime:
        n = extract_runtime()
        print(f"[assemble] Python 运行时已解到 app/runtime（{n} 个条目）")

    # 4) 所有文本文件统一 LF（脚本在 Linux 上执行）
    for p in [PKG / "manifest", PKG / "app" / "ui" / "config",
              PKG / "config" / "privilege", PKG / "config" / "resource",
              *sorted((PKG / "cmd").glob("*"))]:
        if p.is_file():
            to_lf(p)

    # 5) 生命周期脚本必须可执行：fnpack 按磁盘权限写包，签名包又不能事后修包，
    #    所以这里统一置 755（仓库里是 644，Windows 检出还会丢位）
    for p in sorted((PKG / "cmd").glob("*")):
        if p.is_file():
            os.chmod(p, 0o755)

    print(f"[assemble] app 代码 + site-packages + 图标 已就位（{PKG}）")


def extract_runtime() -> int:
    """把 Python 运行时解到 app/runtime，保留可执行位与相对符号链接。"""
    dst_root = PKG / "app" / "runtime"
    n = 0
    with tarfile.open(RUNTIME_TGZ, "r:gz") as rt:
        for m in rt.getmembers():
            name = m.name
            if not name.startswith("python/"):
                continue
            if any(name.startswith(p) for p in RUNTIME_EXCLUDE_PREFIXES):
                continue
            if any(part in RUNTIME_EXCLUDE_PARTS for part in name.split("/")):
                continue
            rel = name[len("python/"):]
            if not rel:
                continue
            target = dst_root / rel
            if m.issym():
                target.parent.mkdir(parents=True, exist_ok=True)
                ln = m.linkname
                if ln.startswith("python/"):
                    ln = ln[len("python/"):]
                elif ln.startswith("/") and "/python/" in ln:
                    # 绝对链接改写成 runtime 内的相对链接，别把构建机路径带进包
                    rel_target = ln[ln.index("/python/") + len("/python/"):]
                    ln = os.path.relpath(dst_root / rel_target, target.parent)
                if target.is_symlink() or target.exists():
                    target.unlink()
                os.symlink(ln, target)
            elif m.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif m.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                with rt.extractfile(m) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                os.chmod(target, 0o755 if (m.mode & 0o111) else 0o644)
            else:
                continue
            n += 1
    return n


# --------------------------------------------------------------- fnpack 打包
def run_fnpack(signed: bool = False) -> Path:
    fnpack = find_fnpack()
    args = [fnpack, "build"] + ([] if signed else ["--nosign"])
    print(f"[fnpack] {' '.join(args)}  (cwd={PKG})")
    proc = subprocess.run(args, cwd=str(PKG),
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    tail = (proc.stdout or "") + (proc.stderr or "")
    print("\n".join(tail.strip().splitlines()[-6:]))
    if proc.returncode != 0:
        raise SystemExit("fnpack build 失败")
    fpk = PKG / f"{manifest_appname()}.fpk"
    if not fpk.exists():
        raise SystemExit("fnpack 未生成 fpk")
    return fpk


# --------------------------------------------------------------- 修包
def _runtime_members() -> list[tuple[tarfile.TarInfo, bytes | None]]:
    out: list[tuple[tarfile.TarInfo, bytes | None]] = []
    skipped = 0
    with tarfile.open(RUNTIME_TGZ, "r:gz") as rt:
        for m in rt.getmembers():
            name = m.name
            if not name.startswith("python/"):
                continue
            if any(name.startswith(p) for p in RUNTIME_EXCLUDE_PREFIXES):
                skipped += 1
                continue
            if any(part in RUNTIME_EXCLUDE_PARTS for part in name.split("/")):
                skipped += 1
                continue
            new = tarfile.TarInfo("runtime/" + name[len("python/"):])
            new.mode = 0o755 if (m.isdir() or (m.isfile() and (m.mode & 0o111))) else 0o644
            if m.issym():
                new.mode = 0o777
            new.uid = new.gid = 0
            new.uname = new.gname = ""
            new.mtime = FIXED_MTIME
            if m.issym():
                new.type = tarfile.SYMTYPE
                ln = m.linkname
                if ln.startswith("python/"):
                    ln = "runtime/" + ln[len("python/"):]
                elif ln.startswith("/") and "/python/" in ln:
                    ln = ln.replace("/python/", "/runtime/", 1)
                new.linkname = ln
                out.append((new, None))
            elif m.isdir():
                new.type = tarfile.DIRTYPE
                new.size = 0
                out.append((new, None))
            elif m.isfile():
                new.type = tarfile.REGTYPE
                new.size = m.size
                out.append((new, rt.extractfile(m).read()))
            else:
                skipped += 1
    print(f"[runtime] 并入 {len(out)} 个条目，跳过 {skipped} 个")
    return out


def _tar_bytes(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for info, data in entries:
                if data is not None:
                    tf.addfile(info, io.BytesIO(data))
                else:
                    tf.addfile(info)
    return buf.getvalue()


def _rebuild_app_tgz(old_bytes: bytes) -> tuple[bytes, dict]:
    entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
    seen: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(old_bytes), mode="r:gz") as tf:
        for m in tf.getmembers():
            name = m.name
            if name.endswith(".DS_Store"):
                continue
            new = tarfile.TarInfo(name)
            new.uid = new.gid = 0
            new.uname = new.gname = ""
            new.mtime = FIXED_MTIME
            if m.isdir():
                new.type = tarfile.DIRTYPE
                new.mode = 0o755
                entries.append((new, None))
            elif m.issym():
                new.type = tarfile.SYMTYPE
                new.mode = 0o777
                new.linkname = m.linkname
                entries.append((new, None))
            elif m.isfile():
                new.type = tarfile.REGTYPE
                new.mode = 0o644
                data = tf.extractfile(m).read()
                new.size = len(data)          # 必须显式写 size，否则 tarfile 只写 0 字节数据
                entries.append((new, data))
            else:
                continue
            seen.add(name)

    runtime_entries = _runtime_members()
    for info, data in runtime_entries:
        if info.name in seen:
            continue
        entries.append((info, data))
        seen.add(info.name)

    # 必需文件自检
    names = {i.name for i, _ in entries}
    for must in ("run.py", "app/main.py", "app/static/index.html", "ui/config",
                 "site-packages/fastapi/__init__.py", "runtime/bin/python3.12"):
        if must not in names:
            raise SystemExit(f"app.tgz 缺少必需文件：{must}")
    return _tar_bytes(entries), {"entries": len(entries)}


def repackage(raw_fpk: Path, version: str) -> Path:
    with tarfile.open(raw_fpk, "r:gz") as outer:
        items: list[tuple[tarfile.TarInfo, bytes | None]] = []
        for m in outer.getmembers():
            data = outer.extractfile(m).read() if m.isfile() else None
            items.append((m, data))

    app_entry = next((i for i in items if i[0].name == "app.tgz"), None)
    manifest_entry = next((i for i in items if i[0].name == "manifest"), None)
    if app_entry is None or manifest_entry is None:
        raise SystemExit("原始 fpk 缺少 app.tgz 或 manifest")

    new_app_tgz, stats = _rebuild_app_tgz(app_entry[1] or b"")
    md5 = hashlib.md5(new_app_tgz).hexdigest()
    print(f"[repack] 新 app.tgz {len(new_app_tgz) / 1048576:.1f} MB, md5={md5}, {stats['entries']} 个条目")

    # 更新 manifest.checksum
    mtext = (manifest_entry[1] or b"").decode("utf-8")
    if not re.search(r"(?m)^checksum\s*=", mtext):
        mtext = mtext.rstrip("\n") + f"\nchecksum              = {md5}\n"
    else:
        mtext = re.sub(r"(?m)^checksum\s*=\s*\S+", f"checksum              = {md5}", mtext, count=1)

    DIST.mkdir(parents=True, exist_ok=True)
    out_fpk = DIST / f"{manifest_appname()}-{version}-x86.fpk"

    with gzip.GzipFile(filename=str(out_fpk), mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for m, data in items:
                name = m.name
                new = tarfile.TarInfo(name)
                new.uid = new.gid = 0
                new.uname = new.gname = ""
                new.mtime = FIXED_MTIME
                if name == "app.tgz":
                    new.type = tarfile.REGTYPE
                    new.mode = 0o644
                    new.size = len(new_app_tgz)
                    tf.addfile(new, io.BytesIO(new_app_tgz))
                elif name == "manifest":
                    payload = mtext.encode("utf-8")
                    new.type = tarfile.REGTYPE
                    new.mode = 0o644
                    new.size = len(payload)
                    tf.addfile(new, io.BytesIO(payload))
                elif m.isdir():
                    new.type = tarfile.DIRTYPE
                    new.mode = 0o755
                    tf.addfile(new)
                elif m.issym():
                    new.type = tarfile.SYMTYPE
                    new.mode = 0o777
                    new.linkname = m.linkname
                    tf.addfile(new)
                elif m.isfile():
                    new.type = tarfile.REGTYPE
                    # 生命周期脚本必须可执行
                    new.mode = 0o755 if name.startswith("cmd/") else 0o644
                    new.size = len(data or b"")
                    tf.addfile(new, io.BytesIO(data or b""))
    return out_fpk


def verify(fpk: Path) -> None:
    print("[verify] 检查产物 ...")
    with tarfile.open(fpk, "r:gz") as outer:
        names = {m.name: m for m in outer.getmembers()}
        for must in ("manifest", "app.tgz", "cmd/main", "config/privilege",
                     "config/resource", "ICON.PNG", "ICON_256.PNG", "wizard"):
            assert must in names, f"缺少 {must}"
        assert names["cmd/main"].mode == 0o755, oct(names["cmd/main"].mode)
        mtext = outer.extractfile("manifest").read().decode("utf-8")
        app_bytes = outer.extractfile("app.tgz").read()
        md5 = hashlib.md5(app_bytes).hexdigest()
        assert re.search(rf"(?m)^checksum\s*=\s*{md5}\s*$", mtext), "manifest checksum 不匹配"
        with tarfile.open(fileobj=io.BytesIO(app_bytes), mode="r:gz") as inner:
            inner_names = {m.name: m for m in inner.getmembers()}
            for must in ("run.py", "app/main.py", "app/static/index.html", "ui/config",
                         "site-packages/fastapi/__init__.py"):
                assert must in inner_names, f"app.tgz 缺少 {must}"
            # 内容自检：防止再出现"空的 0 字节文件被打进包"的事故
            for must, min_size in (("run.py", 200), ("app/main.py", 2000), ("app/watcher.py", 2000),
                                   ("app/planner.py", 3000), ("app/static/index.html", 20000),
                                   ("ui/config", 50)):
                m = inner_names[must]
                assert m.size >= min_size, f"{must} 太小（{m.size} 字节），疑似空文件"
            run_py = inner.extractfile(inner_names["run.py"]).read()
            assert b"--selftest" in run_py, "run.py 不是最新版本（缺少 --selftest）"
            html = inner.extractfile(inner_names["app/static/index.html"]).read()
            assert b"</html>" in html[-200:], "index.html 不完整"
            py = inner_names["runtime/bin/python3.12"]
            assert py.mode & 0o111 and py.size > 1_000_000, "python3.12 不可执行或为空"
            assert "runtime/bin/python3" in inner_names and inner_names["runtime/bin/python3"].issym()
            core = [m for n, m in inner_names.items()
                    if n.startswith("site-packages/pydantic_core/_pydantic_core") and n.endswith(".so")]
            assert core and core[0].size > 100_000, "pydantic_core 扩展缺失或为空"
    size_mb = fpk.stat().st_size / 1048576
    sha = hashlib.sha256(fpk.read_bytes()).hexdigest()
    print(f"[verify] 通过：{fpk.name}  {size_mb:.1f} MB")
    print(f"[verify] sha256={sha}")


def main() -> None:
    """默认打未签名包（本地调试用）；加 --signed 打签名包（提交应用中心用）。

    签名包不能二次修包，所以运行时要在打包前就放进 app/，由 fnpack 一次性产出最终包。
    """
    signed = "--signed" in sys.argv
    if signed and "--nosign" in sys.argv:
        raise SystemExit("--signed 与 --nosign 不能同时用")
    version = manifest_version()
    assemble(with_runtime=signed)
    raw_fpk = run_fnpack(signed=signed)
    if signed:
        DIST.mkdir(parents=True, exist_ok=True)
        out = DIST / f"{manifest_appname()}-{version}-x86-signed.fpk"
        shutil.copy2(raw_fpk, out)
    else:
        out = repackage(raw_fpk, version)
    verify(out)
    print(f"\n产物：{out}（{'已签名' if signed else '未签名'}）")


if __name__ == "__main__":
    main()
