# Blast Radius / Token Reducer Engine: upgrade plan for a coding agent

Written 2026-10-28 from a review of this repository (branch `engine/js-graph-quality`, 69 commits).
Every finding below was checked against the code, the test suites were run, and traversal was timed on
real cached graphs. Work through the tasks **in order**. Each task says why, where, what to do, and
how to prove it is done.

---

## 0. Ready-to-paste prompt for the agent

> You are working in `C:\Users\ajeem\Downloads\downloads\CoderReviewAgent2\token_reducer_system`.
> Read `docs/AGENT_UPGRADE_PLAN.md` fully before changing anything. Follow the "Rules for every task"
> section. Do the tasks in the order given, one task per commit, and run the verification commands
> after each one. Start with Task 0.1 and stop to ask me before any step marked **ASK FIRST**.
> After each task, reply with: what changed, the verification output, and anything you could not do.

---

## 1. Rules for every task

1. **Do not lose existing work.** The working tree has uncommitted changes in 15 files
   (`src/api/locate.py` +304 lines, `src/api/keyword_search.py`, `src/benchmark/sandbox_manager.py`,
   `src/language_config.py`, `README.md`, …) and untracked files (`src/tests/test_index_docs.py`,
   `src/tests/test_keyword_search_js.py`, `bench/`, `learning/`, …). Never run `git checkout -- .`,
   `git reset --hard`, `git clean`, or `git stash drop`. Task 0.1 handles these changes first.
2. **One task = one commit**, message `area: what changed` (match the existing log style, e.g.
   `check_change: …`, `mcp_build_graph: …`). Do not push unless asked.
3. **Behaviour-preserving by default.** Refactors and performance work must leave every test output
   identical. If a task intentionally changes behaviour, add or extend a fixture in
   `src/tests/test_patterns.py` that pins the new behaviour.
4. **Run the full verification after every task** (section 2). A task is not done while any suite fails.
5. **Never print to stdout from code that the MCP server imports** (stdout is the JSON-RPC channel).
   Use `logging` (configured to stderr) or `print(..., file=sys.stderr)`.
6. **Never read, print, log, or commit `.env`.** It holds API keys. It is git-ignored; keep it that way.
7. Stop and **ASK FIRST** before deleting any file that is tracked in git, rewriting history, or
   changing public MCP tool names or parameters.

---

## 2. How to run the tests (current state, and the target state)

The project venv is Python 3.12.0 with the engine dependencies, **but it has no `pytest`**.

Current way to run everything (from `src/`):

```powershell
$env:PYTHONPATH="."; $env:PYTHONIOENCODING="utf-8"
..\.venv\Scripts\python.exe -m pip install pytest          # once (Task 0.2 makes this official)
..\.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider
# Script-style suites that pytest does NOT collect today (see Task 0.3):
foreach ($t in "test_patterns","test_py_graph_quality","test_js_graph_quality","test_java_graph_quality","test_ts_graph_quality","test_incremental_equivalence","test_dynamic_trace") { ..\.venv\Scripts\python.exe "tests\$t.py"; if ($LASTEXITCODE) { "FAILED $t" } }
```

**Baseline measured on 2026-10-28** (record it before you start, so you can compare):

| Suite | Result |
|---|---|
| `pytest tests` | 116 passed, 19 warnings, 5.5 s, but **20 of 40 test files collect 0 tests** |
| `test_patterns.py` (fixtures) | ALL PATTERN FIXTURES PASSED |
| `test_py/js/java/ts_graph_quality.py` | all PASSED |
| `test_incremental_equivalence.py` | PASSED (incremental 0.02 s) |
| `test_dynamic_trace.py` | **FAILS**: `ModuleNotFoundError: No module named 'pytest'` inside `dynamic_trace/trace_pytest.py` (the tracer imports pytest, and the venv has none) |
| The other 13 script-style files | exit code 0 |

Target state after Task 0.3: `python -m pytest src/tests` runs **every** suite and fixture.

---

## Phase 0: foundations (do these first; everything else depends on them)

### Task 0.1: Commit the current work-in-progress safely (ASK FIRST)
- **Why:** 15 modified + several untracked files are not committed. Any refactor on top risks mixing or losing them.
- **Do:** Show me `git status` and `git diff --stat`. Propose a split into logical commits
  (e.g. `locate: …`, `keyword_search: …`, `sandbox_manager: …`, tests). **Do not commit
  `snapshots/vibecoding_metrics.json`** (+95,388 lines of generated metrics; see Task 0.5). Wait for my OK, then commit.
- **Done when:** `git status` shows only the generated files you were told to leave.

### Task 0.2: Declare dev dependencies
- **Why:** The tests and the dynamic tracer need `pytest`, which is in no requirements file, so `test_dynamic_trace.py` fails.
- **Do:** Add `requirements-dev.txt`: `-r requirements.txt`, `pytest>=8`, `pytest-timeout`. Install it in `.venv`.
  In `src/tests/test_dynamic_trace.py`, skip cleanly (with a clear message) if `pytest` cannot be imported, instead of crashing on a missing `trace.json`.
- **Done when:** `test_dynamic_trace.py` passes in the venv, and prints a clear SKIP in an env without pytest.

### Task 0.3: Make pytest collect every test
- **Why:** pytest reports "116 passed" while 20 files contribute **nothing**, including the 52-fixture
  `test_patterns.py`, all four `*_graph_quality.py` suites and `test_incremental_equivalence.py`.
  Two classes are skipped with `PytestCollectionWarning: cannot collect test class … because it has a __init__ constructor`
  (`TestSecurityAnalysis`, `TestSymbolResolution`). Three tests return values instead of asserting
  (`test_context_pack.py::test_python`, `test_qualified_symbol_resolution.py` ×3).
- **Do:**
  - For each script-style file (`test_argument_parameter_mapping, test_cache_repo_switch, test_call_arguments, test_call_arguments_query, test_duplicate_calls, test_dynamic_trace, test_end_to_end_pipeline, test_execution_edges, test_graph_correctness, test_incremental_equivalence, test_individual_query, test_java_graph_quality, test_js_graph_quality, test_patterns, test_py_graph_quality, test_return_propagation, test_security_analysis, test_symbol_resolution, test_ts_graph_quality, test_variable_tracking`):
    add pytest entry points **without** removing the `if __name__ == "__main__"` script mode. Best: one test per fixture via `@pytest.mark.parametrize` over the fixture list (so a failure names the fixture). Minimum: `def test_suite(): assert main() == 0` (make `main()` return a failure count instead of only printing/exiting).
  - Replace `__init__` in `TestSecurityAnalysis` / `TestSymbolResolution` with `setup_method` or fixtures.
  - Turn `return True/False/str` in tests into `assert`s.
  - Add `src/conftest.py` (or `pytest.ini`) that puts `src` on `sys.path`, so `python -m pytest src/tests` works from the repo root.
  - Update `src/tests/run_all_tests.py` to call pytest once (keep it as a thin wrapper) or delete it (ASK FIRST).
- **Done when:** `python -m pytest src/tests --collect-only -q` lists tests from **all 40** files, the
  total is far above 116 (each pattern fixture counted separately), there are 0 collection warnings, and everything passes.

### Task 0.4: Continuous integration
- **Do:** `.github/workflows/tests.yml`: matrix `ubuntu-latest` + `windows-latest`, Python 3.10 / 3.11 / 3.12;
  `pip install -r requirements-dev.txt`; `python -m pytest src/tests -q --timeout=600`. No secrets needed
  (tests make no network calls; keep it that way and mark any future network test with `@pytest.mark.network`, skipped by default).
- **Done when:** the workflow file exists and a local `act`-free dry run (just the commands) passes.

### Task 0.5: Repository hygiene (ASK FIRST before deleting tracked files)
Evidence and actions:
- **Generated data in git:** `snapshots/vibecoding_metrics.json` has a +95,388-line uncommitted diff; `snapshots/task_window_metrics_v3…v7*.json` are tracked outputs.
  → Move generated outputs to a git-ignored `out/` (or `snapshots/generated/`), keep only small, intentional golden files tracked.
- **`.gitignore` gaps:** `.semantic_cache/` (52 MB, untracked) and `bench/.repos/` (cloned benchmark repos inside `bench/`, 87 MB) are not ignored.
  → Add `.semantic_cache/`, `**/.semantic_cache/`, `bench/.repos/`, `bench/runs/`, `out/`.
- **Broken `test_microservice` entry:** it is tracked as a gitlink (mode 160000, a submodule pointer), but there is **no `.gitmodules`**, and it is also listed in `.gitignore`.
  → Pick one: (a) make it a normal fixture folder under `src/tests/fixtures/test_microservice` (recommended), or (b) a proper submodule. Update every path that references it.
- **Duplicate report:** `REAL_GEMINI_BENCHMARK_REPORT.md` and `REAL_GROQ_BENCHMARK_REPORT.md` are **byte-identical** (both say "Evaluated Model: llama-3.1-8b-instant"). One overwrote the other.
  → Find the generator bug (likely a shared output path), regenerate or delete the wrong one.
- **Root clutter:** ~29 report `.md` files and 11 `generate_*report*.py` scripts (`generate_task_window_v2…v9_report.py` are successive versions of one script).
  → Keep `README.md` at the root. Move reports to `reports/` and scripts to `scripts/`; delete superseded `v2…v8` generators if v9 covers them (ASK FIRST; git history keeps them).
- **`archive/`** (old abandoned/duplicate code, 1 MB): nothing imports it. → Delete (ASK FIRST; history keeps it).
- **Done when:** `git status` is clean after a test run (tests no longer dirty tracked files), and the root has README + config files + a few folders.

---

## Phase 1: correctness and safety bugs

### Task 1.1: stdout writes that can corrupt the MCP stream (CRITICAL, reproduced)
- **Reproduced 2026-10-28:** the real server was run over stdio, `mcp_build_graph(watch=True)` was called on a temp repo with
  402 Python functions, and one function was appended to `app.py`. Result: 7 non-JSON lines on stdout
  (`[Watcher] Detected changes in: ['app.py']`, blank lines, `====` and `🔥 INCREMENTAL GRAPH UPDATE` banners), and the next
  `tools/call` (`mcp_find_symbols`) got no parseable response within 60 s. On a 2-function repo nothing showed up, because
  `print()` output stays in Python's 8 KB stdout buffer when stdout is a pipe. Real repos overflow it, mostly because of the full-graph dump below.
- **Why:** `src/api/mcp_server.py` speaks JSON-RPC over **stdout**. It wraps graph builds in
  `redirect_stdout_to_stderr()`, but other code prints to stdout outside that wrapper:
  - `incremental_runtime/graph_watcher.py:83` and `:95`: `print(f"[Watcher] Detected changes in: …")` runs on a **background thread**
    started by `mcp_build_graph(watch=True)`. Any file change writes plain text into the protocol stream.
  - `incremental_runtime/incremental_graph_manager.py:122-175`: banners, and at `:135` **`print("loaded graph(inside incremental_graph_manager):", graph)` prints the entire graph**.
  - Also: `impact_engine/taint_traversal_engine.py` (13 prints), `semantic_core/graph_builder.py` (9), `build_graph.py` (14), `context_engine/context_extractor.py` (6).
  - `contextlib`-style stdout swapping is process-wide and not thread-safe, so it cannot protect the watcher thread anyway.
- **Do:**
  - Replace these prints with `logging.getLogger(__name__)` calls. Delete the full-graph dump.
  - In `mcp_server.py` `__main__`, configure `logging.basicConfig(stream=sys.stderr, level=os.getenv("BLAST_LOG", "WARNING"))`.
  - Belt and braces: at server start, keep a handle to the real stdout for the MCP transport and point `sys.stdout` at stderr for the process lifetime, if FastMCP allows it (check how `mcp.run()` obtains stdout; if it reads `sys.stdout` lazily, do not do this).
- **Test:** `src/tests/test_mcp_stdout_clean.py`: start `python src/api/mcp_server.py` as a subprocess, send `initialize`, `tools/call mcp_build_graph` with `watch=true` on a temp repo, edit a file in the temp repo, wait for the watcher interval, call another tool, and assert **every stdout line parses as JSON**.
- **Done when:** that test passes and `grep -rnE "^\s*print\(" src --include=*.py` shows no stdout prints in modules imported by `mcp_server.py` (CLI-only modules may keep them).

### Task 1.2: Watch mode never updates the served graph (CRITICAL, reproduced) + the race that fixing it creates
- **Reproduced 2026-10-28** (same run as Task 1.1): after the edit, `mcp_find_symbols("brand_new_function")` returned `"hits": []`
  and `mcp_skeleton(app.py)` still listed only the original functions.
- **Root causes:**
  1. `mcp_server.py` (~line 328) gives the watcher a **brand-new `GraphBuilder`** wrapped in a new `IncrementalGraphManager`.
     The watcher writes its result to `self.manager.graph_builder.graph` (`graph_watcher.py` ~line 89), i.e. to that private builder.
     `SERVER_STATE["graph"]` / `SERVER_STATE["builder"]`, which every tool reads, are never touched.
  2. `IncrementalGraphManager.run_incremental_update` starts from `snapshot_manager.load_snapshot("latest")`
     (`<repo>/.semantic_cache/latest.json`), which the server never writes (it uses `graph.json` + `file_hashes.json`).
     On the first change there is no `latest.json`, so it saves the old graph and **returns without applying the change**.
     The watcher has already reset its mtime baseline, so that change is lost for good. Later changes are applied to that stale snapshot copy.
  3. `GraphWatcher._should_watch` only accepts `.js`, `.jsx`, `.py`, so `.ts`/`.tsx`/`.java` edits are never seen.
  4. It uses its own mtime-only scan (`mtime > old`) instead of `ChangeDetector` (see Task 2.3).
- **Why the existing test passes:** `test_realtime_sync.py` calls `manager.save_graph_snapshot(graph)` itself before starting the watcher,
  and asserts on the watcher's own `builder.graph`. It never goes through `mcp_build_graph`'s wiring, which is where the bug is.
- **Do:**
  - On change, run the **same incremental path `mcp_build_graph` already uses** for cached rebuilds (`ChangeDetector` + `incremental_update.apply_update`
    against `SERVER_STATE["builder"]`), then publish the result with a single reference swap under `SERVER_STATE["lock"]`
    (`SERVER_STATE["graph"] = new_graph`), and commit `file_hashes.json` after the snapshot is written (same crash-safety rule as the cached path).
  - Drop the separate `latest.json` snapshot, or make it the same file the server uses. There must be one source of truth.
  - Watch every extension the engine indexes (take it from `language_config`).
  - **Race:** once the watcher really updates the live graph, tools must not read a half-updated one. Today they read without the lock;
    that is harmless only because the watcher never touches the live graph. Make each tool take the current graph reference once at the start
    (copy-on-write: the watcher builds a new graph and swaps the reference), or have tools take the lock.
- **Tests:**
  - Extend the stdio test from Task 1.1: after the edit, `mcp_find_symbols("brand_new_function")` must return the new function within 5 s,
    for a `.py`, a `.ts` and a `.java` file.
  - A stress test: watcher updates in a loop in one thread and 200 `mcp_impact_analysis` calls in another; no exceptions, and every result
    equals either the old or the new graph's answer.
  - Rewrite `test_realtime_sync.py` to go through `mcp_build_graph(watch=True)`, not through a hand-built manager.

### Task 1.3: Silent failures from broad `except` (HIGH)
- **Why:** non-test code has **193 broad `except Exception` / `except:` handlers, 60 of them bare `except:`**. Top files:
  `context_engine/context_extractor.py` 50, `api/mcp_server.py` 21, `api/locate_combined.py` 19, `api/context_pack.py` 19.
  This already caused one real bug (policy name `BUG_FIX` → `KeyError` swallowed → every such task silently got **zero context**; see the comment in `impact_engine/traversal_policy.py`). For a model, an empty result reads as "nothing relevant", not as an error.
- **Do:**
  - Replace every bare `except:` with a specific exception type, or at minimum `except Exception`, plus `logger.exception(...)`.
  - In MCP tools, return structured errors: `{"error": str(e), "error_type": type(e).__name__, "tool": "<name>"}`, and **never** return an empty success after an exception.
  - Where a fallback is intentional (e.g. a parse failure on one file), log it at DEBUG with the file path and count it in `mcp_show_graph_metrics` (e.g. `files_failed_to_parse`).
- **Done when:** `grep -rnE "except:\s*$" src --include=*.py | grep -v tests` returns 0, and a test that forces an internal error (monkeypatch a traversal method to raise) sees `error_type` in the tool response.

### Task 1.4: The optional Flask API
- **Why:** `src/api/server.py` ends with `app.run(debug=True, port=5000)`. Werkzeug's debugger allows code execution if it is ever exposed. `flask` is also not in any requirements file, and nothing in `src/` uses `server.py`.
- **Do (ASK FIRST which):** either delete `server.py` (and its references in `DEPENDENCY_MAP.md`), or keep it with `debug=False`, `host="127.0.0.1"`, an optional `requirements-http.txt` containing `flask`, and a note in the README.

### Task 1.5: Deprecations that will break on newer Python
- `api/mcp_server.py:492`: `datetime.datetime.utcnow()` → `datetime.datetime.now(datetime.UTC)`.
- `benchmark/sandbox_manager.py:126`: `shutil.rmtree(..., onerror=...)` → `onexc=` on 3.12+ (keep `onerror` for 3.10/3.11).
- **Done when:** `pytest -W error::DeprecationWarning src/tests` passes.

### Task 1.6: Hardcoded personal paths
- `benchmark/run_comparison_harness.py:168`, `run_gemini_harness.py:34`, `run_groq_harness.py:25`, `task_runner.py:32`: `C:\Users\ajeem\Downloads\downloads\testing\testing1`.
- `build_graph.py:542`: `TARGET_DIR = r"C:\Users\ajeem\...\test_microservice"`.
- **Do:** take paths from CLI arguments (`argparse`) with an env-var fallback (`BLAST_BENCH_REPO`), and fail with a clear message when missing. No user paths in source.

---

## Phase 2: performance

### Task 2.1: Index the traversal (biggest win)
- **Evidence (measured 2026-10-28, `find_upstream_nodes(max_depth=3)`, 20 random targets, this venv):**

  | Cached graph | Functions | Edges | Avg time per query | Edges returned |
  |---|---:|---:|---:|---:|
  | psf/requests | 780 | 1,507 | 4 ms | 8 |
  | pallets/flask | 1,729 | 3,300 | 11 ms | 9 |
  | pytest-dev/pytest | 5,553 | 12,691 | 67 ms | 16 |
  | `.semantic_cache/bench` | 9,614 | 20,478 | 97 ms | 10 |

  Time grows with the **total** edge count, not with the result size: `GraphTraversal.find_upstream_nodes` and
  `find_downstream_nodes` scan **every edge for every dequeued node** (O(V·E)). They also call `node_equals`, which runs
  `os.path.normpath` on both files **per comparison**, and de-duplicate with `if edge_dict not in results` (O(R²)).
  `mcp_tests_for`, `mcp_context_pack` and `check_change` run many traversals per call, so this multiplies.
  On a 200k-edge monorepo, extrapolating linearly, a single query costs about 1 s.
- **Critical subtlety, read before coding:** `node_equals` is **not** a plain key equality. For FUNCTION nodes it matches on
  normalized file + function, and only narrows by `class` / `function_line` **when both sides have them**. DATABASE nodes
  match on `model` alone. MIDDLEWARE/ROUTE have their own rules (read the whole function). A naive `key = (type, file, function, class)` dict
  would change results.
- **Do:**
  1. Precompute, once per graph version, `norm_file` for every node endpoint (store it on the edge dicts or in a side table).
  2. Build `inc[coarse_key]` and `out[coarse_key]` lists, where `coarse_key` is exactly the part every match requires:
     FUNCTION/MIDDLEWARE → `(type, norm_file, function)`, DATABASE → `("DATABASE", model)`, ROUTE → whatever `node_equals` always compares.
  3. In BFS, fetch the bucket for the current node's coarse key, then apply the **existing `node_equals`** to each candidate.
     That keeps semantics identical while touching only plausible edges.
  4. Keep `visited` keyed by `str(current)` in this task (same semantics). Replace the `results` list membership test with a set of
     `(edge index, depth)` or of a frozen edge key, preserving output order.
  5. Invalidate or rebuild the index when the graph changes (build, incremental update, trace merge). Cache it on the `GraphTraversal` instance keyed by `id(graph)` + a version counter.
- **Differential test (required):** `src/tests/test_traversal_equivalence.py` runs old and new traversal (keep the old one as `_find_upstream_nodes_reference`
  for the test) on every fixture graph **and** on the cached graphs above if present, for 200 random targets × both directions × depths {1, 2, 3, None},
  with and without `min_confidence` and `include_tests`. Assert identical lists (same order).
- **Done when:** equivalence passes and the timing table above drops to **≤ 5 ms/query** on the 20k-edge graph. Add the timing script as
  `scripts/bench_traversal.py` and paste before/after numbers into the commit message.

### Task 2.2: Profile the rest of the hot paths
- Profile `mcp_build_graph` (full build) and `mcp_context_pack` on the pytest repo with `python -m cProfile -o out/prof.pstats` and `snakeviz` or `pyinstrument`.
- Likely candidates (verify, don't assume): JSON encode/decode of 20–40 MB snapshots (try `orjson` as an optional dependency with a fallback), repeated path normalization, regex compilation inside loops.
- **Done when:** a short `docs/PERFORMANCE.md` lists the top 10 functions by cumulative time before and after, and any change is covered by existing tests.

### Task 2.3: One change detector, not two
- **Why:** `incremental_runtime/graph_watcher.py` has its own mtime scan and only checks `mtime > old` (misses same-mtime writes and clock skew), while `change_detector.py` already does mtime+size and then SHA-256.
- **Do:** make the watcher call `ChangeDetector` (two-tier check) and debounce bursts (e.g. 300 ms after the last change). Remove the duplicate scan.
- **Done when:** `test_realtime_sync.py` and `test_incremental_equivalence.py` pass, plus a new test where a same-size, same-mtime content change (set the mtime back with `os.utime`) is still detected.

---

## Phase 3: code structure (pure refactors, behaviour-preserving)

Do these only after Phase 0 (so the tests are a real safety net). One module per commit, and the tests must stay green after each.

### Task 3.1: Remove dead code in `build_graph.py`
- **822 of its 1,693 lines are comments**, mostly old commented-out implementations and paths (`:537`, `:774`, `:1144`).
- Delete commented-out code blocks (git history keeps them). Keep real explanatory comments.

### Task 3.2: Split the giant modules
| File | Lines | Suggested split |
|---|---:|---|
| `semantic_core/graph_builder.py` | 4,414 | `builder_core.py` (orchestration and finalize fixpoint), `resolution/` (imports, aliases, receiver types), `dispatch.py` (dispatch tables, `resolve_dispatch_calls`), `class_model.py` (class attributes, MRO), `taint_pass.py` |
| `context_engine/context_extractor.py` | 1,969 | Check what still uses it (`mcp_server.py`, `main.py`, `build_graph.py`, `api/server.py`, `validation/…`) versus the newer `api/context_pack.py`. Merge the overlapping logic or document which is canonical. |
| `api/mcp_server.py` | 1,894 | Keep thin `@mcp.tool()` wrappers in `mcp_server.py`; move logic to `api/tools/{graph,impact,tests_for,skeleton,find_symbols,neighbors}.py` |
| `api/context_pack.py` | 1,454 | `pack.py` (build_pack), `check_change.py` (diff → functions → tests), `runners.py` (test command detection and execution) |

- **Rule:** move code, don't rewrite it. Re-export the old names from the old module for one release so imports in tests and benchmarks keep working.

### Task 3.3: Typed nodes and edges
- Nodes and edges are raw dicts everywhere (which is why traversal used `str(dict)` as a key). Introduce `TypedDict`s
  (`FunctionNode`, `RouteNode`, `DatabaseNode`, `Edge`) in `semantic_core/types.py` and annotate the `impact_engine` and `api/tools` modules first.
- Add `mypy` (non-strict) for `src/impact_engine` and `src/api` to CI.

---

## Phase 4: engine features and accuracy

### Task 4.1: Faster tracer on Python 3.12+
- `dynamic_trace/trace_pytest.py` uses `sys.setprofile` (documented overhead 2–4× on the test run).
- On 3.12+, use `sys.monitoring` (PEP 669) with `PY_START` / `CALL` events, falling back to `setprofile` on older versions. Output format must not change.
- **Done when:** `test_dynamic_trace.py` passes on both paths, and a measured overhead comparison on one repo's test suite is in the commit message.

### Task 4.2: Confidence calibration report
- After a trace merge, report for each static confidence label (`name-unique`, `candidates`, `dispatch`, `dynamic`, `convention`, `nested`) what fraction of edges the trace **confirmed** vs **contradicted** (only for callers that actually ran).
- Expose it in `mcp_show_graph_metrics` as `confidence_calibration`. This turns the ranks into measured precision numbers, which matters both for choosing defaults and for the README.

### Task 4.3: DATABASE node granularity (decide, then document)
- `node_equals` treats all DATABASE nodes with the same `model` as one node (`User.find` == `User.deleteOne`). So the upstream blast radius of a delete includes every reader of that model.
- **ASK FIRST:** keep table-level (high recall), or add an opt-in `db_granularity="operation"` parameter. Either way, document it in `docs/GRAPH_SCHEMA.md` and add a fixture that pins the chosen behaviour.

### Task 4.4: Empty regression selections
- The README reports that test selection returns nothing on about 4 of 30 tasks (class attributes or import-time generated tests).
- When `mcp_tests_for` finds no function-level test, return `fallback: "file-level"` with test files that import the target module, plus `reason`. When even that is empty, say so explicitly (`"tests": [], "reason": "no static path; run dynamic_trace"`).
- **Done when:** a fixture with an import-time generated test returns a non-empty fallback with a reason.

### Task 4.5: Languages without fixtures (optional, larger)
- Go, Rust, C, C++ have `.scm` query files but no fixture suites (stated in the README). Before claiming them, add `test_go_graph_quality.py` (etc.) following `test_java_graph_quality.py`: one real small repo, a resolution-rate check, and 5 to 10 fixtures for common shapes (methods with receivers, interfaces, package imports).

---

## Phase 5: packaging and documentation

### Task 5.1: Packaging
- Add `pyproject.toml` (name `blast-radius-mcp`, `requires-python = ">=3.10"`, dependencies from `requirements.txt`, extras `locate` (from `requirements-locate.txt`) and `dev`).
- Console script: `blast-radius-mcp = api.mcp_server:main` (add `main()`). Then `pipx install .` works, and MCP client configs can use `"command": "blast-radius-mcp"` instead of a path plus `PYTHONPATH`.

### Task 5.2: Make the docs true
Verified inaccuracies in `PROJECT_MASTER_GUIDE.md` (and `DOCUMENTATION_INDEX.md`, which mirrors it):
- Install step lists `pip install tree-sitter tree-sitter-javascript fastmcp …`, but the real deps are in `requirements.txt` (`mcp`, all tree-sitter grammars).
- It names `test_graph_builder.py`, which does not exist, and says "11 unit test modules" (there are 40 test files).
- It describes `api/server.py` as the "Flask HTTP REST API server" (see Task 1.4).
- Its tool table lists 8 tools; the server exposes ~15 (`mcp_find_symbols`, `mcp_skeleton`, `mcp_tests_for`, `mcp_context_pack`, `mcp_neighbors`, `mcp_file_dependents`, `mcp_expand_signature`, …).
- **Do:** make `README.md` the single source of truth; generate the tool table from the `@mcp.tool()` docstrings with a small script
  (`scripts/gen_tool_docs.py`) and test that the README table matches it. Reduce `PROJECT_MASTER_GUIDE.md` to a link or delete it (ASK FIRST).
  Add `CONTRIBUTING.md` with the exact test commands from section 2.

### Task 5.3: Benchmark hygiene
- Every number in the README should be reproducible: add `scripts/reproduce_readme_numbers.md` listing, for each table, the command, the dataset or commit, and where the raw output lives.
- Report sample sizes next to percentages (the README already notes 30 tasks / one repo per language; keep that honesty everywhere).

---

## Summary checklist

| # | Task | Priority | Risk |
|---|---|---|---|
| 0.1 | Commit the WIP safely | P0 | ASK FIRST |
| 0.2 | requirements-dev, fix dynamic trace test | P0 | low |
| 0.3 | pytest collects all 40 files | P0 | low |
| 0.4 | CI | P0 | low |
| 0.5 | Repo hygiene (gitignore, generated files, gitlink, duplicate report, root clutter) | P0 | ASK FIRST for deletions |
| 1.1 | No stdout writes in the MCP process (watch mode breaks the session) | P0, critical | medium |
| 1.2 | Watch mode never updates the served graph + the race once it does | P0, critical | medium |
| 1.3 | Broad excepts → structured errors | P1 | medium |
| 1.4 | Flask debug server | P1 | ASK FIRST |
| 1.5 | Deprecations | P2 | low |
| 1.6 | Hardcoded paths | P1 | low |
| 2.1 | Indexed traversal (97 ms → ≤5 ms) | P1 | medium, needs a differential test |
| 2.2 | Profile build and pack | P2 | low |
| 2.3 | One change detector in the watcher | P2 | low |
| 3.1 | Delete dead code in build_graph.py | P2 | low |
| 3.2 | Split giant modules | P2 | medium |
| 3.3 | TypedDicts + mypy | P3 | low |
| 4.1 | sys.monitoring tracer | P3 | low |
| 4.2 | Confidence calibration | P2 | low |
| 4.3 | DATABASE granularity decision | P3 | ASK FIRST |
| 4.4 | Explicit test-selection fallbacks | P2 | low |
| 4.5 | Go/Rust/C/C++ fixtures | P3 | large |
| 5.1 | pyproject + console script | P2 | low |
| 5.2 | Accurate docs | P2 | low |
| 5.3 | Reproducible benchmarks | P3 | low |
