# CI PR Blast-Radius Gatekeeper

**Ship faster without blind merges.** Blast-Radius Gatekeeper is a deterministic, zero-custody PR gate built on Tree-sitter ASTs, inter-procedural call graphs, taint traversal, incremental `.semantic_cache`, and runtime trace fusion (`dynamic_trace`). It runs only the tests your diff actually reaches on both `base` and `head`, separates new regressions from pre-existing or flaky failures, and flags untouched duplicate clones.

---

## Verified Real-Repo Benchmarks
Zero LLM calls, deterministic AST + call-graph + isolated `base` vs. `head` `git worktree` execution:

| Repository | Language | Functions Indexed | Targeted Tests | Suite Reduction | Differential Result | Wall Time |
| :--- | :--- | :---: | :---: | :---: | :--- | :---: |
| **`pallets/flask`** (`flash()` regression) | Python | `1,779` | `2 / 27` files | **`92.6%`** | Caught `3 / 3` `NEW_REGRESSION` (`BLOCK`) | **`6.44s`** |
| **`markedjs/marked`** (`createLheading` PR) | TypeScript / JS | `1,422` | `1 / 10` files | **`90.0%`** | Separated `PRE_EXISTING_FAILURE` (`PASS`) | **`8.11s`** |

See [BENCHMARK_REPORT.md](BENCHMARK_REPORT.md) for details.

---

## Copy-Paste GitHub Actions Workflow
Supports both `pull_request` and GitHub Merge Queue (`merge_group`), with `.semantic_cache` persistence and idempotent PR comment updates:

```yaml
name: Blast-Radius PR Gate
on:
  pull_request:
    types: [opened, synchronize, reopened]
  merge_group:

permissions:
  contents: read
  pull-requests: write

jobs:
  blast-radius-gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - uses: actions/cache@v4
        with:
          path: .semantic_cache
          key: ${{ runner.os }}-runner-graph-v1-${{ github.event.pull_request.base.sha || github.event.merge_group.base_sha }}
          restore-keys: |
            ${{ runner.os }}-runner-graph-v1-${{ github.event.repository.default_branch }}-
            ${{ runner.os }}-runner-graph-v1-

      - uses: ./
        with:
          repo-path: "."
          base-ref: ${{ github.event.pull_request.base.sha || github.event.merge_group.base_sha }}
          head-ref: ${{ github.event.pull_request.head.sha || github.event.merge_group.head_sha }}
          run-tests: "true"
          retry-regressions: "1"
          fail-on: "BLOCK"
          pr-id: ${{ github.event.pull_request.number || 'merge-queue' }}
```

---

## Quickstart CLI
Install locally via `pip install -e .` (or invoke `PYTHONPATH=src python -m blast_radius.cli`):

```bash
# 1. Pre-warm .semantic_cache for a base branch/SHA
blast-radius cache-warm --repo . --base main

# 2. Run blast-radius analysis + differential base-vs-head targeted tests (with flaky retry)
blast-radius check --repo . --base origin/main --head HEAD --run-tests --retry-regressions 1 --format markdown

# 3. Explain blast radius (callers, taint flows, impacted tests) for a symbol
blast-radius explain-symbol "src/api/context_pack.py::check_change" --repo .
```

## MCP Server Integration
[mcp_server.py](src/api/mcp_server.py) exposes `get_pr_blast_radius(repo_path="", base_ref="HEAD", head_ref="WORKING", run_tests=False, max_depth=3)` alongside `mcp_context_pack`, `mcp_check_change`, `mcp_impact_analysis`, and `mcp_build_graph` so AI coding agents can verify blast radius before opening a PR.

## Packaging & License
- **Docker:** Multi-stage zero-custody `Dockerfile` (`ENTRYPOINT ["blast-radius"]`).
- **Action:** `action.yml` with `retry-regressions`, `timeout`, `test-command`, and `policy` inputs.
- **License:** [MIT](LICENSE)

---

## Supported Languages

| Tier | Language | AST & Call-Graph | Differential Test Runner | Runtime Trace / Coverage |
| :--- | :--- | :--- | :--- | :--- |
| **Tier 1 (Production)** | **Python** (`.py`) | Full (functions, classes, module constants) | `pytest` + node retry | `trace_pytest` + `.coverage` SQLite |
| **Tier 1 (Production)** | **JavaScript** (`.js`, `.jsx`, `.mjs`, `.cjs`) | Full (functions, methods, arrows) | `node --test`, `jest`, `vitest`, `mocha` | — |
| **Tier 1 (Production)** | **TypeScript** (`.ts`, `.tsx`, `.mts`, `.cts`) | Full (functions, methods, arrows) | `node --test` (Node 22.18+), `jest`, `vitest`, `mocha` | — |
| **Tier 1 (Production)** | **Java** (`.java`) | Full (methods, constructors) | Maven (`mvn`/`mvnw`) & Gradle (`gradle`/`gradlew`) | — |
| **Beta** | **Go** (`.go`) | Tree-sitter AST + graph | `go test` command & output parser | — |
| **Beta** | **Rust** (`.rs`) | Tree-sitter AST + graph | `cargo test` command & output parser | — |
| **Experimental (AST-only)** | **C / C++** (`.c`, `.h`, `.cpp`, `.hpp`, `.cc`) | Tree-sitter AST + graph | — | — |
