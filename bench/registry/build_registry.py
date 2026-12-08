"""SWE-bench parquet -> bench/registry/data/<name>.jsonl, one task per line.

Reads the copy the Hugging Face cache already holds, so nothing is downloaded. Needs pyarrow,
which the engine's .venv does not carry: run it with any Python that has it, once.

    python bench/registry/build_registry.py                       # SWE-bench Verified
    python bench/registry/build_registry.py --parquet <file> --name swebench_lite
"""
import argparse
import glob
import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
HF_HUB = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")) / "hub"


def find_parquet(dataset="SWE-bench--SWE-bench_Verified"):
    hits = sorted(glob.glob(str(HF_HUB / f"datasets--{dataset}" / "snapshots" / "*" / "data" / "test-*.parquet")))
    if not hits:
        raise SystemExit(f"no cached parquet for {dataset} under {HF_HUB}; pass --parquet")
    return hits[-1]


def _list(v):
    if isinstance(v, str):
        return json.loads(v) if v.strip() else []
    return list(v or [])


def to_task(row, source):
    return {
        "task_id": row["instance_id"],
        "source": source,
        "language": "python",
        "repo": row["repo"],
        "base_commit": row["base_commit"],
        "issue": row["problem_statement"],
        "gold_patch": row["patch"],
        "test_patch": row["test_patch"],
        "fail_to_pass": _list(row.get("FAIL_TO_PASS")),
        "pass_to_pass": _list(row.get("PASS_TO_PASS")),
        "created_at": str(row.get("created_at") or ""),
        "version": str(row.get("version") or ""),
        "difficulty": row.get("difficulty") or "",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--parquet", help="parquet file (default: cached SWE-bench Verified)")
    ap.add_argument("--name", default="swebench_verified")
    args = ap.parse_args()
    import pyarrow.parquet as pq
    path = args.parquet or find_parquet()
    rows = pq.read_table(path).to_pylist()
    out = HERE / "data" / f"{args.name}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(to_task(r, args.name), ensure_ascii=False) + "\n")
    repos = {}
    for r in rows:
        repos[r["repo"]] = repos.get(r["repo"], 0) + 1
    print(f"{len(rows)} tasks -> {out}")
    for repo, n in sorted(repos.items(), key=lambda kv: -kv[1]):
        print(f"  {n:4d}  {repo}")


if __name__ == "__main__":
    main()
