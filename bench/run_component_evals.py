"""Phase 0: component evals. The engine is called directly; no model, no agent, no API key.

    # offline, no downloads: pattern fixtures + this repo's own code + the engine's test suites
    .venv/Scripts/python.exe bench/run_component_evals.py --source fixtures,local

    # SWE-bench Verified (registry built once with build_registry.py; --clone fetches repos)
    .venv/Scripts/python.exe bench/run_component_evals.py --source swebench --limit 30 --clone

    # gate against a previous run: exit 1 if a gated metric dropped
    .venv/Scripts/python.exe bench/run_component_evals.py --source fixtures,local \
        --baseline bench/runs/component/<earlier run>/summary.json

Output: bench/runs/component/<timestamp>/{records.jsonl, summary.json, summary.md}.
Absolute gates: editability truth = 1.0, every engine suite passes, no lean answer over
--lean-cap except a target symbol returned alone.
"""
import argparse
import hashlib
import json
import random
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bench.common import engine, stats  # noqa: E402
from bench.component_evals import (context_recall, editability, graph_correctness,  # noqa: E402
                                   localization, response_size, test_selection)
from bench.component_evals.context import TaskContext  # noqa: E402
from bench.registry import checkout, tasks as registry  # noqa: E402

EVALS = {m.NAME: m for m in (localization, context_recall, editability, test_selection, response_size)}


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", default="fixtures,local", help="comma list: fixtures, local, swebench")
    ap.add_argument("--evals", default=",".join(EVALS), help="comma list of evals to run")
    ap.add_argument("--repo", default=str(ROOT), help="local source: repository to sample (default: this one)")
    ap.add_argument("--sample", type=int, default=40, help="local source: functions to sample")
    ap.add_argument("--registry", help="swebench source: registry JSONL")
    ap.add_argument("--limit", type=int, help="swebench source: tasks, sampled across repos")
    ap.add_argument("--repos", help="swebench source: comma list of repos, e.g. psf/requests")
    ap.add_argument("--ids", help="swebench source: comma list of task ids")
    ap.add_argument("--repos-dir", default=str(checkout.DEFAULT_REPOS_DIR))
    ap.add_argument("--clone", action="store_true", help="allow cloning repos that are not present")
    ap.add_argument("--policies", default="LOCAL_EDIT,DEFAULT,LEAN")
    ap.add_argument("--hops", type=int, default=4, help="tests_for hop budget")
    ap.add_argument("--max-targets", type=int, default=3, help="response_size: targets per task")
    ap.add_argument("--lean-cap", type=int, default=16000, help="gate: max chars of any lean answer")
    ap.add_argument("--tolerance", type=float, default=0.01, help="gate: allowed drop vs baseline")
    ap.add_argument("--baseline", help="summary.json of an earlier run to gate against")
    ap.add_argument("--skip-suites", action="store_true", help="do not run the engine's test suites")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", help="output directory")
    a = ap.parse_args()
    a.sources = [s.strip() for s in a.source.split(",") if s.strip()]
    a.eval_names = [e.strip() for e in a.evals.split(",") if e.strip()]
    a.policies = [p.strip().upper() for p in a.policies.split(",") if p.strip()]
    unknown = set(a.eval_names) - set(EVALS)
    if unknown:
        ap.error(f"unknown evals: {sorted(unknown)}")
    return a


class Recorder:
    def __init__(self, out_dir):
        self.out_dir = out_dir
        self.path = out_dir / "records.jsonl"
        self.records = []

    def add(self, rec):
        self.records.append(rec)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def run_evals(ctx, source, args, rec, extra=None):
    for name in args.eval_names:
        mod = EVALS[name]
        if source not in mod.APPLIES:
            continue
        t = time.time()
        try:
            payload = mod.run(ctx, args)
        except Exception as e:  # noqa: BLE001 -- an engine exception is a result, not a crash
            payload = {"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1500:]}
        rec.add({"source": source, "task_id": ctx.task["task_id"], "eval": name,
                 "seconds": round(time.time() - t, 2), **(extra or {}), **(payload or {})})


def timed_build(root, subdir):
    t = time.time()
    engine.build(root, cache_subdir=subdir, force=True)
    return round(time.time() - t, 2)


def source_fixtures(args, rec):
    for task in registry.load_fixtures():
        root = registry.materialize_fixture(task)
        try:
            build_s = timed_build(root, "bench")
            targets = list(dict.fromkeys(ex["target"] for ex in task["expectations"]))
            ctx = TaskContext(task, root, targets)
            run_evals(ctx, "fixtures", args, rec, {"build_s": build_s, "build_key": task["task_id"]})
            print(f"  fixture {task['task_id']:32} build {build_s}s")
        finally:
            registry.remove_tree(root)


def source_local(args, rec):
    root = Path(args.repo).resolve()
    build_s = timed_build(root, "bench")
    pool = [(f, e) for f, e in engine.function_entries()
            if e.get("kind") not in ("class", "constant", "value") and e.get("start_line")]
    rng = random.Random(args.seed)
    picked = rng.sample(pool, min(args.sample, len(pool)))
    task = {"task_id": f"local:{root.name}", "source": "local"}
    print(f"  local {root} build {build_s}s, {len(pool)} functions, sampled {len(picked)}")
    # one context per sampled function, so a failing target is attributed to that function
    for f, e in picked:
        ctx = TaskContext(dict(task, task_id=f"local:{root.name}:{f}::{engine.qualname(e)}"),
                          root, [engine.target_spec(f, e)])
        run_evals(ctx, "local", args, rec, {"build_s": build_s, "build_key": str(root)})


def source_swebench(args, rec):
    split = lambda s: [x.strip() for x in s.split(",") if x.strip()] if s else None
    tasks = registry.load_swebench(args.registry, args.limit, split(args.repos), split(args.ids), args.seed)
    print(f"  {len(tasks)} SWE-bench tasks")
    for task in tasks:
        tid = task["task_id"]
        try:
            root, applied = checkout.checkout(task, args.repos_dir, allow_clone=args.clone)
            task["_test_patch_applied"] = applied
            build_s = timed_build(root, "bench")
        except Exception as e:  # noqa: BLE001 -- infrastructure, excluded from every eval
            rec.add({"source": "swebench", "task_id": tid, "eval": "_infra",
                     "error": f"{type(e).__name__}: {str(e)[:400]}"})
            print(f"  {tid:40} INFRA_ERROR {str(e)[:120]}")
            continue
        ctx = TaskContext.for_swebench(task, root)
        run_evals(ctx, "swebench", args, rec, {"build_s": build_s, "build_key": tid, "repo": task["repo"]})
        print(f"  {tid:40} build {build_s:6}s  gold symbols {len(ctx.gold_syms)}")


# ----------------------------------------------------------------------------- summary + gates

def summarize(records, args):
    out = {}
    for source in sorted({r["source"] for r in records}):
        rs = [r for r in records if r["source"] == source]
        ids = sorted({r["task_id"] for r in rs})
        s = {"tasks": len(ids),
             "task_set": hashlib.sha1("\n".join(ids).encode()).hexdigest()[:12],
             "infra_errors": sum(1 for r in rs if r["eval"] == "_infra")}
        builds = {r["build_key"]: r["build_s"] for r in rs if "build_key" in r}
        s["build_seconds"] = stats.dist(list(builds.values()))
        for name in args.eval_names:
            er = [r for r in rs if r["eval"] == name]
            if not er:
                continue
            s[name] = EVALS[name].summarize([r for r in er if "error" not in r])
            s[name]["engine_errors"] = sum(1 for r in er if "error" in r)
            s[name]["skipped"] = sum(1 for r in er if "skipped" in r)
        out[source] = s
    return out


def dotted(d, path):
    for part in path.split("."):
        if not isinstance(d, dict) or part not in d:
            return None
        d = d[part]
    return d


def gates(summary, suites, baseline, args):
    rows = []
    for source, s in summary.items():
        ed = s.get("editability")
        if ed and ed.get("editable_snippets"):
            rows.append((f"{source}: editability truth = 100%", ed["truth"] == 1.0,
                         f"{ed['violations']} of {ed['editable_snippets']} editable snippets not verbatim"))
        rsz = s.get("response_size")
        if rsz and rsz.get("lean"):
            big = rsz.get("lean_max_beyond_target", 0)
            rows.append((f"{source}: no lean answer > {args.lean_cap} chars beyond the target itself",
                         big <= args.lean_cap,
                         f"largest beyond the target: {big:,} chars; largest target symbol: "
                         f"{rsz.get('lean_max_target', 0):,} chars"))
        base = (baseline or {}).get(source)
        if base and base.get("task_set") != s.get("task_set"):
            # a different task selection: a drop or gain would say nothing about the engine
            rows.append((f"{source}: baseline comparison", True,
                         f"skipped -- task set {s.get('task_set')} differs from baseline {base.get('task_set')}"))
            base = None
        for name in args.eval_names:
            for key in getattr(EVALS[name], "GATED", ()):
                cur = dotted(s.get(name) or {}, key)
                old = dotted((base or {}).get(name) or {}, key)
                if cur is None or old is None:
                    continue
                rows.append((f"{source}: {name}.{key} no drop vs baseline", cur >= old - args.tolerance,
                             f"{old} -> {cur}"))
    if suites:
        failed = [r["suite"] for r in suites["suites"] if not r["passed"]]
        rows.append(("engine suites all pass", not failed, ", ".join(failed) or "all passed"))
    return [{"gate": g, "ok": ok, "detail": d} for g, ok, d in rows]


def fmt(v):
    if isinstance(v, float):
        return f"{v:.1%}" if 0 <= v <= 1 else f"{v:,.1f}"
    if isinstance(v, dict) and "p50" in v:
        return f"p50 {fmt_num(v['p50'])} / p95 {fmt_num(v['p95'])} / max {fmt_num(v['max'])} (n={v['n']})"
    return "—" if v is None else str(v)


def fmt_num(x):
    if x is None:
        return "—"
    return f"{x:.3f}" if isinstance(x, float) and x < 1 else f"{x:,.0f}"


def render_md(result):
    L = [f"# Component evals — {result['run_id']}", "",
         f"Engine `{result['fingerprint'].get('git_sha', '')[:10]}` on `{result['fingerprint'].get('branch')}`"
         f"{' (src has uncommitted changes)' if result['fingerprint'].get('src_dirty') else ''}"
         f" · sources {', '.join(result['sources'])} · {result['seconds']}s", "", "## Gates", "",
         "| Gate | Result | Detail |", "| --- | --- | --- |"]
    for g in result["gates"]:
        L.append(f"| {g['gate']} | {'PASS' if g['ok'] else '**FAIL**'} | {g['detail']} |")
    for source, s in result["summary"].items():
        L += ["", f"## {source}", "", f"{s['tasks']} tasks (set {s['task_set']}) · build time: "
              f"{fmt(s.get('build_seconds'))} s · infra errors: {s['infra_errors']}"]
        for name, block in s.items():
            if not isinstance(block, dict) or name == "build_seconds":
                continue
            L += ["", f"### {name}", "", "| Metric | Value |", "| --- | --- |"]
            for k, v in block.items():
                if k in ("schema", "examples", "fixture_misses"):
                    continue
                if isinstance(v, dict) and "p50" not in v and "n" not in v:
                    for k2, v2 in v.items():
                        L.append(f"| {k}.{k2} | {fmt(v2)} |")
                else:
                    L.append(f"| {k} | {fmt(v)} |")
            if name == "response_size" and "schema" in block:
                for surface, sc in block["schema"].items():
                    L.append(f"| schema.{surface} | {sc['tools']} tools, {sc['chars']:,} chars |")
            for k in ("examples", "fixture_misses"):
                if block.get(k):
                    L += ["", f"{k}:", ""] + [f"- `{x}`" for x in block[k]]
    if result.get("suites"):
        L += ["", "## Engine suites", "", "| Suite | Result | Seconds |", "| --- | --- | --- |"]
        for r in result["suites"]["suites"]:
            L.append(f"| {r['suite']} | {'pass' if r['passed'] else '**FAIL**'} | {r['seconds']} |")
    return "\n".join(L) + "\n"


def main():
    args = parse_args()
    t0 = time.time()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.out) if args.out else ROOT / "bench" / "runs" / "component" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    rec = Recorder(out_dir)
    fp = engine.fingerprint()
    print(f"component evals {run_id} -> {out_dir}")
    for source in args.sources:
        print(f"[{source}]")
        {"fixtures": source_fixtures, "local": source_local, "swebench": source_swebench}[source](args, rec)
    suites = None
    if not args.skip_suites:
        print("[engine suites]")
        suites = graph_correctness.run_all()
        for r in suites["suites"]:
            print(f"  {r['suite']:45} {'pass' if r['passed'] else 'FAIL'}  {r['seconds']}s")
    summary = summarize(rec.records, args)
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))["summary"] if args.baseline else None
    result = {"run_id": run_id, "sources": args.sources, "evals": args.eval_names,
              "config": {k: v for k, v in vars(args).items() if k not in ("sources", "eval_names")},
              "fingerprint": fp, "seconds": round(time.time() - t0, 1),
              "summary": summary, "suites": suites, "gates": gates(summary, suites, baseline, args)}
    (out_dir / "summary.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    (out_dir / "summary.md").write_text(render_md(result), encoding="utf-8")
    failed = [g for g in result["gates"] if not g["ok"]]
    print(f"\n{len(result['gates']) - len(failed)}/{len(result['gates'])} gates passed -> {out_dir / 'summary.md'}")
    for g in failed:
        print(f"  FAIL  {g['gate']}: {g['detail']}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
