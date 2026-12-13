# AGENTS.md — CI PR Blast-Radius Gatekeeper Governance

## 1. Architecture Invariants
- **Reuse Core Engines:** All blast-radius analysis must build directly on top of the existing Tree-sitter AST parser (`src/language_config.py`, `src/semantic_core/`), `check_change` (`src/api/context_pack.py`), `src/impact_engine/` (`graph_traversal.py`, `taint_traversal_engine.py`), `src/incremental_runtime/` (`.semantic_cache`, `IncrementalGraphManager`, `SnapshotManager`), and `src/dynamic_trace/` (`trace_pytest.py`, `merge.py`).
- **Deterministic Core:** Never introduce LLM API calls, non-deterministic network requests, or stochastic heuristics into the core CI blast-radius gate path.
- **No Duplication:** Extend `check_change` and `GraphTraversal` rather than reimplementing diff parsing, call-graph BFS, or clone detection.

## 2. Zero-Regression & Zero-Custody Mandate
- **Backward Compatibility:** Existing MCP tools (`mcp_build_graph`, `mcp_query_context`, `mcp_impact_analysis`, `mcp_context_pack`, `mcp_check_change`, etc.) and `check_change` signatures/return schemas must remain 100% backward-compatible.
- **Zero-Custody CI Execution:** The gatekeeper must run completely inside the customer's CI runner (via `actions/cache` and local `.semantic_cache`) with zero mandatory external code or telemetry uploads.

## 3. Determinism, Code Quality & Performance
- **Deterministic Outputs:** Sort all collections (files, symbols, callers, clones, tests, findings) and compute stable SHA-256 fingerprints (`report_fingerprint`, `finding_id`).
- **Strict Type Hints:** All new modules under `src/blast_radius/` must use Python type annotations and dataclasses/Pydantic models.
- **Performance Target:** Incremental PR updates and blast-radius analysis must target `< 5 seconds` on typical PR diffs without full-repo memory spikes.

## 4. Phase Completion Standard (Definition of Done)
- Zero stubbed functions, zero `TODO` placeholders, and zero fake/mock production code paths.
- Every phase must include runnable unit/integration tests passing via `pytest`, pass all existing regression tests, and keep documentation up to date before advancing to the next phase.
