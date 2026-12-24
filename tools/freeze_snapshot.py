"""代码冻结快照（D-013 §4 兜底路线）：把正式运行要用的代码与配置复制到一个只读目录，并记下逐文件哈希。

用法（在 dev/ 下，只在单条命令里切目录）：
  .venv/bin/python tools/freeze_snapshot.py make   [--label <名字>] [--out-root snapshots]
  .venv/bin/python tools/freeze_snapshot.py make   --label <名字> --base <已有快照目录> --overlay <相对路径> [--overlay …]
  .venv/bin/python tools/freeze_snapshot.py verify <快照目录> [--against-dev]

--base（D-025）：以一个已有快照为底（先按它的清单校验），逐文件从底快照复制，只有 --overlay 列出的文件取当前 dev/ 的；
新快照与底快照的差异因此只会是 overlay 那几个文件，dev/ 里其他后来的改动不会带进来。snapshot.json 记下底快照、overlay 与差异清单。

复制范围：onedept/（不含 __pycache__）、config/、contracts/、requirements*.txt、requirements.lock。
**不复制** .env、.env.local 等任何密钥文件，也不复制 data/、runs/、decks/、scenes/、sealed/。
快照目录结构与 dev/ 相同，所以在快照目录里 `python -m onedept.…` 用的就是快照里的代码和配置
（onedept/config.py 以包的上一级为根）；运行数据用 OPC_DATA_DIR 指到快照外。

输出：
  <快照>/MANIFEST.sha256   每行「sha256␣␣相对路径」，按路径排序；
  <快照>/snapshot.json     创建时间（北京时间）、文件数、清单本身的哈希、模拟器两个冻结文件的哈希、Python 版本。
verify：重算快照内每个文件的哈希与清单比对；--against-dev 再列出快照与当前 dev/ 不一致的文件（代码是否又改过）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import platform
import shutil
import stat
import sys
from pathlib import Path

DEV = Path(__file__).resolve().parent.parent
INCLUDE_DIRS = ("onedept", "config", "contracts")
INCLUDE_FILES = ("requirements.txt", "requirements-e6.txt", "requirements-materials.txt", "requirements.lock")
SKIP_PARTS = {"__pycache__", ".pytest_cache", ".DS_Store"}
CST = dt.timezone(dt.timedelta(hours=8))
SIMULATOR = ("onedept/simulator/engine.py", "onedept/simulator/text.py")


def _secret(p: Path) -> bool:
    n = p.name.lower()
    return n.startswith(".env") or n.endswith((".key", ".pem")) or "secret" in n


def _files(root: Path) -> list[Path]:
    out = []
    for d in INCLUDE_DIRS:
        for p in sorted((root / d).rglob("*")):
            rel = p.relative_to(root)
            if p.is_file() and not (set(rel.parts) & SKIP_PARTS) and not p.suffix == ".pyc" and not _secret(p):
                out.append(rel)
    out += [Path(f) for f in INCLUDE_FILES if (root / f).is_file()]
    return sorted(out, key=lambda r: r.as_posix())


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _manifest(snap: Path) -> dict[str, str]:
    lines = (snap / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines()
    return {ln[66:]: ln[:64] for ln in lines if ln.strip()}


def _in_scope(rel: Path) -> bool:
    parts = rel.parts
    return (rel.as_posix() in INCLUDE_FILES or (parts and parts[0] in INCLUDE_DIRS)) and not (set(parts) & SKIP_PARTS) \
        and rel.suffix != ".pyc" and not _secret(rel)


def make(label: str | None, out_root: Path, base: Path | None = None, overlay: list[str] | None = None) -> Path:
    now = dt.datetime.now(CST)
    label = label or now.strftime("%Y%m%d-%H%M")
    dest = out_root / f"code-freeze-{label}"
    if dest.exists():
        raise SystemExit(f"[snapshot] 已存在 {dest}，换一个 --label（快照不覆盖）")
    overlay = [Path(o).as_posix() for o in (overlay or [])]
    if overlay and base is None:
        raise SystemExit("[snapshot] --overlay 只能和 --base 一起用")
    base_info = None
    if base is not None:
        if verify(base, against_dev=False) != 0:
            raise SystemExit(f"[snapshot] 底快照 {base} 校验不通过，不在它上面做新快照")
        want = _manifest(base)
        for o in overlay:
            if not _in_scope(Path(o)) or not (DEV / o).is_file():
                raise SystemExit(f"[snapshot] overlay 文件不在快照范围内或不存在：{o}")
        rels = sorted({Path(r) for r in want} | {Path(o) for o in overlay}, key=lambda r: r.as_posix())
        src_of = {r: (DEV if r.as_posix() in overlay else base) for r in rels}
    else:
        rels = _files(DEV)
        src_of = {r: DEV for r in rels}
    for rel in rels:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_of[rel] / rel, dest / rel)
    lines = [f"{_sha(dest / rel)}  {rel.as_posix()}" for rel in rels]
    manifest = "\n".join(lines) + "\n"
    (dest / "MANIFEST.sha256").write_text(manifest, encoding="utf-8")
    if base is not None:
        bm = json.loads((base / "snapshot.json").read_text(encoding="utf-8"))
        now_m = {ln[66:]: ln[:64] for ln in lines}
        diff = sorted(r for r in set(want) | set(now_m) if want.get(r) != now_m.get(r))
        base_info = {"base": bm.get("label"), "base_manifest_sha256": bm.get("manifest_sha256"), "overlay": overlay,
                     "diff_vs_base": [{"path": r, "base_sha256": want.get(r), "sha256": now_m.get(r)} for r in diff]}
    meta = {"label": label, "created_at": now.isoformat(timespec="seconds"), "source": str(DEV), "files": len(rels),
            "manifest_sha256": hashlib.sha256(manifest.encode("utf-8")).hexdigest(),
            "simulator_sha256": {Path(s).name: _sha(dest / s) for s in SIMULATOR if (dest / s).exists()},
            "python": platform.python_version(),
            "excluded": ".env*、*.key、*.pem、data/、runs/、decks/、scenes/、sealed/、__pycache__",
            "usage": "cd <快照目录> && OPC_DATA_DIR=<快照外的目录> <dev>/.venv/bin/python -m onedept.evals.e2 run --provider offline ..."}
    if base_info:
        meta.update(base_info)
    (dest / "snapshot.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    # 快照只读：去掉写权限（需要删除时由思考对话在验收后处理）
    for p in sorted(dest.rglob("*"), key=lambda q: len(q.parts), reverse=True):
        mode = p.stat().st_mode
        p.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    print(f"[snapshot] {dest}  文件 {len(rels)}  清单哈希 {meta['manifest_sha256']}")
    print(f"[snapshot] 模拟器 {meta['simulator_sha256']}")
    if base_info:
        print(f"[snapshot] 底快照 {base_info['base']}；与它不同的文件 {len(base_info['diff_vs_base'])} 个：")
        for d in base_info["diff_vs_base"]:
            print("   ", d["path"], (d["base_sha256"] or "（底快照没有）")[:16], "→", (d["sha256"] or "（新快照没有）")[:16])
    return dest


def verify(snap: Path, against_dev: bool) -> int:
    lines = (snap / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines()
    want = {ln[66:]: ln[:64] for ln in lines if ln.strip()}
    bad = [r for r, h in want.items() if not (snap / r).is_file() or _sha(snap / r) != h]
    extra = [r.as_posix() for r in _files(snap) if r.as_posix() not in want]
    meta = json.loads((snap / "snapshot.json").read_text(encoding="utf-8"))
    mh = hashlib.sha256(("\n".join(lines) + "\n").encode("utf-8")).hexdigest()
    ok = not bad and not extra and mh == meta["manifest_sha256"]
    print(f"[snapshot] {snap.name}：清单 {len(want)} 个文件；哈希不符 {len(bad)}；清单外文件 {len(extra)}；"
          f"清单哈希{'一致' if mh == meta['manifest_sha256'] else '不一致'} → {'通过' if ok else '不通过'}")
    for r in bad[:20] + extra[:20]:
        print("   ", r)
    if against_dev:
        cur = {r.as_posix(): _sha(DEV / r) for r in _files(DEV)}
        diff = sorted({r for r in set(cur) | set(want) if cur.get(r) != want.get(r)})
        print(f"[snapshot] 与当前 dev/ 相比不一致的文件 {len(diff)} 个" + ("（代码在快照后又改过）" if diff else ""))
        for r in diff[:40]:
            print("   ", r, "（只在 dev）" if r not in want else "（只在快照）" if r not in cur else "")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="代码冻结快照（D-013 §4）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make")
    m.add_argument("--label")
    m.add_argument("--out-root", default=str(DEV / "snapshots"))
    m.add_argument("--base", help="以这个已有快照为底（D-025）")
    m.add_argument("--overlay", action="append", default=[], help="取当前 dev/ 的文件（相对路径，可多次）")
    v = sub.add_parser("verify")
    v.add_argument("snapshot")
    v.add_argument("--against-dev", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "make":
        make(a.label, Path(a.out_root), Path(a.base) if a.base else None, a.overlay)
        return 0
    return verify(Path(a.snapshot), a.against_dev)


if __name__ == "__main__":
    sys.exit(main())
