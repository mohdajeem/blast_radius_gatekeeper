---
trigger: always_on
---

# CI PR Blast-Radius Gatekeeper Rules

1. **Architecture Invariants:** Reuse Tree-sitter AST parsing (`src/language_config.py`, `src/semantic_core/`), `check_change` (`src/api/context_pack.py`), `src/impact_engine/` (`graph_traversal.py`, `taint_traversal_engine.py`), `src/incremental_runtime/` (`.semantic_cache`), and `src/dynamic_trace/` (`trace_pytest.py`, `merge.py`). Keep core blast-radius analysis 100% deterministic with zero LLM API calls.
2. **Zero-Regression & Zero-Custody:** Preserve all existing MCP tool signatures and `check_change` return schemas. Design all CI steps to run inside the customer's runner (`actions/cache` + `.semantic_cache`) with zero external code upload.
3. **Determinism & Performance:** Sort all outputs deterministically, generate stable SHA-256 fingerprints, use strict type hints, and keep incremental PR updates under 5 seconds on typical PR diffs.
4. **Definition of Done:** No stubs, no `TODO`s, no fake/mock production code. Run `pytest` after every phase and verify zero regressions before advancing.
