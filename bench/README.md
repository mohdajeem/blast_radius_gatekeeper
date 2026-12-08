# bench — measuring the engine

Phase 0 of the benchmark design: **component evals**. They call the engine in-process, with no
model, agent or API key, and they gate on regressions.

| Eval | Question | Sources |
| --- | --- | --- |
| `localization` | Does `find_symbols` / `locate` rank the fix's file and function in the top k? | swebench |
| `context_recall` | Given the gold target, do the returned snippets contain the lines the fix edits, and how much of the output is the fixed code? Per policy: `LOCAL_EDIT`, `DEFAULT`, `LEAN` | swebench |
| `editability` | Is every snippet labelled `editable` really a contiguous, verbatim block, so a SEARCH/REPLACE edit can quote it? | all |
| `test_selection` | Do `tests_for` results include the FAIL_TO_PASS tests, and what share of the suite gets re-run? | swebench, fixtures |
| `response_size` | Characters the agent reads back per tool call, and the tool-schema size, on the full and lean surfaces | swebench, local |
| `graph_correctness` | The engine's own fixture and quality suites | — |

## Run

```bash
# offline: pattern fixtures + a sample of this repo's functions + the engine suites
.venv/Scripts/python.exe bench/run_component_evals.py --source fixtures,local

# SWE-bench Verified: export the registry once from the Hugging Face cache (needs pyarrow)
python bench/registry/build_registry.py
.venv/Scripts/python.exe bench/run_component_evals.py --source swebench --repos psf/requests --clone

# gate against an earlier run (exit 1 if a gated metric drops by more than --tolerance)
.venv/Scripts/python.exe bench/run_component_evals.py --source fixtures,local --baseline bench/runs/component/<run>/summary.json
```

Each run writes `bench/runs/component/<timestamp>/` with `records.jsonl` (one line per task and
eval), `summary.json` (including the engine fingerprint) and `summary.md`.

Absolute gates: editability truth is 100%, every engine suite passes, and no lean answer
exceeds `--lean-cap` characters unless it is the target symbol alone (the cap never truncates
the code that was asked for). Gates against a baseline: localization top-5, fix-line recall per
policy, FAIL_TO_PASS recall, fixture reach rate.

Sizes are counted in characters, which are exact. Billed tokens are measured in the agent-run
phases.

## Layout

```
common/        engine wrapper, gold-patch parsing, snippet-to-line alignment, stats
registry/      SWE-bench export, task + fixture loading, repo checkout (partial clones)
component_evals/  one module per eval: run(ctx, cfg) per task, summarize(records)
run_component_evals.py   CLI, summary, gates
```

Generated data (`registry/data/`), clones (`.repos/`) and output (`runs/`) are gitignored.
