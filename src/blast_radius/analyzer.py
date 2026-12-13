"""Blast-radius diff-to-impact analyzer built on context_pack, GraphTraversal, TaintTraversalEngine, and dynamic_trace."""

from __future__ import annotations

import ast
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from api import context_pack
from api import mcp_server as default_srv
from blast_radius.models import (
    BlastRadiusPolicy,
    BlastRadiusReport,
    CallerImpact,
    ChangedSymbol,
    CloneAlert,
    CoChangeAlert,
    RouteImpact,
    SignatureBreakAlert,
    TaintImpactFlow,
    TestTarget,
    Verdict,
    load_policy,
)
from dynamic_trace.merge import load_trace, merge_trace
from impact_engine.graph_traversal import GraphTraversal, edge_confidence
from impact_engine.taint_traversal_engine import TaintTraversalEngine


def _norm(p: str) -> str:
    return os.path.normpath(str(p)).replace("\\", "/") if p else ""


def _git_diff_refs(repo: str, base_ref: str, head_ref: str) -> Optional[str]:
    try:
        args = ["git", "-C", repo, "diff", "-U3"]
        if base_ref and head_ref and head_ref != "WORKING":
            args.append(f"{base_ref}...{head_ref}")
        elif base_ref:
            args.append(base_ref)
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        if proc.returncode != 0:
            # Fallback to two-dot diff if merge-base fails (e.g. shallow clone)
            if base_ref and head_ref and head_ref != "WORKING":
                proc2 = subprocess.run(
                    ["git", "-C", repo, "diff", "-U3", f"{base_ref}..{head_ref}"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    stdin=subprocess.DEVNULL,
                    timeout=60,
                )
                if proc2.returncode == 0:
                    return proc2.stdout
            return None
        return proc.stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _extract_module_level_symbols(repo: str, rel_file: str, changed_line_nums: List[int]) -> List[ChangedSymbol]:
    """Extract AST symbol names (module constants, class attributes, decorators) for non-function edits."""
    path = Path(repo) / rel_file
    if not path.is_file() or not changed_line_nums:
        return []
    fn_norm = _norm(rel_file)
    if path.suffix.lower() != ".py":
        return [
            ChangedSymbol(
                file=fn_norm,
                name=Path(rel_file).stem,
                kind="module_constant",
                start_line=min(changed_line_nums),
                end_line=max(changed_line_nums),
                hunks=sorted(changed_line_nums),
            )
        ]

    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=rel_file)
    except SyntaxError:
        return [
            ChangedSymbol(
                file=fn_norm,
                name=Path(rel_file).stem,
                kind="module_constant",
                start_line=min(changed_line_nums),
                end_line=max(changed_line_nums),
                hunks=sorted(changed_line_nums),
            )
        ]

    line_set = set(changed_line_nums)
    found: List[ChangedSymbol] = []
    seen: set[tuple[str, int]] = set()

    def _overlaps(node: ast.AST) -> List[int]:
        s = getattr(node, "lineno", 0)
        e = getattr(node, "end_lineno", s) or s
        return sorted(ln for ln in line_set if s <= ln <= e)

    for node in tree.body:
        hits = _overlaps(node)
        if not hits:
            continue
        if isinstance(node, ast.ClassDef):
            attr_matched = False
            for item in node.body:
                item_hits = _overlaps(item)
                if not item_hits:
                    continue
                if isinstance(item, ast.Assign):
                    for t in item.targets:
                        if isinstance(t, ast.Name):
                            sym_name = f"{node.name}.{t.id}"
                            if (sym_name, item.lineno) not in seen:
                                seen.add((sym_name, item.lineno))
                                found.append(
                                    ChangedSymbol(
                                        file=fn_norm,
                                        name=sym_name,
                                        kind="class",
                                        start_line=item.lineno,
                                        end_line=getattr(item, "end_lineno", item.lineno) or item.lineno,
                                        hunks=item_hits,
                                    )
                                )
                                attr_matched = True
                elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    sym_name = f"{node.name}.{item.target.id}"
                    if (sym_name, item.lineno) not in seen:
                        seen.add((sym_name, item.lineno))
                        found.append(
                            ChangedSymbol(
                                file=fn_norm,
                                name=sym_name,
                                kind="class",
                                start_line=item.lineno,
                                end_line=getattr(item, "end_lineno", item.lineno) or item.lineno,
                                hunks=item_hits,
                            )
                        )
                        attr_matched = True
            if not attr_matched and (node.name, node.lineno) not in seen:
                seen.add((node.name, node.lineno))
                found.append(
                    ChangedSymbol(
                        file=fn_norm,
                        name=node.name,
                        kind="class",
                        start_line=node.lineno,
                        end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                        hunks=hits,
                    )
                )
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and (t.id, node.lineno) not in seen:
                    seen.add((t.id, node.lineno))
                    found.append(
                        ChangedSymbol(
                            file=fn_norm,
                            name=t.id,
                            kind="module_constant",
                            start_line=node.lineno,
                            end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                            hunks=hits,
                        )
                    )
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if (node.target.id, node.lineno) not in seen:
                seen.add((node.target.id, node.lineno))
                found.append(
                    ChangedSymbol(
                        file=fn_norm,
                        name=node.target.id,
                        kind="module_constant",
                        start_line=node.lineno,
                        end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                        hunks=hits,
                    )
                )

    if not found:
        found.append(
            ChangedSymbol(
                file=fn_norm,
                name=Path(rel_file).stem,
                kind="module_constant",
                start_line=min(changed_line_nums),
                end_line=max(changed_line_nums),
                hunks=sorted(changed_line_nums),
            )
        )
    return found


def _clone_confidence(shared_pairs: int, unchanged_copies: List[str]) -> float:
    score = 0.25 + min(0.45, shared_pairs * 0.1) + min(0.30, len(unchanged_copies) * 0.15)
    return round(min(1.0, score), 2)


class BlastRadiusAnalyzer:
    """Computes deterministic blast-radius reports from git diffs and the semantic graph."""

    def __init__(
        self,
        policy: Optional[BlastRadiusPolicy] = None,
        srv: Any = None,
    ) -> None:
        self.policy = policy or BlastRadiusPolicy()
        self.srv = srv or default_srv

    def _merge_traces(self, graph: Dict[str, Any], repo: str, trace_path: Optional[str] = None) -> None:
        candidates: List[Path] = []
        if trace_path:
            p = Path(trace_path)
            if p.is_file():
                candidates.append(p)
        else:
            cache_dir = Path(repo) / ".semantic_cache"
            if cache_dir.is_dir():
                candidates.extend(sorted(cache_dir.glob("**/trace.json")))
        for tp in candidates:
            try:
                trace = load_trace(str(tp))
                merge_trace(graph, trace, repo_root=repo)
            except (OSError, ValueError, KeyError):
                continue

    def _collect_upstream_callers(
        self,
        graph: Dict[str, Any],
        target_node: Dict[str, Any],
        target_label: str,
    ) -> List[CallerImpact]:
        gt = GraphTraversal(graph)
        gt.include_tests = False
        rows = gt.find_upstream_nodes(
            target_node,
            max_depth=self.policy.max_caller_depth,
            include_types=["FUNCTION_CALL", "ROUTE_TO_HANDLER"],
        )
        callers: List[CallerImpact] = []
        seen = set()
        for edge in rows or []:
            if not isinstance(edge, dict):
                continue
            node = edge.get("from") or {}
            if not isinstance(node, dict) or node.get("type") not in ("FUNCTION", "MIDDLEWARE", "ROUTE"):
                continue
            f = _norm(node.get("file", ""))
            sym = str(node.get("function") or node.get("route") or "")
            if not sym:
                continue
            hop = int(edge.get("depth") or 1)
            key = (f, sym, hop, target_label)
            if key in seen:
                continue
            seen.add(key)
            conf = edge_confidence(edge)
            obs = bool(edge.get("observed") or edge.get("source") == "trace")
            line = int(node.get("line") or node.get("start_line") or 0)
            callers.append(
                CallerImpact(
                    file=f,
                    symbol=sym,
                    line=line,
                    hop_depth=hop,
                    confidence=conf,
                    observed=obs,
                    target_symbol=target_label,
                )
            )
        return callers

    def _collect_taint_flows(
        self,
        graph: Dict[str, Any],
        changed_files_set: set[str],
        changed_sym_names: set[str],
    ) -> List[TaintImpactFlow]:
        if not graph.get("taint_sources") or not graph.get("security_sinks"):
            return []
        try:
            engine = TaintTraversalEngine(graph)
            raw_findings = engine.analyze()
        except Exception:  # noqa: BLE001
            return []
        flows: List[TaintImpactFlow] = []
        seen = set()
        for item in raw_findings or []:
            src = item.get("source") or {}
            sink = item.get("sink") or {}
            reach = item.get("reachable_function") or {}
            src_file = _norm(src.get("file", ""))
            sink_file = _norm(sink.get("file", ""))
            reach_fn = str(reach.get("function", ""))
            src_fn = str(src.get("target_function", ""))
            if not (
                src_file in changed_files_set
                or sink_file in changed_files_set
                or src_fn in changed_sym_names
                or reach_fn in changed_sym_names
            ):
                continue
            src_label = f"{src_file}::{src_fn or src.get('source', 'source')}"
            sink_label = f"{sink_file}::{sink.get('target_function', sink.get('type', 'sink'))}"
            key = (src_label, sink_label)
            if key in seen:
                continue
            seen.add(key)
            flows.append(
                TaintImpactFlow(
                    source=src_label,
                    sink=sink_label,
                    severity=str(item.get("severity", "HIGH")).upper(),
                    path=[src_label, f"{_norm(reach.get('file', ''))}::{reach_fn}", sink_label],
                )
            )
        return flows

    def _collect_routes(
        self,
        graph: Dict[str, Any],
        changed_files_set: set[str],
        impacted_syms: set[str],
    ) -> List[RouteImpact]:
        routes: List[RouteImpact] = []
        seen = set()
        for r in graph.get("routes", []) or []:
            if not isinstance(r, dict):
                continue
            rf = _norm(r.get("file", ""))
            handler = str(r.get("handler") or r.get("function") or "")
            if rf in changed_files_set or handler in impacted_syms:
                route_path = str(r.get("route") or r.get("path") or "")
                method = str(r.get("method") or "ANY").upper()
                key = (route_path, method, handler)
                if key not in seen:
                    seen.add(key)
                    routes.append(RouteImpact(route=route_path, method=method, file=rf, handler=handler))
        return routes

    def score_and_verdict(self, report: BlastRadiusReport) -> Tuple[float, Verdict, List[str]]:
        w = self.policy.weights
        t = self.policy.thresholds
        reasons: List[str] = []
        score = 0.0

        hop1 = sum(1 for c in report.upstream_callers if c.hop_depth == 1)
        hop2p = sum(1 for c in report.upstream_callers if c.hop_depth >= 2)
        if hop1:
            score += hop1 * w.get("caller_per_hop_1", 6.0)
        if hop2p:
            score += hop2p * w.get("caller_per_hop_2_plus", 3.0)

        crit_hits = [
            f
            for f in report.changed_files
            if any(f.startswith(prefix.lstrip("./")) for prefix in self.policy.critical_paths)
        ]
        if crit_hits:
            score += len(crit_hits) * w.get("critical_path_hit", 20.0)
            reasons.append(f"Modified {len(crit_hits)} critical path(s): {', '.join(sorted(crit_hits)[:3])}")

        if report.taint_flows:
            score += len(report.taint_flows) * w.get("taint_flow_hit", 25.0)
            reasons.append(f"Detected {len(report.taint_flows)} taint/impact flow(s) into sinks")

        if report.untouched_clones:
            score += len(report.untouched_clones) * w.get("untouched_clone_hit", 10.0)
            reasons.append(f"Found {len(report.untouched_clones)} untouched duplicate clone(s)")

        new_regs = [r for r in report.diff_test_results if r.outcome == "NEW_REGRESSION"]
        if new_regs:
            score += len(new_regs) * w.get("new_regression", 50.0)
            reasons.append(f"Detected {len(new_regs)} NEW_REGRESSION test failure(s)")

        flaky_warns = [r for r in report.diff_test_results if r.outcome == "FLAKY_WARN"]
        if flaky_warns:
            score += len(flaky_warns) * w.get("flaky_warn", 15.0)
            reasons.append(f"Detected {len(flaky_warns)} FLAKY_WARN test(s) (passed on retry)")

        if report.signature_breaks:
            score += len(report.signature_breaks) * w.get("signature_break_hit", 25.0)
            reasons.append(f"Detected {len(report.signature_breaks)} un-updated signature break(s)")

        if report.untested_symbols:
            score += len(report.untested_symbols) * w.get("untested_diff_hit", 15.0)
            reasons.append(f"Modified {len(report.untested_symbols)} symbol(s) with 0 mapped tests")
            if self.policy.unmapped_change_mode == "block":
                reasons.append(
                    "Blocked by unmapped_change_mode=block: modified production symbol(s) have 0 mapped tests"
                )

        if report.metrics.get("unmapped_fallback_triggered"):
            reasons.append(
                f"0 mapped tests for modified symbol(s); executed {report.metrics.get('unmapped_change_mode', 'smoke')} fallback"
            )
        elif report.metrics.get("unmapped_test_skip_reason"):
            reasons.append(str(report.metrics["unmapped_test_skip_reason"]))

        if report.cochange_alerts:
            score += len(report.cochange_alerts) * w.get("cochange_miss_hit", 10.0)
            reasons.append(f"Missing {len(report.cochange_alerts)} frequent git co-change partner(s)")

        if report.metrics.get("invalidation_triggered"):
            inv_files = ", ".join(report.metrics.get("invalidation_files") or [])
            reasons.append(
                f"Dependency/env invalidation ({report.metrics.get('invalidation_mode', 'smoke')}) triggered by: {inv_files}"
            )

        score = round(min(100.0, score), 2)
        verdict: Verdict = "PASS"
        if (
            (t.get("block_on_new_regression", True) and new_regs)
            or (report.untested_symbols and self.policy.unmapped_change_mode == "block")
            or score >= float(t.get("block_score", 70.0))
        ):
            verdict = "BLOCK"
        elif (
            score >= float(t.get("warn_score", 30.0))
            or report.untouched_clones
            or flaky_warns
            or report.signature_breaks
            or report.untested_symbols
            or report.cochange_alerts
        ):
            verdict = "WARN"

        if not reasons:
            reasons.append("No regressions, taint leaks, or high-risk blast-radius thresholds triggered")
        return score, verdict, reasons

    def analyze(
        self,
        repo: str,
        base_ref: str = "HEAD",
        head_ref: str = "WORKING",
        diff_text: Optional[str] = None,
        trace_path: Optional[str] = None,
    ) -> BlastRadiusReport:
        t0 = time.perf_counter()
        repo_abs = str(Path(repo).resolve())

        if diff_text is None:
            if head_ref == "WORKING" and base_ref == "HEAD":
                diff_text = context_pack.git_diff(repo_abs)
            else:
                from blast_radius.diff_runner import ensure_base_ref_available

                ok_ref, ref_err = ensure_base_ref_available(repo_abs, base_ref, head_ref=head_ref)
                if not ok_ref:
                    return BlastRadiusReport(
                        repo=repo_abs,
                        base_ref=base_ref,
                        head_ref=head_ref,
                        verdict="BLOCK",
                        verdict_reasons=[ref_err],
                        metrics={"analysis_seconds": round(time.perf_counter() - t0, 3)},
                    ).finalize()
                diff_text = _git_diff_refs(repo_abs, base_ref, head_ref)

        if not diff_text or not diff_text.strip():
            return BlastRadiusReport(
                repo=repo_abs,
                base_ref=base_ref,
                head_ref=head_ref,
                verdict="PASS",
                verdict_reasons=["No diff detected between base and head"],
                metrics={"analysis_seconds": round(time.perf_counter() - t0, 3)},
            ).finalize()

        base_res = context_pack.check_change(
            self.srv,
            repo_abs,
            diff_text=diff_text,
            run=False,
            max_fns=20,
            max_files=25,
        )
        if base_res.get("error"):
            return BlastRadiusReport(
                repo=repo_abs,
                base_ref=base_ref,
                head_ref=head_ref,
                verdict="WARN",
                verdict_reasons=[str(base_res["error"])],
                metrics={"analysis_seconds": round(time.perf_counter() - t0, 3)},
            ).finalize()

        graph, _ = context_pack._state(self.srv)
        if graph:
            self._merge_traces(graph, repo_abs, trace_path=trace_path)

        line_map = context_pack.changed_lines(diff_text)
        changed_files = sorted(_norm(f) for f in line_map.keys())
        changed_files_set = set(changed_files)

        fns = context_pack.changed_functions(self.srv, repo_abs, diff_text)
        changed_symbols: List[ChangedSymbol] = []
        upstream_callers: List[CallerImpact] = []
        impacted_tests_map: Dict[tuple[str, str], TestTarget] = {}
        changed_sym_names: set[str] = set()

        for f, name in fns:
            fn_norm = _norm(f)
            changed_sym_names.add(name)
            hunks = sorted(line_map.get(f, line_map.get(fn_norm, [])))
            start_line, end_line, _code = context_pack.source_of(self.srv, repo_abs, f, name)
            changed_symbols.append(
                ChangedSymbol(
                    file=fn_norm,
                    name=name,
                    kind="method" if "." in name else "function",
                    start_line=int(start_line or 0),
                    end_line=int(end_line or 0),
                    hunks=hunks,
                )
            )
            if graph:
                if "." in name:
                    cls_part, fn_part = name.rsplit(".", 1)
                    target_node = {"type": "FUNCTION", "file": fn_norm, "function": fn_part, "class": cls_part}
                    found_callers = self._collect_upstream_callers(graph, target_node, f"{fn_norm}::{name}")
                    if not found_callers:
                        found_callers = self._collect_upstream_callers(
                            graph,
                            {"type": "FUNCTION", "file": fn_norm, "function": name},
                            f"{fn_norm}::{name}",
                        )
                    upstream_callers.extend(found_callers)
                else:
                    target_node = {"type": "FUNCTION", "file": fn_norm, "function": name}
                    upstream_callers.extend(self._collect_upstream_callers(graph, target_node, f"{fn_norm}::{name}"))
            tests, tfiles = context_pack.covering_tests(self.srv, f"FUNCTION:{f}:{name}")
            for t in tests:
                t_str = str(t)
                t_file = t_str.split("::", 1)[0] if "::" in t_str else t_str
                impacted_tests_map[(t_file, t_str)] = TestTarget(nodeid=t_str, file=_norm(t_file), reason="graph")
            for tf in tfiles:
                tf_norm = _norm(tf)
                if not any(k[0] == tf_norm for k in impacted_tests_map):
                    impacted_tests_map[(tf_norm, tf_norm)] = TestTarget(nodeid=tf_norm, file=tf_norm, reason="graph")

        # Extract AST symbols for files edited outside functions (module constants, class attributes)
        files_with_fns = {_norm(f) for f, _ in fns}
        for raw_file, raw_lines in line_map.items():
            fn_norm = _norm(raw_file)
            if fn_norm in files_with_fns or context_pack._is_test(fn_norm):
                continue
            mod_syms = _extract_module_level_symbols(repo_abs, raw_file, list(raw_lines))
            changed_symbols.extend(mod_syms)
            for ms in mod_syms:
                changed_sym_names.add(ms.name)
                if graph:
                    upstream_callers.extend(
                        self._collect_upstream_callers(
                            graph,
                            {"type": "FILE", "file": fn_norm},
                            f"{fn_norm}::{ms.name}",
                        )
                    )

        # Include test_files fallback from check_change (e.g. module-level changes / area tests)
        for tf in base_res.get("test_files") or []:
            tf_norm = _norm(tf)
            if not any(k[0] == tf_norm for k in impacted_tests_map):
                reason = "area_fallback" if base_res.get("tests_by_area") else "import_or_graph"
                impacted_tests_map[(tf_norm, tf_norm)] = TestTarget(nodeid=tf_norm, file=tf_norm, reason=reason)

        # Deduplicate upstream callers keeping minimum hop depth
        dedup_callers: Dict[tuple[str, str], CallerImpact] = {}
        for c in upstream_callers:
            ck = (c.file, c.symbol)
            if ck not in dedup_callers or c.hop_depth < dedup_callers[ck].hop_depth:
                dedup_callers[ck] = c
        final_callers = list(dedup_callers.values())

        # Untouched duplicate clones with confidence filtering
        min_conf = float(self.policy.thresholds.get("min_clone_confidence", 0.45))
        clones: List[CloneAlert] = []
        seen_clones = set()
        for p in base_res.get("same_pattern") or []:
            cf = _norm(p.get("file", ""))
            csym = str(p.get("function", ""))
            cline = int(p.get("line") or 0)
            shared = int(p.get("shared_pairs") or 0)
            unchanged = list(p.get("unchanged_copies") or [])
            conf = _clone_confidence(shared, unchanged)
            if conf < min_conf:
                continue
            ckey = (cf, csym, cline)
            if ckey in seen_clones:
                continue
            seen_clones.add(ckey)
            clones.append(
                CloneAlert(
                    file=cf,
                    symbol=csym,
                    line=cline,
                    of_symbol=str(p.get("of", "")),
                    shared_pairs=shared,
                    unchanged_copies=unchanged,
                    confidence_score=conf,
                )
            )

        # Merge optional per-test coverage & unified dynamic_edges.json (O(1) no-op if absent)
        from blast_radius.coverage_fusion import map_all_coverage_to_tests

        for ct in map_all_coverage_to_tests(repo_abs, line_map):
            impacted_tests_map[(ct.file, ct.nodeid)] = ct

        # Surface signature-break alerts already computed by context_pack.propagation()
        signature_breaks: List[SignatureBreakAlert] = []
        for prop in base_res.get("propagate") or []:
            if not isinstance(prop, dict):
                continue
            signature_breaks.append(
                SignatureBreakAlert(
                    function=str(prop.get("function", "")),
                    before=[str(x) for x in (prop.get("before") or [])],
                    after=[str(x) for x in (prop.get("after") or [])],
                    removed=bool(prop.get("removed", False)),
                    callers_count=int(prop.get("callers") or len(prop.get("call_sites") or [])),
                    call_sites=[str(x) for x in (prop.get("call_sites") or [])],
                )
            )

        # Git co-change partner detection (cached per HEAD SHA)
        from blast_radius.cochange import find_missing_cochange_partners

        cochange_alerts: List[CoChangeAlert] = find_missing_cochange_partners(repo_abs, changed_files)

        # Untested high-risk diff warning: non-test symbols modified with 0 mapped tests
        non_test_syms = [
            f"{s.file}::{s.name}" for s in changed_symbols if not context_pack._is_test(s.file)
        ]
        untested_symbols = non_test_syms if (non_test_syms and len(impacted_tests_map) == 0) else []

        taint_flows = self._collect_taint_flows(graph, changed_files_set, changed_sym_names) if graph else []
        all_impacted_syms = changed_sym_names | {c.symbol for c in final_callers}
        routes = self._collect_routes(graph, changed_files_set, all_impacted_syms) if graph else []

        report = BlastRadiusReport(
            repo=repo_abs,
            base_ref=base_ref,
            head_ref=head_ref,
            changed_files=changed_files,
            changed_symbols=changed_symbols,
            upstream_callers=final_callers,
            taint_flows=taint_flows,
            untouched_clones=clones,
            impacted_tests=list(impacted_tests_map.values()),
            impacted_routes=routes,
            signature_breaks=signature_breaks,
            cochange_alerts=cochange_alerts,
            untested_symbols=untested_symbols,
            metrics={
                "analysis_seconds": round(time.perf_counter() - t0, 3),
                "changed_symbol_count": len(changed_symbols),
                "upstream_caller_count": len(final_callers),
                "untouched_clone_count": len(clones),
                "impacted_test_count": len(impacted_tests_map),
                "signature_break_count": len(signature_breaks),
                "cochange_alert_count": len(cochange_alerts),
                "untested_symbol_count": len(untested_symbols),
            },
        )
        score, verdict, reasons = self.score_and_verdict(report)
        report.risk_score = score
        report.verdict = verdict
        report.verdict_reasons = reasons
        return report.finalize()

    def explain_symbol(self, repo: str, symbol_spec: str) -> Dict[str, Any]:
        """Explain blast radius (callers, clones, taint/impact, tests) for a single symbol."""
        repo_abs = str(Path(repo).resolve())
        context_pack.ensure_graph(self.srv, repo_abs)
        graph, _ = context_pack._state(self.srv)
        if "::" in symbol_spec:
            file_part, fn_part = symbol_spec.split("::", 1)
        else:
            file_part, fn_part = "", symbol_spec

        file_norm = _norm(file_part)
        if not file_norm and graph:
            for f, fns in (graph.get("functions") or {}).items():
                if any(isinstance(fn, dict) and fn.get("name") == fn_part for fn in fns):
                    file_norm = _norm(f)
                    break

        target_node = {"type": "FUNCTION", "file": file_norm, "function": fn_part}
        callers = self._collect_upstream_callers(graph, target_node, f"{file_norm}::{fn_part}") if graph else []
        tests, tfiles = context_pack.covering_tests(self.srv, f"FUNCTION:{file_norm}:{fn_part}")
        taint_flows = self._collect_taint_flows(graph, {file_norm} if file_norm else set(), {fn_part}) if graph else []
        return {
            "symbol": f"{file_norm}::{fn_part}",
            "upstream_callers": [
                {"file": c.file, "symbol": c.symbol, "hop_depth": c.hop_depth, "confidence": c.confidence}
                for c in sorted(callers, key=lambda x: x.sort_key())
            ],
            "impacted_tests": sorted(set(tests or tfiles)),
            "taint_flows": [{"source": t.source, "sink": t.sink, "severity": t.severity} for t in taint_flows],
        }


def analyze_blast_radius(
    repo: str,
    base_ref: str = "HEAD",
    head_ref: str = "WORKING",
    policy_path: Optional[str | Path] = None,
    diff_text: Optional[str] = None,
) -> BlastRadiusReport:
    policy = load_policy(policy_path) if policy_path else load_policy(Path(repo) / "blast_radius_policy.yaml")
    return BlastRadiusAnalyzer(policy=policy).analyze(
        repo=repo,
        base_ref=base_ref,
        head_ref=head_ref,
        diff_text=diff_text,
    )
