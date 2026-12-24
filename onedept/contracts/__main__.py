"""公开接口约定工具（封存集编写者可用，不需要读其他代码）。

  python -m onedept.contracts validate <场景.json | E1条目.jsonl> ...
  python -m onedept.contracts leakcheck <场景.json> ... [--out 目录]
  python -m onedept.contracts preview <场景.json> [--n 15] [--strength 1.0]
  python -m onedept.contracts schema [--out contracts/schemas]
  python -m onedept.contracts manifest <目录>            # 生成 MANIFEST.sha256（不含自身）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

from ..config import CONTRACTS_DIR
from .models import export_schemas
from .validate import validate_e1_file, validate_scene_file


def _is_e1(path: Path) -> bool:
    if path.suffix == ".jsonl":
        return True
    try:
        head = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if isinstance(head, list):
        return True
    return head.get("schema_version", "").startswith("e1item")


def _expand(paths: list[str], exts=(".json", ".jsonl")) -> list[Path]:
    out = []
    for p in paths:
        pp = Path(p)
        if pp.is_dir():
            out += sorted(x for x in pp.rglob("*") if x.suffix in exts and not x.name.endswith(".leakcheck.json")
                          and x.name != "MANIFEST.sha256")
        else:
            out.append(pp)
    return out


def cmd_validate(args) -> int:
    bad = 0
    for p in _expand(args.paths):
        if _is_e1(p):
            items, errs = validate_e1_file(p)
            label = f"E1 {len(items)} 条"
        else:
            sc, errs = validate_scene_file(p)
            label = "场景"
        if errs:
            bad += 1
            print(f"不通过  {p}（{label}）")
            for e in errs:
                print(f"   - {e}")
        else:
            print(f"通过    {p}（{label}）")
    return 1 if bad else 0


def cmd_leakcheck(args) -> int:
    from ..simulator.leak import check_scene
    bad = 0
    for p in _expand(args.paths, (".json",)):
        sc, errs = validate_scene_file(p)
        if errs:
            print(f"不通过  {p}：场景校验失败，先运行 validate")
            bad += 1
            continue
        rep = check_scene(sc)
        if args.out:
            out = Path(args.out)
            out.mkdir(parents=True, exist_ok=True)
            (out / f"{sc.scene_id}.leakcheck.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{'通过' if rep['pass'] else '不通过'}  {sc.scene_id}：上报 {rep['reports']} 条，其中根因引发 "
              f"{rep['reports_caused_by_root_cause']} 条，带线索 {rep['reports_with_clue']} 条")
        for x in rep["fails"]:
            print(f"   ✗ {x}")
        for x in rep["warnings"]:
            print(f"   ! {x}")
        bad += 0 if rep["pass"] else 1
    return 1 if bad else 0


def cmd_preview(args) -> int:
    from ..simulator.engine import shift_of, simulate
    sc, errs = validate_scene_file(args.path)
    if errs:
        print("\n".join(errs))
        return 1
    run = simulate(sc, strength=args.strength)
    fs = run.failures
    print(f"{sc.scene_id}：{sc.days} 天，故障上报 {len(fs)} 条，结构化事件 {sum(e.logged for e in run.events)} 条"
          f"（另有未记录事件 {sum(not e.logged for e in run.events)} 条）")
    print("按班次：", dict(Counter(shift_of(f.t % 1440) for f in fs)))
    print("按根因归因：", dict(Counter(f.caused_by or "基础故障" for f in fs)))
    print("按设备（前 8）：", Counter(f.equipment for f in fs).most_common(8))
    step = max(1, len(fs) // args.n)
    for f in fs[::step][: args.n]:
        print(f"  第{f.t // 1440}天 {shift_of(f.t % 1440)}班 {f.equipment:<6} {f.mode_id:<14} {f.caused_by or '-':<4} {f.text}")
    return 0


def cmd_schema(args) -> int:
    out = Path(args.out or CONTRACTS_DIR / "schemas")
    out.mkdir(parents=True, exist_ok=True)
    for name, sch in export_schemas().items():
        (out / name).write_text(json.dumps(sch, ensure_ascii=False, indent=1), encoding="utf-8")
        print("写入", out / name)
    return 0


def cmd_manifest(args) -> int:
    root = Path(args.dir)
    lines = []
    for p in sorted(x for x in root.rglob("*") if x.is_file() and x.name != "MANIFEST.sha256"):
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        lines.append(f"{h}  {p.relative_to(root).as_posix()}")
    (root / "MANIFEST.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"写入 {root / 'MANIFEST.sha256'}：{len(lines)} 个文件")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m onedept.contracts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("validate"); a.add_argument("paths", nargs="+"); a.set_defaults(fn=cmd_validate)
    a = sub.add_parser("leakcheck"); a.add_argument("paths", nargs="+"); a.add_argument("--out"); a.set_defaults(fn=cmd_leakcheck)
    a = sub.add_parser("preview"); a.add_argument("path"); a.add_argument("--n", type=int, default=15)
    a.add_argument("--strength", type=float, default=1.0); a.set_defaults(fn=cmd_preview)
    a = sub.add_parser("schema"); a.add_argument("--out"); a.set_defaults(fn=cmd_schema)
    a = sub.add_parser("manifest"); a.add_argument("dir"); a.set_defaults(fn=cmd_manifest)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
