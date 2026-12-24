"""D-025：freeze_snapshot.py make --base <快照> --overlay <文件>。

新快照逐文件取自底快照，只有 overlay 的文件取当前 dev/；与底快照的差异只会是 overlay 那几个文件，
dev/ 里其他后来的改动不带进来。快照目录做成只读，测试结束时先恢复写权限再删。
"""
import json
import stat
import sys
from pathlib import Path

import pytest

DEV = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DEV / "tools"))
import freeze_snapshot as fs  # noqa: E402

BASE = DEV / "snapshots" / "code-freeze-formal-20261223"
TM = "onedept/web/static/tm/tm.js"


def _make_writable(root: Path) -> None:
    for p in [root, *root.rglob("*")]:
        p.chmod(p.stat().st_mode | stat.S_IWUSR)


@pytest.fixture
def out_root(tmp_path):
    yield tmp_path
    _make_writable(tmp_path)


def _manifest(snap: Path) -> dict[str, str]:
    return {ln[66:]: ln[:64] for ln in (snap / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines() if ln.strip()}


@pytest.mark.skipif(not BASE.is_dir(), reason="没有 formal-20261223 快照")
def test_overlay_differs_from_base_only_in_overlay_files(out_root):
    snap = fs.make("t-overlay", out_root, base=BASE, overlay=[TM])
    assert fs.verify(snap, against_dev=False) == 0
    base_m, new_m = _manifest(BASE), _manifest(snap)
    diff = sorted(r for r in set(base_m) | set(new_m) if base_m.get(r) != new_m.get(r))
    assert diff == ([TM] if base_m.get(TM) != fs._sha(DEV / TM) else [])
    meta = json.loads((snap / "snapshot.json").read_text(encoding="utf-8"))
    assert meta["base"] == "formal-20261223" and meta["overlay"] == [TM]
    assert [d["path"] for d in meta["diff_vs_base"]] == diff
    # 模拟器两个冻结文件来自底快照，哈希不变
    base_meta = json.loads((BASE / "snapshot.json").read_text(encoding="utf-8"))
    assert meta["simulator_sha256"] == base_meta["simulator_sha256"]


def test_overlay_requires_base(out_root):
    with pytest.raises(SystemExit):
        fs.make("t-nobase", out_root, base=None, overlay=[TM])
    assert not (out_root / "code-freeze-t-nobase").exists()


@pytest.mark.skipif(not BASE.is_dir(), reason="没有 formal-20261223 快照")
def test_overlay_outside_scope_rejected(out_root):
    with pytest.raises(SystemExit):
        fs.make("t-scope", out_root, base=BASE, overlay=["README.md"])
    assert not (out_root / "code-freeze-t-scope").exists()
