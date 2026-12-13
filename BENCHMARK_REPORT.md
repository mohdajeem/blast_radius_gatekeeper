# CI PR Blast-Radius Gatekeeper — Real-Repo Benchmarks

All benchmarks were executed locally with zero LLM / AI API calls.

## Real-World GitHub Repositories

| Repository | Language | Indexed Functions | Targeted Test Slice | Suite Reduction | Differential Outcome | Total Wall Time |
| :--- | :--- | :---: | :---: | :---: | :--- | :---: |
| **`pallets/flask`** (`flash()` regression) | Python | `1,779` | `2 / 27` files | **`92.6%`** | Caught `3 / 3` `NEW_REGRESSION` (`BLOCK`, `100/100`) | **`6.44s`**–**`7.47s`** |
| **`markedjs/marked`** (`createLheading` PR) | TypeScript / JS | `1,422` | `1 / 10` files | **`90.0%`** | `test/recheck.ts` classified `PRE_EXISTING_FAILURE` (`PASS`, `6/100`) | **`8.11s`** |

## What This Proves
1. **Sub-10s End-to-End CI Gate:** Indexing + incremental graph sync + diff-to-impact traversal + isolated `base` vs `head` `git worktree` test execution finishes in **6.4s–8.1s** on real 1,400–1,800-function repositories.
2. **90%+ Test Suite Reduction:** Only tests reachable from modified symbols (via call-graph, runtime trace, or coverage fusion) are executed.
3. **Zero False Blocks on Broken `main`:** `markedjs/marked` had a pre-existing failure (`test/recheck.ts`) on both `HEAD~1` and `HEAD`, which was separated as `PRE_EXISTING_FAILURE` so clean PRs still `PASS`.
