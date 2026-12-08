"""Loading tasks: SWE-bench rows from the registry JSONL, and the pattern fixtures."""
import json
import random
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def load_swebench(path=None, limit=None, repos=None, ids=None, seed=0):
    """Tasks from a registry file. `limit` takes a seeded sample spread across repos, so a small
    run is not 30 Django tasks."""
    path = Path(path or HERE / "data" / "swebench_verified.jsonl")
    if not path.exists():
        raise SystemExit(f"{path} missing -- run bench/registry/build_registry.py first")
    tasks = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    if ids:
        tasks = [t for t in tasks if t["task_id"] in set(ids)]
    if repos:
        tasks = [t for t in tasks if t["repo"] in set(repos)]
    if limit and len(tasks) > limit:
        rng = random.Random(seed)
        by_repo = {}
        for t in tasks:
            by_repo.setdefault(t["repo"], []).append(t)
        for v in by_repo.values():
            rng.shuffle(v)
        picked, order = [], sorted(by_repo)
        while len(picked) < limit:                      # round-robin over repos
            for r in order:
                if by_repo[r] and len(picked) < limit:
                    picked.append(by_repo[r].pop())
        tasks = picked
    # grouped by repo: one working copy per repo, moved from commit to commit
    return sorted(tasks, key=lambda t: (t["repo"], t["task_id"]))


def load_fixtures(names=None):
    """test_patterns.py fixtures as tasks: files to write, and (target, test, hops) expectations."""
    sys.path.insert(0, str(ROOT / "src"))
    sys.path.insert(0, str(ROOT / "src" / "tests"))
    import test_patterns
    out = []
    for name, (files, expectations) in test_patterns.PATTERNS.items():
        if names and name not in names:
            continue
        out.append({"task_id": f"fixture:{name}", "source": "fixture", "files": files,
                    "expectations": [{"target": t, "test": fn, "hops": h} for t, fn, h in expectations]})
    return out


def materialize_fixture(task):
    """Write a fixture's files to a temp dir; the caller deletes it."""
    root = Path(tempfile.mkdtemp(prefix="bench_fx_"))
    for rel, content in task["files"].items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="\n")
    return root


def remove_tree(root):
    shutil.rmtree(root, ignore_errors=True)
