"""Declarative dependency-graph hygiene enforcement and reverse-reachability diagnostics.

Evaluates ``[tool.pytest_telescope.hygiene]`` rules and ``deps --blast-radius`` directly on
top of :class:`pytest_telescope.dep_graph.DependencyGraph`, guaranteeing zero drift between
architectural hygiene checks and test cache-invalidation closures.
"""

import glob
import math
import os
import posixpath
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .dep_graph import MAX_CLOSURE_NODES, MODULE_NODE, DependencyGraph, parse_node_ref
from .model import (
    MAX_INPUT_PATHS,
    DeclarationError,
    Manifest,
    canonical_path,
    excluded_namespace,
    excluded_path,
    expand,
    glob_match,
    load,
    mapping,
    relative,
    render_json,
    scoping,
    sequence,
    walk_bounded,
)

MAX_HYGIENE_LAYERS = 1024
MAX_BLAST_RADIUS_OVERRIDES = 4096
TOP_FAN_OUT_LIMIT = 10
TOP_INCOMING_EDGES_LIMIT = 10
FRACTION_PRECISION = 1_000_000
DEDICATED_TEST_DIR_NAMES = frozenset({"tests", "test", "testing"})


@dataclass(frozen=True)
class LayerRule:
    name: str
    sources: tuple[str, ...]
    max_files: int | None = None
    forbid: tuple[str, ...] = ()


@dataclass(frozen=True)
class BlastRadiusOverride:
    pattern: str
    max_files: int | None = None
    max_fraction: float | None = None


@dataclass(frozen=True)
class HygieneConfig:
    max_scc_files: int | None = None
    max_scc_defs: int | None = None
    allow_cross_package_scc: bool = True
    forbid_scc_files: tuple[str, ...] = ()
    conftest_max_files: dict[str, int] = field(default_factory=dict)
    layers: tuple[LayerRule, ...] = ()
    max_blast_radius_files: int | None = None
    max_blast_radius_fraction: float | None = None
    blast_radius_overrides: dict[str, BlastRadiusOverride] = field(default_factory=dict)

    @property
    def rule_count(self) -> int:
        count = 0
        if self.max_scc_files is not None:
            count += 1
        if self.max_scc_defs is not None:
            count += 1
        if not self.allow_cross_package_scc:
            count += 1
        count += len(self.forbid_scc_files)
        count += len(self.conftest_max_files)
        for layer in self.layers:
            if layer.max_files is not None:
                count += 1
            count += len(layer.forbid)
        if self.max_blast_radius_files is not None:
            count += 1
        if self.max_blast_radius_fraction is not None:
            count += 1
        count += len(self.blast_radius_overrides)
        return count


def _validate_non_negative_int(value, label: str, *, maximum: int = MAX_INPUT_PATHS) -> int:
    if type(value) is not int or not (0 <= value <= maximum):
        raise DeclarationError(f"{label} must be an integer from 0 to {maximum}")
    return value


def _validate_fraction(value, label: str, *, float_only: bool = False) -> float:
    if float_only:
        if type(value) is not float:
            raise DeclarationError(f"{label} must be a float in (0.0, 1.0]")
    elif type(value) not in (int, float):
        raise DeclarationError(f"{label} must be a number in (0.0, 1.0]")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0 or fval > 1.0:
        raise DeclarationError(f"{label} must be in (0.0, 1.0]")
    return fval


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _clean_path_or_glob(
    root: Path,
    raw_pat: str,
    label: str,
    excluded: set[str],
    *,
    allow_trailing_slash: bool = False,
) -> str:
    if type(raw_pat) is not str or not raw_pat or raw_pat.strip() != raw_pat:
        raise DeclarationError(f"{label} requires a nonempty project-relative path or glob")
    if _has_control_chars(raw_pat) or "::" in raw_pat:
        raise DeclarationError(f"{label} contains invalid path syntax: {raw_pat}")
    candidate = raw_pat
    if candidate.endswith("/"):
        if not allow_trailing_slash or candidate == "/":
            raise DeclarationError(f"{label} cannot end with a trailing slash: {raw_pat}")
        candidate = candidate.rstrip("/")
        if not candidate or glob.has_magic(candidate):
            raise DeclarationError(f"{label} has an invalid trailing slash: {raw_pat}")
    norm = relative(candidate)
    if not norm or norm == "." or "//" in candidate:
        raise DeclarationError(f"{label} must name a project-relative path or glob, not '.'")
    parts = norm.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise DeclarationError(f"{label} must use canonical project-relative segments: {raw_pat}")
    if excluded_path(norm, excluded):
        raise DeclarationError(f"{label} cannot reference excluded namespaces: {raw_pat}")
    prefix_parts: list[str] = []
    for part in parts:
        if glob.has_magic(part):
            break
        prefix_parts.append(part)
    if prefix_parts:
        prefix = "/".join(prefix_parts)
        if excluded_namespace(root, prefix, excluded):
            raise DeclarationError(f"{label} cannot reference excluded namespaces: {raw_pat}")
    return norm


def _validate_source_entry(root: Path, raw_src: str, label: str, excluded: set[str]) -> str:
    if type(raw_src) is not str or not raw_src or raw_src.strip() != raw_src:
        raise DeclarationError(f"{label} requires nonempty source strings")
    if _has_control_chars(raw_src):
        raise DeclarationError(f"{label} contains control characters")
    if "::" in raw_src:
        if glob.has_magic(raw_src):
            raise DeclarationError(f"{label} symbol reference cannot contain globs: {raw_src}")
        file_part, def_part = parse_node_ref(raw_src, label)
        if excluded_namespace(root, file_part, excluded):
            raise DeclarationError(f"{label} cannot reference excluded namespaces: {raw_src}")
        return f"{file_part}::{def_part}"
    return _clean_path_or_glob(root, raw_src, label, excluded, allow_trailing_slash=True)


def _validate_forbid_entry(root: Path, raw_forbid: str, label: str, excluded: set[str]) -> str:
    if type(raw_forbid) is not str or not raw_forbid or raw_forbid.strip() != raw_forbid:
        raise DeclarationError(f"{label} requires nonempty forbid target strings")
    if _has_control_chars(raw_forbid):
        raise DeclarationError(f"{label} contains control characters")
    if "::" in raw_forbid:
        if glob.has_magic(raw_forbid):
            raise DeclarationError(f"{label} symbol reference cannot contain globs: {raw_forbid}")
        file_part, def_part = parse_node_ref(raw_forbid, label)
        if excluded_namespace(root, file_part, excluded):
            raise DeclarationError(f"{label} cannot reference excluded namespaces: {raw_forbid}")
        return f"{file_part}::{def_part}"
    return _clean_path_or_glob(root, raw_forbid, label, excluded, allow_trailing_slash=True)


def parse_hygiene_config(
    root: Path,
    raw_spec,
    *,
    all_suite_names: frozenset[str],
    excluded: set[str],
) -> HygieneConfig | None:
    """Strictly validate ``[tool.pytest_telescope.hygiene]``."""
    if raw_spec is None:
        return None
    spec = mapping(
        raw_spec,
        "hygiene",
        {
            "max_scc_files",
            "max_scc_defs",
            "allow_cross_package_scc",
            "forbid_scc_files",
            "conftest_max_files",
            "layers",
            "max_blast_radius_files",
            "max_blast_radius_fraction",
            "blast_radius_overrides",
        },
    )

    max_scc_files = (
        _validate_non_negative_int(spec["max_scc_files"], "hygiene.max_scc_files")
        if "max_scc_files" in spec
        else None
    )
    max_scc_defs = (
        _validate_non_negative_int(
            spec["max_scc_defs"], "hygiene.max_scc_defs", maximum=MAX_CLOSURE_NODES
        )
        if "max_scc_defs" in spec
        else None
    )
    allow_cross = spec.get("allow_cross_package_scc", True)
    if type(allow_cross) is not bool:
        raise DeclarationError("hygiene.allow_cross_package_scc must be a boolean")

    raw_forbid_scc = sequence(spec.get("forbid_scc_files", []), "hygiene.forbid_scc_files")
    forbid_scc_files = tuple(
        dict.fromkeys(
            _clean_path_or_glob(root, pat, "hygiene.forbid_scc_files", excluded)
            for pat in raw_forbid_scc
        )
    )

    raw_conftest = mapping(spec.get("conftest_max_files", {}), "hygiene.conftest_max_files")
    conftest_max_files: dict[str, int] = {}
    for suite_key, val in raw_conftest.items():
        if type(suite_key) is not str or (suite_key != "*" and suite_key not in all_suite_names):
            raise DeclarationError(
                f"hygiene.conftest_max_files key must be '*' or a configured suite name: {suite_key!r}"
            )
        conftest_max_files[suite_key] = _validate_non_negative_int(
            val, f"hygiene.conftest_max_files[{suite_key}]"
        )

    raw_layers = spec.get("layers", [])
    if type(raw_layers) is not list or len(raw_layers) > MAX_HYGIENE_LAYERS:
        raise DeclarationError(
            f"hygiene.layers must be a list of at most {MAX_HYGIENE_LAYERS} layer tables"
        )
    seen_layer_names: set[str] = set()
    layers: list[LayerRule] = []
    for idx, raw_layer in enumerate(raw_layers):
        item = mapping(
            raw_layer,
            f"hygiene.layers[{idx}]",
            {"name", "sources", "max_files", "forbid"},
        )
        name = item.get("name")
        if (
            type(name) is not str
            or not name.strip()
            or name != name.strip()
            or len(name) > 256
            or _has_control_chars(name)
        ):
            raise DeclarationError(
                f"hygiene.layers[{idx}].name requires a nonempty trimmed string up to 256 chars"
            )
        if name in seen_layer_names:
            raise DeclarationError(f"duplicate hygiene layer name: {name!r}")
        seen_layer_names.add(name)

        if "sources" not in item:
            raise DeclarationError(f"hygiene.layers[{name}].sources is required")
        raw_sources = sequence(item["sources"], f"hygiene.layers[{name}].sources")
        if not raw_sources:
            raise DeclarationError(f"hygiene.layers[{name}].sources must not be empty")
        norm_sources = tuple(
            dict.fromkeys(
                _validate_source_entry(root, src, f"hygiene.layers[{name}].sources", excluded)
                for src in raw_sources
            )
        )

        layer_max_files = (
            _validate_non_negative_int(item["max_files"], f"hygiene.layers[{name}].max_files")
            if "max_files" in item
            else None
        )
        raw_forbid = sequence(item.get("forbid", []), f"hygiene.layers[{name}].forbid")
        norm_forbid = tuple(
            dict.fromkeys(
                _validate_forbid_entry(root, fb, f"hygiene.layers[{name}].forbid", excluded)
                for fb in raw_forbid
            )
        )
        layers.append(
            LayerRule(
                name=name,
                sources=norm_sources,
                max_files=layer_max_files,
                forbid=norm_forbid,
            )
        )

    max_br_files = (
        _validate_non_negative_int(spec["max_blast_radius_files"], "hygiene.max_blast_radius_files")
        if "max_blast_radius_files" in spec
        else None
    )
    max_br_fraction = (
        _validate_fraction(spec["max_blast_radius_fraction"], "hygiene.max_blast_radius_fraction")
        if "max_blast_radius_fraction" in spec
        else None
    )

    raw_br_overrides = mapping(
        spec.get("blast_radius_overrides", {}), "hygiene.blast_radius_overrides"
    )
    if len(raw_br_overrides) > MAX_BLAST_RADIUS_OVERRIDES:
        raise DeclarationError(
            f"hygiene.blast_radius_overrides allows at most {MAX_BLAST_RADIUS_OVERRIDES} entries"
        )
    br_overrides: dict[str, BlastRadiusOverride] = {}
    for raw_pat, raw_val in raw_br_overrides.items():
        norm_pat = _clean_path_or_glob(
            root, raw_pat, f"hygiene.blast_radius_overrides[{raw_pat}]", excluded
        )
        if norm_pat in br_overrides:
            raise DeclarationError(
                f"duplicate hygiene.blast_radius_overrides pattern: {norm_pat!r}"
            )
        label = f"hygiene.blast_radius_overrides[{raw_pat}]"
        if type(raw_val) is int:
            ov = BlastRadiusOverride(
                pattern=norm_pat,
                max_files=_validate_non_negative_int(raw_val, label),
                max_fraction=None,
            )
        elif type(raw_val) is float:
            ov = BlastRadiusOverride(
                pattern=norm_pat,
                max_files=None,
                max_fraction=_validate_fraction(raw_val, label, float_only=True),
            )
        elif type(raw_val) is dict:
            ov_table = mapping(raw_val, label, {"max_files", "max_fraction"})
            if not ov_table:
                raise DeclarationError(f"{label} table requires max_files and/or max_fraction")
            ov = BlastRadiusOverride(
                pattern=norm_pat,
                max_files=_validate_non_negative_int(ov_table["max_files"], f"{label}.max_files")
                if "max_files" in ov_table
                else None,
                max_fraction=_validate_fraction(ov_table["max_fraction"], f"{label}.max_fraction")
                if "max_fraction" in ov_table
                else None,
            )
        else:
            raise DeclarationError(
                f"{label} must be a non-negative integer file ceiling, a float fraction in (0.0, 1.0], "
                "or a {max_files, max_fraction} table"
            )
        br_overrides[norm_pat] = ov

    return HygieneConfig(
        max_scc_files=max_scc_files,
        max_scc_defs=max_scc_defs,
        allow_cross_package_scc=allow_cross,
        forbid_scc_files=forbid_scc_files,
        conftest_max_files=conftest_max_files,
        layers=tuple(layers),
        max_blast_radius_files=max_br_files,
        max_blast_radius_fraction=max_br_fraction,
        blast_radius_overrides=br_overrides,
    )


def _format_node(node: tuple[str, str]) -> str:
    return f"{node[0]}::{node[1]}"


def _node_order_key(node: tuple[str, str]) -> tuple[int, str, str]:
    """Prefer named definitions over ``<module>`` on equal-distance ties."""
    return (1 if node[1] == MODULE_NODE else 0, node[0], node[1])


def _seed_def_order_key(def_name: str) -> tuple[int, str]:
    """Order ``<module>`` first among seeds of the same source file."""
    return (0 if def_name == MODULE_NODE else 1, def_name)


def _minimal_walk_roots(python_roots: tuple[str, ...]) -> list[str]:
    if "." in python_roots:
        return ["."]
    ordered = sorted(set(python_roots), key=lambda r: (r.count("/"), r))
    minimal: list[str] = []
    for cand in ordered:
        if any(cand == prev or cand.startswith(prev + "/") for prev in minimal):
            continue
        minimal.append(cand)
    return minimal


def _discover_repo_python_files(manifest: Manifest, visit_budget: list[int]) -> list[str]:
    dep_graph: DependencyGraph = manifest.dep_graph
    found: set[str] = set()
    for root_rel in _minimal_walk_roots(dep_graph.config.python_roots):
        start_dir = manifest.root if root_rel == "." else manifest.root / root_rel
        if not start_dir.is_dir():
            continue
        for path in walk_bounded(
            manifest.root,
            start_dir,
            excluded=dep_graph.excluded,
            budget=visit_budget,
            max_visits=manifest.max_visits,
        ):
            if path.is_dir():
                continue
            rel = path.relative_to(manifest.root).as_posix()
            if rel.endswith(".py") and dep_graph.safe_python_file(rel) is not None:
                found.add(rel)

    for (src_file, _), targets in dep_graph.config.edges.items():
        if dep_graph.safe_python_file(src_file) is not None:
            found.add(src_file)
        for tgt in targets:
            if "::" in tgt:
                tf, _ = parse_node_ref(tgt, "dependency_graph.edges")
                if dep_graph.safe_python_file(tf) is not None:
                    found.add(tf)
            elif (
                tgt.endswith(".py")
                and canonical_path(tgt)
                and dep_graph.safe_python_file(tgt) is not None
            ):
                found.add(tgt)
    return sorted(found)


def _build_whole_repo_def_graph(
    dep_graph: DependencyGraph, repo_py_files: list[str]
) -> dict[tuple[str, str], tuple[tuple[str, str], ...]]:
    """Build complete definition-level adjacency across all configured roots and manual edges."""
    adj: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {}
    work: deque[tuple[str, str]] = deque()
    for filename in repo_py_files:
        summ = dep_graph.summary(filename)
        if summ is None:
            continue
        for def_name in sorted(summ.defs, key=_seed_def_order_key):
            work.append((filename, def_name))
    for edge_src in sorted(dep_graph.config.edges):
        work.append(edge_src)

    while work:
        u = work.popleft()
        if u in adj:
            continue
        if len(adj) >= MAX_CLOSURE_NODES:
            raise DeclarationError(f"dependency graph exceeds {MAX_CLOSURE_NODES} definition nodes")
        py_nbrs, _ = dep_graph.static_neighbors(u)
        adj[u] = py_nbrs
        for v in py_nbrs:
            if v not in adj:
                work.append(v)
    return adj


@dataclass(frozen=True)
class MultiFileSCC:
    nodes: tuple[tuple[str, str], ...]
    files: tuple[str, ...]
    packages: tuple[str, ...]


def _package_boundary(filename: str, python_roots: tuple[str, ...]) -> str:
    """Identify the owning root/top-level package boundary for ``filename``."""
    non_dot = sorted(
        (r for r in python_roots if r != "."),
        key=lambda r: (-len(r.split("/")), -len(r), r),
    )
    ordered_roots = [*non_dot, *(["."] if "." in python_roots else [])]
    matched_root: str | None = None
    rel_under_root = filename
    for r in ordered_roots:
        if r == ".":
            matched_root = "."
            rel_under_root = filename
            break
        if filename.startswith(r + "/"):
            matched_root = r
            rel_under_root = filename[len(r) + 1 :]
            break

    if matched_root is None:
        top = filename.split("/", 1)[0] if "/" in filename else "."
        return f"<external>/{top}" if top != "." else "<external>"

    if "/" in rel_under_root:
        top_pkg = rel_under_root.split("/", 1)[0]
        return top_pkg if matched_root == "." else f"{matched_root}/{top_pkg}"
    return "." if matched_root == "." else matched_root


def _tarjan_multi_file_sccs(
    adj: dict[tuple[str, str], tuple[tuple[str, str], ...]],
    python_roots: tuple[str, ...],
) -> tuple[list[MultiFileSCC], dict[str, str]]:
    """Run iterative Tarjan's SCC over ``adj`` and return sorted multi-file SCCs."""
    index_counter = 0
    indices: dict[tuple[str, str], int] = {}
    lowlink: dict[tuple[str, str], int] = {}
    on_stack: set[tuple[str, str]] = set()
    tarjan_stack: list[tuple[str, str]] = []
    call_stack: list[list] = []
    multi_sccs: list[MultiFileSCC] = []
    pkg_map: dict[str, str] = {}

    def pkg_of(fname: str) -> str:
        res = pkg_map.get(fname)
        if res is None:
            res = _package_boundary(fname, python_roots)
            pkg_map[fname] = res
        return res

    def enter(u: tuple[str, str]) -> None:
        nonlocal index_counter
        indices[u] = lowlink[u] = index_counter
        index_counter += 1
        tarjan_stack.append(u)
        on_stack.add(u)
        call_stack.append([u, 0, adj.get(u, ())])

    for start in sorted(adj):
        if start in indices:
            continue
        enter(start)
        while call_stack:
            frame = call_stack[-1]
            u = frame[0]
            idx = frame[1]
            neighbors = frame[2]
            if idx < len(neighbors):
                v = neighbors[idx]
                frame[1] = idx + 1
                if v not in indices:
                    enter(v)
                elif v in on_stack and indices[v] < lowlink[u]:
                    lowlink[u] = indices[v]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[u] < lowlink[parent]:
                        lowlink[parent] = lowlink[u]
                if lowlink[u] == indices[u]:
                    members: list[tuple[str, str]] = []
                    while True:
                        member = tarjan_stack.pop()
                        on_stack.remove(member)
                        members.append(member)
                        if member == u:
                            break
                    distinct_files = tuple(sorted({f for f, _ in members}))
                    if len(distinct_files) >= 2:
                        pkgs = tuple(sorted({pkg_of(f) for f in distinct_files}))
                        multi_sccs.append(
                            MultiFileSCC(
                                nodes=tuple(sorted(members)),
                                files=distinct_files,
                                packages=pkgs,
                            )
                        )

    multi_sccs.sort(key=lambda s: (-len(s.files), -len(s.nodes), s.files, s.nodes))
    return multi_sccs, pkg_map


def _induced_scc_adj(
    scc: MultiFileSCC,
    adj: dict[tuple[str, str], tuple[tuple[str, str], ...]],
) -> dict[tuple[str, str], tuple[tuple[str, str], ...]]:
    member_set = frozenset(scc.nodes)
    return {
        u: tuple(
            sorted(
                (v for v in adj.get(u, ()) if v in member_set and v != u),
                key=_node_order_key,
            )
        )
        for u in scc.nodes
    }


def _shortest_boundary_cycle(
    scc_adj: dict[tuple[str, str], tuple[tuple[str, str], ...]],
    candidates: list[tuple[str, str]],
    boundary_fn,
) -> list[str]:
    """Exact shortest directed cycle from ``candidates`` crossing ``boundary_fn`` via 2-state BFS."""
    best_cycle: list[tuple[str, str]] | None = None
    best_edges: int | None = None

    for start in candidates:
        start_b = boundary_fn(start)
        init_state = (start, False)
        parent: dict[tuple[tuple[str, str], bool], tuple[tuple[str, str], bool] | None] = {
            init_state: None
        }
        depth_map: dict[tuple[tuple[str, str], bool], int] = {init_state: 0}
        queue: deque[tuple[tuple[str, str], bool]] = deque([init_state])
        found_for_start: list[tuple[str, str]] | None = None

        while queue:
            u, crossed = queue.popleft()
            d = depth_map[(u, crossed)]
            if best_edges is not None and d + 1 >= best_edges:
                continue
            for v in scc_adj.get(u, ()):
                next_crossed = crossed or (boundary_fn(v) != start_b)
                if v == start and next_crossed:
                    cur_state: tuple[tuple[str, str], bool] | None = (u, crossed)
                    rev: list[tuple[str, str]] = []
                    while cur_state is not None:
                        rev.append(cur_state[0])
                        cur_state = parent[cur_state]
                    rev.reverse()
                    rev.append(start)
                    found_for_start = rev
                    break
                nxt_state = (v, next_crossed)
                if nxt_state not in depth_map:
                    depth_map[nxt_state] = d + 1
                    parent[nxt_state] = (u, crossed)
                    queue.append(nxt_state)
            if found_for_start is not None:
                break

        if found_for_start is not None:
            edges_len = len(found_for_start) - 1
            if best_edges is None or edges_len < best_edges:
                best_edges = edges_len
                best_cycle = found_for_start
                if best_edges == 2:
                    break

    return [_format_node(n) for n in (best_cycle or [])]


def _shortest_multi_file_cycle(
    scc: MultiFileSCC,
    scc_adj: dict[tuple[str, str], tuple[tuple[str, str], ...]],
) -> list[str]:
    candidates = [
        u for u in sorted(scc.nodes, key=_node_order_key) if any(v[0] != u[0] for v in scc_adj[u])
    ]
    return _shortest_boundary_cycle(scc_adj, candidates, lambda n: n[0])


def _shortest_cross_package_cycle(
    scc: MultiFileSCC,
    scc_adj: dict[tuple[str, str], tuple[tuple[str, str], ...]],
    pkg_map: dict[str, str],
) -> list[str]:
    candidates = [
        u
        for u in sorted(scc.nodes, key=_node_order_key)
        if any(pkg_map[v[0]] != pkg_map[u[0]] for v in scc_adj[u])
    ]
    return _shortest_boundary_cycle(scc_adj, candidates, lambda n: pkg_map[n[0]])


def _shortest_cycle_through_file(
    scc: MultiFileSCC,
    scc_adj: dict[tuple[str, str], tuple[tuple[str, str], ...]],
    target_file: str,
) -> list[str]:
    candidates = [u for u in sorted(scc.nodes, key=_node_order_key) if u[0] == target_file]
    return _shortest_boundary_cycle(scc_adj, candidates, lambda n: n[0])


def _matches_path_or_glob(filename: str, pattern: str) -> bool:
    if glob.has_magic(pattern):
        return glob_match(filename, pattern)
    return filename == pattern


def _matches_forbid_file(filename: str, pattern: str) -> bool:
    if glob.has_magic(pattern):
        return glob_match(filename, pattern)
    return filename == pattern or filename.startswith(pattern + "/")


def _static_reachable_files_from_node(
    dep_graph: DependencyGraph,
    start: tuple[str, str],
    memo: dict[tuple[str, str], frozenset[str]],
) -> frozenset[str]:
    cached = memo.get(start)
    if cached is not None:
        return cached
    visited: set[tuple[str, str]] = {start}
    queue: deque[tuple[str, str]] = deque([start])
    files: set[str] = set()
    raw_seen: set[str] = set()

    while queue:
        cur = queue.popleft()
        cur_cached = memo.get(cur)
        if cur_cached is not None:
            files.update(cur_cached)
            continue
        chain = dep_graph.safe_python_file(cur[0])
        if chain is not None:
            files.update(chain)
        py_nbrs, raw_inputs = dep_graph.static_neighbors(cur)
        for raw_item in raw_inputs:
            if raw_item not in raw_seen:
                raw_seen.add(raw_item)
                files.update(dep_graph.expand_paths([raw_item], "hygiene closure"))
        for nxt in py_nbrs:
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)

    res = frozenset(files)
    memo[start] = res
    return res


def _compute_outgoing_fan_out(
    dep_graph: DependencyGraph,
    origin_files: set[str],
    reach_memo: dict[tuple[str, str], frozenset[str]],
    *,
    visited_nodes: set[tuple[str, str]] | None = None,
    include_pytest_plugins: bool = False,
) -> list[dict]:
    edges_seen: set[tuple[tuple[str, str], tuple[str, str]]] = set()
    rows: list[tuple[int, str, str]] = []
    for src_file in sorted(origin_files):
        summ = dep_graph.summary(src_file)
        if summ is None:
            continue
        for def_name in sorted(summ.defs, key=_seed_def_order_key):
            src_node = (src_file, def_name)
            if visited_nodes is not None and src_node not in visited_nodes:
                continue
            py_nbrs, _ = dep_graph.static_neighbors(src_node)
            for tgt_node in py_nbrs:
                if tgt_node[0] in origin_files or (src_node, tgt_node) in edges_seen:
                    continue
                edges_seen.add((src_node, tgt_node))
                reached = _static_reachable_files_from_node(dep_graph, tgt_node, reach_memo)
                ext_count = len(reached - origin_files)
                rows.append((ext_count, _format_node(src_node), _format_node(tgt_node)))
        if include_pytest_plugins:
            src_node = (src_file, MODULE_NODE)
            for mod_name in summ.pytest_plugins:
                targets: list[str] = list(dep_graph.package_init_files(mod_name))
                pf = dep_graph.resolve_module_file(mod_name, importing_file=src_file)
                if pf is not None:
                    targets.append(pf)
                for tf in targets:
                    tgt_node = (tf, MODULE_NODE)
                    if tf in origin_files or (src_node, tgt_node) in edges_seen:
                        continue
                    edges_seen.add((src_node, tgt_node))
                    reached = _static_reachable_files_from_node(dep_graph, tgt_node, reach_memo)
                    ext_count = len(reached - origin_files)
                    rows.append((ext_count, _format_node(src_node), _format_node(tgt_node)))

    rows.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [
        {"source": src_str, "target": tgt_str, "reachable_files": count}
        for count, src_str, tgt_str in rows[:TOP_FAN_OUT_LIMIT]
    ]


def _suite_conftest_files(
    manifest: Manifest,
    suite,
    visit_budget: list[int],
) -> list[str]:
    dep_graph: DependencyGraph = manifest.dep_graph
    found: set[str] = set()

    def add_ancestors(rel_path: str) -> None:
        for parent in (manifest.root / rel_path).parents:
            if not parent.is_relative_to(manifest.root):
                break
            cf_rel = (
                "conftest.py"
                if parent == manifest.root
                else f"{parent.relative_to(manifest.root).as_posix()}/conftest.py"
            )
            if dep_graph.safe_python_file(cf_rel) is not None:
                found.add(cf_rel)

    for tf in suite.inventory:
        add_ancestors(tf)
    for tr in suite.test_roots:
        if tr == ".":
            if dep_graph.safe_python_file("conftest.py") is not None:
                found.add("conftest.py")
        else:
            add_ancestors(f"{tr}/__probe__")
        tr_path = manifest.root if tr == "." else manifest.root / tr
        if not tr_path.is_dir():
            continue
        for path in walk_bounded(
            manifest.root,
            tr_path,
            excluded=dep_graph.excluded,
            budget=visit_budget,
            max_visits=manifest.max_visits,
        ):
            if path.is_dir() or path.name != "conftest.py":
                continue
            rel = path.relative_to(manifest.root).as_posix()
            if not any(glob_match(rel, pat) for pat in suite.include) or any(
                glob_match(rel, pat) for pat in suite.exclude
            ):
                continue
            if dep_graph.safe_python_file(rel) is not None:
                found.add(rel)

    return sorted(found)


def _evaluate_layer(
    manifest: Manifest,
    layer: LayerRule,
    visit_budget: list[int],
    reach_memo: dict[tuple[str, str], frozenset[str]],
) -> tuple[dict, list[dict], list[dict]]:
    dep_graph: DependencyGraph = manifest.dep_graph
    source_files: set[str] = set()
    seed_nodes: list[tuple[str, str]] = []
    seen_seeds: set[tuple[str, str]] = set()

    def add_seed(node: tuple[str, str]) -> None:
        if node not in seen_seeds:
            seen_seeds.add(node)
            seed_nodes.append(node)

    for src in layer.sources:
        if "::" in src:
            f_part, d_part = parse_node_ref(src, f"hygiene.layers[{layer.name}].sources")
            if dep_graph.safe_python_file(f_part) is None:
                raise DeclarationError(
                    f"hygiene layer {layer.name!r} source file does not exist or is excluded: {f_part}"
                )
            summ = dep_graph.summary(f_part)
            if summ is None or (d_part != MODULE_NODE and d_part not in summ.defs):
                raise DeclarationError(
                    f"hygiene layer {layer.name!r} source symbol does not exist: {src}"
                )
            source_files.add(f_part)
            add_seed((f_part, d_part))
        elif glob.has_magic(src):
            matched = expand(
                manifest.root,
                [src],
                f"hygiene.layers[{layer.name}].sources",
                excluded=dep_graph.excluded,
                budget=visit_budget,
                max_visits=manifest.max_visits,
            )
            for ep in matched:
                if ep.endswith(".py") and dep_graph.safe_python_file(ep) is not None:
                    summ = dep_graph.summary(ep)
                    if summ is not None:
                        source_files.add(ep)
                        for d in sorted(summ.defs, key=_seed_def_order_key):
                            add_seed((ep, d))
        else:
            cand = manifest.root / src
            if not os.path.lexists(cand):
                raise DeclarationError(
                    f"hygiene layer {layer.name!r} source path does not exist: {src}"
                )
            matched = expand(
                manifest.root,
                [src],
                f"hygiene.layers[{layer.name}].sources",
                excluded=dep_graph.excluded,
                budget=visit_budget,
                max_visits=manifest.max_visits,
            )
            py_matched = [
                ep
                for ep in matched
                if ep.endswith(".py") and dep_graph.safe_python_file(ep) is not None
            ]
            if not cand.is_dir() and not py_matched:
                raise DeclarationError(
                    f"hygiene layer {layer.name!r} source must be a Python file or directory: {src}"
                )
            for ep in py_matched:
                summ = dep_graph.summary(ep)
                if summ is not None:
                    source_files.add(ep)
                    for d in sorted(summ.defs, key=_seed_def_order_key):
                        add_seed((ep, d))

    dist: dict[tuple[str, str], int] = {}
    parent: dict[tuple[str, str], tuple[str, str] | None] = {}
    queue: deque[tuple[str, str]] = deque()
    reachable_files: set[str] = set()
    raw_file_origin: dict[str, tuple[tuple[str, str], int]] = {}
    seen_raw_patterns: set[str] = set()

    for seed in seed_nodes:
        dist[seed] = 0
        parent[seed] = None
        queue.append(seed)
        chain = dep_graph.safe_python_file(seed[0])
        if chain is not None:
            reachable_files.update(chain)

    while queue:
        cur = queue.popleft()
        cur_d = dist[cur]
        py_nbrs, raw_inputs = dep_graph.static_neighbors(cur)
        for raw_item in raw_inputs:
            if raw_item not in seen_raw_patterns:
                seen_raw_patterns.add(raw_item)
                for expanded_path in dep_graph.expand_paths([raw_item], "hygiene layer"):
                    reachable_files.add(expanded_path)
                    if expanded_path not in raw_file_origin:
                        raw_file_origin[expanded_path] = (cur, cur_d + 1)
        for nxt in sorted(py_nbrs, key=_node_order_key):
            if nxt not in dist:
                if len(dist) >= MAX_CLOSURE_NODES:
                    raise DeclarationError(
                        f"dependency graph closure exceeds {MAX_CLOSURE_NODES} nodes"
                    )
                dist[nxt] = cur_d + 1
                parent[nxt] = cur
                queue.append(nxt)
                chain = dep_graph.safe_python_file(nxt[0])
                if chain is not None:
                    reachable_files.update(chain)

    def reconstruct_node_path(end_node: tuple[str, str]) -> list[str]:
        chain_nodes: list[str] = []
        cur_node: tuple[str, str] | None = end_node
        while cur_node is not None:
            chain_nodes.append(_format_node(cur_node))
            cur_node = parent[cur_node]
        chain_nodes.reverse()
        return chain_nodes

    violations: list[dict] = []
    tightenable: list[dict] = []

    for fpat in layer.forbid:
        witness_path: list[str] | None = None
        matched_target: str | None = None
        if "::" in fpat:
            ff, fd = parse_node_ref(fpat, f"hygiene.layers[{layer.name}].forbid")
            target_node = (ff, fd)
            if target_node in dist:
                witness_path = reconstruct_node_path(target_node)
                matched_target = _format_node(target_node)
        else:
            matching_py = [u for u in dist if _matches_forbid_file(u[0], fpat)]
            best_py = (
                min(
                    matching_py,
                    key=lambda u: (dist[u], 1 if u[1] == MODULE_NODE else 0, u[0], u[1]),
                )
                if matching_py
                else None
            )
            matching_raw = [
                (rf, info[0], info[1])
                for rf, info in raw_file_origin.items()
                if _matches_forbid_file(rf, fpat)
            ]
            best_raw = (
                min(matching_raw, key=lambda item: (item[2], item[0])) if matching_raw else None
            )
            if best_py is not None and (best_raw is None or dist[best_py] <= best_raw[2]):
                witness_path = reconstruct_node_path(best_py)
                matched_target = best_py[0]
            elif best_raw is not None:
                rf, owner_node, _ = best_raw
                witness_path = [*reconstruct_node_path(owner_node), rf]
                matched_target = rf

        if witness_path is not None and matched_target is not None:
            witness_str = " -> ".join(witness_path)
            violations.append(
                {
                    "rule": "layers.forbid",
                    "layer": layer.name,
                    "forbid": fpat,
                    "matched_target": matched_target,
                    "witness_path": witness_path,
                    "witness": witness_str,
                    "message": (f"layer {layer.name!r} reaches forbidden {fpat!r}: {witness_str}"),
                }
            )

    measured_files = len(reachable_files)
    top_fan_out = _compute_outgoing_fan_out(
        dep_graph, source_files, reach_memo, visited_nodes=set(dist)
    )
    if layer.max_files is not None:
        if measured_files > layer.max_files:
            violations.append(
                {
                    "rule": "layers.max_files",
                    "layer": layer.name,
                    "ceiling": layer.max_files,
                    "measured": measured_files,
                    "top_fan_out": top_fan_out,
                    "message": (
                        f"layer {layer.name!r} closure has {measured_files} files, "
                        f"exceeding max_files ceiling {layer.max_files}"
                    ),
                }
            )
        elif measured_files < layer.max_files:
            tightenable.append(
                {
                    "rule": "layers.max_files",
                    "target": layer.name,
                    "ceiling": layer.max_files,
                    "measured": measured_files,
                    "headroom": layer.max_files - measured_files,
                    "suggested": measured_files,
                }
            )

    report = {
        "name": layer.name,
        "source_file_count": len(source_files),
        "reachable_files": measured_files,
        "max_files": layer.max_files,
        "forbid": list(layer.forbid),
        "top_fan_out": top_fan_out,
    }
    return report, violations, tightenable


def _classify_production_files(
    manifest: Manifest,
    candidate_py_files: set[str],
) -> list[str]:
    inventory_set = set(manifest.inventory)
    non_test = [
        f
        for f in candidate_py_files
        if f not in inventory_set and posixpath.basename(f) != "conftest.py"
    ]
    non_dot_test_roots = sorted(
        {tr for suite in manifest.suites for tr in suite.test_roots if tr != "."}
    )
    if not non_dot_test_roots:
        return sorted(non_test)

    def in_test_root(f: str) -> bool:
        return any(f == tr or f.startswith(tr + "/") for tr in non_dot_test_roots)

    outside = [f for f in non_test if not in_test_root(f)]

    # Exclude pure test-umbrella package __init__.py files (e.g. tests/__init__.py when
    # test_roots = ["tests/unit", "tests/integ"] and tests/ holds no production modules).
    filtered_outside: list[str] = []
    for f in outside:
        if posixpath.basename(f) == "__init__.py":
            parent_dir = posixpath.dirname(f)
            if parent_dir and any(tr.startswith(parent_dir + "/") for tr in non_dot_test_roots):
                has_other_outside = any(
                    other != f and other.startswith(parent_dir + "/") for other in outside
                )
                if not has_other_outside:
                    continue
        filtered_outside.append(f)

    if filtered_outside:
        return sorted(filtered_outside)

    # If all test_roots live under dedicated test directories (tests/, test/, testing/),
    # helper files inside them are test helpers rather than production modules.
    if all(tr.split("/", 1)[0] in DEDICATED_TEST_DIR_NAMES for tr in non_dot_test_roots):
        return []

    # Colocated source + test layout (e.g. test_roots = ["pkg"] with pkg/mod.py & pkg/test_mod.py).
    return sorted(non_test)


def _match_blast_radius_override(
    filename: str,
    overrides: dict[str, BlastRadiusOverride],
) -> BlastRadiusOverride | None:
    if not overrides:
        return None
    if filename in overrides and not glob.has_magic(filename):
        return overrides[filename]
    matched_globs: list[tuple[int, int, str, BlastRadiusOverride]] = []
    for pat, ov in overrides.items():
        if glob.has_magic(pat) and glob_match(filename, pat):
            lit_parts = []
            for part in pat.split("/"):
                if glob.has_magic(part):
                    break
                lit_parts.append(part)
            matched_globs.append((len(lit_parts), len(pat), pat, ov))
    if not matched_globs:
        return None
    matched_globs.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return matched_globs[0][3]


def _compute_reverse_reachability(
    manifest: Manifest,
    repo_py_files: list[str],
    whole_repo_adj: dict[tuple[str, str], tuple[tuple[str, str], ...]],
    visit_budget: list[int],
) -> tuple[list[str], int, list[dict]]:
    dep_graph: DependencyGraph = manifest.dep_graph
    rows_by_file: dict[str, list[dict]] = {}
    for row in manifest.registry:
        rows_by_file.setdefault(row["file"], []).append(row)

    suite_scoped: dict[str, set[str]] = {}
    for suite in manifest.suites:
        scoped_members = {
            tf
            for tf in suite.inventory
            if dep_graph.file_telescoped_policy(tf, rows_by_file.get(tf, [])) in ("scoped", "mixed")
        }
        suite_scoped[suite.name] = scoped_members

    all_scoped_tests = sorted({tf for members in suite_scoped.values() for tf in members})
    total_scoped = len(all_scoped_tests)

    test_closures: dict[str, set[str]] = {}
    closure_py_files: set[str] = set()
    for tf in all_scoped_tests:
        scope, _ = dep_graph.resolve_file_union(tf)
        eff_inputs = set(scope.inputs) | set(manifest.defaults.inputs)
        for row in rows_by_file.get(tf, []):
            if scoping(row):
                eff_inputs.update(manifest.declarations[row["id"]].inputs)
        test_closures[tf] = eff_inputs
        for item in eff_inputs:
            if item.endswith(".py") and dep_graph.safe_python_file(item) is not None:
                closure_py_files.add(item)

    candidate_py = set(repo_py_files) | closure_py_files
    production_files = _classify_production_files(manifest, candidate_py)
    production_set = set(production_files)

    # Reverse file -> reaching scoped test files index across all reached files (including conftests/tests).
    file_to_tests: dict[str, list[str]] = {pf: [] for pf in production_files}
    for tf in all_scoped_tests:
        for reached_file in test_closures[tf]:
            file_to_tests.setdefault(reached_file, []).append(tf)

    # Collect cross-file incoming edges into production modules across repo, tests, and conftests.
    extra_scan_files = set(all_scoped_tests)
    for suite in manifest.suites:
        extra_scan_files.update(_suite_conftest_files(manifest, suite, visit_budget))

    all_edge_sources: dict[tuple[str, str], tuple[tuple[str, str], ...]] = dict(whole_repo_adj)
    for extra_file in sorted(extra_scan_files):
        summ = dep_graph.summary(extra_file)
        if summ is None:
            continue
        for def_name in sorted(summ.defs, key=_seed_def_order_key):
            node = (extra_file, def_name)
            if node not in all_edge_sources:
                py_nbrs, _ = dep_graph.static_neighbors(node)
                all_edge_sources[node] = py_nbrs
        if posixpath.basename(extra_file) == "conftest.py":
            mod_node = (extra_file, MODULE_NODE)
            plugin_nbrs: list[tuple[str, str]] = list(all_edge_sources.get(mod_node, ()))
            for mod_name in summ.pytest_plugins:
                for init_f in dep_graph.package_init_files(mod_name):
                    plugin_nbrs.append((init_f, MODULE_NODE))
                pf = dep_graph.resolve_module_file(mod_name, importing_file=extra_file)
                if pf is not None:
                    plugin_nbrs.append((pf, MODULE_NODE))
            all_edge_sources[mod_node] = tuple(dict.fromkeys(plugin_nbrs))

    incoming_by_prod: dict[str, list[tuple[int, str, str]]] = {pf: [] for pf in production_files}
    seen_incoming: set[tuple[str, str, str]] = set()
    for (src_file, src_def), nbrs in all_edge_sources.items():
        src_test_count = len(file_to_tests.get(src_file, ()))
        src_label = f"{src_file}::{src_def}"
        for tgt_file, tgt_def in nbrs:
            if tgt_file == src_file or tgt_file not in production_set:
                continue
            tgt_label = f"{tgt_file}::{tgt_def}"
            edge_key = (tgt_file, src_label, tgt_label)
            if edge_key in seen_incoming:
                continue
            seen_incoming.add(edge_key)
            incoming_by_prod[tgt_file].append((src_test_count, src_label, tgt_label))

    ranked_modules: list[dict] = []
    for pf in production_files:
        reaching = file_to_tests[pf]
        count = len(reaching)
        fraction = (count / total_scoped) if total_scoped > 0 else 0.0
        reaching_set = set(reaching)
        affected_suites = sorted(
            suite.name for suite in manifest.suites if reaching_set & suite_scoped[suite.name]
        )
        inc_rows = incoming_by_prod[pf]
        inc_rows.sort(key=lambda item: (-item[0], item[1], item[2]))
        incoming_edges = [
            {
                "source": src_str,
                "target": tgt_str,
                "test_file_count": edge_tests,
            }
            for edge_tests, src_str, tgt_str in inc_rows[:TOP_INCOMING_EDGES_LIMIT]
        ]
        ranked_modules.append(
            {
                "file": pf,
                "test_file_count": count,
                "test_file_fraction": fraction,
                "affected_suites": affected_suites,
                "incoming_edges": incoming_edges,
            }
        )

    ranked_modules.sort(key=lambda row: (-row["test_file_count"], row["file"]))
    return production_files, total_scoped, ranked_modules


def _suggested_fraction(measured_count: int, total_scoped: int) -> float:
    if total_scoped <= 0:
        return 1.0
    if measured_count <= 0:
        # Lowest clean positive fraction in (0, 1] permitting 0 invalidated test files.
        raw = 0.5 / total_scoped
    else:
        raw = measured_count / total_scoped
    rounded_up = math.ceil(raw * FRACTION_PRECISION - 1e-12) / FRACTION_PRECISION
    return min(1.0, max(1.0 / FRACTION_PRECISION, rounded_up))


def _check_fraction_tightenable(
    *,
    rule: str,
    target: str,
    ceiling: float,
    measured_count: int,
    total_scoped: int,
    tightenable: list[dict],
) -> None:
    if total_scoped <= 0:
        return
    measured_fraction = measured_count / total_scoped
    if measured_fraction > ceiling + 1e-12:
        return
    suggested = _suggested_fraction(measured_count, total_scoped)
    if ceiling > suggested + 1e-12:
        tightenable.append(
            {
                "rule": rule,
                "target": target,
                "ceiling": ceiling,
                "measured": measured_fraction,
                "headroom": round(ceiling - measured_fraction, 6),
                "suggested": suggested,
            }
        )


def compute_blast_radius(manifest: Manifest, *, top: int = 20) -> dict:
    """Compute ranked reverse-reachability blast radius across scoped test files."""
    if type(top) is not int or top < 1:
        raise DeclarationError("top must be a positive integer")
    if manifest.dep_graph is None:
        raise DeclarationError(
            "dependency_graph is not enabled in [tool.pytest_telescope.dependency_graph]"
        )
    visit_budget = [0]
    repo_py_files = _discover_repo_python_files(manifest, visit_budget)
    whole_repo_adj = _build_whole_repo_def_graph(manifest.dep_graph, repo_py_files)
    production_files, total_scoped, ranked_modules = _compute_reverse_reachability(
        manifest, repo_py_files, whole_repo_adj, visit_budget
    )
    return {
        "mode": "deps-blast-radius",
        "python_roots": list(manifest.dep_graph.config.python_roots),
        "suites": [suite.name for suite in manifest.suites],
        "top": top,
        "scoped_test_file_count": total_scoped,
        "production_file_count": len(production_files),
        "modules": ranked_modules[:top],
    }


def evaluate_hygiene(manifest: Manifest, *, strict_tighten: bool = False) -> dict:
    """Evaluate all configured ``[tool.pytest_telescope.hygiene]`` rules against ``manifest``."""
    if type(strict_tighten) is not bool:
        raise DeclarationError("strict_tighten must be a boolean")
    if manifest.dep_graph is None:
        raise DeclarationError(
            "dependency_graph is not enabled in [tool.pytest_telescope.dependency_graph]"
        )
    dep_graph: DependencyGraph = manifest.dep_graph
    config: HygieneConfig | None = manifest.hygiene
    configured = config is not None
    eff_config = config if config is not None else HygieneConfig()

    visit_budget = [0]
    reach_memo: dict[tuple[str, str], frozenset[str]] = {}
    repo_py_files = _discover_repo_python_files(manifest, visit_budget)
    whole_repo_adj = _build_whole_repo_def_graph(dep_graph, repo_py_files)
    multi_sccs, pkg_map = _tarjan_multi_file_sccs(whole_repo_adj, dep_graph.config.python_roots)

    violations: list[dict] = []
    tightenable: list[dict] = []

    # 1. Whole-repo Acyclic Dependencies Principle (ADP) checks.
    measured_max_scc_files = max((len(scc.files) for scc in multi_sccs), default=0)
    measured_max_scc_defs = max((len(scc.nodes) for scc in multi_sccs), default=0)
    cross_pkg_sccs = [scc for scc in multi_sccs if len(scc.packages) >= 2]
    scc_adj_cache: dict[int, dict[tuple[str, str], tuple[tuple[str, str], ...]]] = {}

    def get_scc_adj(idx: int, scc: MultiFileSCC):
        cached = scc_adj_cache.get(idx)
        if cached is None:
            cached = _induced_scc_adj(scc, whole_repo_adj)
            scc_adj_cache[idx] = cached
        return cached

    if eff_config.max_scc_files is not None:
        exceeded = [
            (idx, scc)
            for idx, scc in enumerate(multi_sccs)
            if len(scc.files) > eff_config.max_scc_files
        ]
        for idx, scc in exceeded:
            witness_path = _shortest_multi_file_cycle(scc, get_scc_adj(idx, scc))
            witness_str = " -> ".join(witness_path)
            violations.append(
                {
                    "rule": "max_scc_files",
                    "ceiling": eff_config.max_scc_files,
                    "measured": len(scc.files),
                    "scc_files": list(scc.files),
                    "scc_def_count": len(scc.nodes),
                    "witness_path": witness_path,
                    "witness": witness_str,
                    "message": (
                        f"multi-file SCC spans {len(scc.files)} files "
                        f"(exceeding max_scc_files ceiling {eff_config.max_scc_files}): {witness_str}"
                    ),
                }
            )
        if not exceeded and measured_max_scc_files < eff_config.max_scc_files:
            tightenable.append(
                {
                    "rule": "max_scc_files",
                    "target": "*",
                    "ceiling": eff_config.max_scc_files,
                    "measured": measured_max_scc_files,
                    "headroom": eff_config.max_scc_files - measured_max_scc_files,
                    "suggested": measured_max_scc_files,
                }
            )

    if eff_config.max_scc_defs is not None:
        exceeded_defs = [
            (idx, scc)
            for idx, scc in enumerate(multi_sccs)
            if len(scc.nodes) > eff_config.max_scc_defs
        ]
        for idx, scc in exceeded_defs:
            witness_path = _shortest_multi_file_cycle(scc, get_scc_adj(idx, scc))
            witness_str = " -> ".join(witness_path)
            violations.append(
                {
                    "rule": "max_scc_defs",
                    "ceiling": eff_config.max_scc_defs,
                    "measured": len(scc.nodes),
                    "scc_files": list(scc.files),
                    "scc_def_count": len(scc.nodes),
                    "witness_path": witness_path,
                    "witness": witness_str,
                    "message": (
                        f"multi-file SCC spans {len(scc.nodes)} definitions across {len(scc.files)} files "
                        f"(exceeding max_scc_defs ceiling {eff_config.max_scc_defs}): {witness_str}"
                    ),
                }
            )
        if not exceeded_defs and measured_max_scc_defs < eff_config.max_scc_defs:
            tightenable.append(
                {
                    "rule": "max_scc_defs",
                    "target": "*",
                    "ceiling": eff_config.max_scc_defs,
                    "measured": measured_max_scc_defs,
                    "headroom": eff_config.max_scc_defs - measured_max_scc_defs,
                    "suggested": measured_max_scc_defs,
                }
            )

    if not eff_config.allow_cross_package_scc:
        for idx, scc in enumerate(multi_sccs):
            if len(scc.packages) < 2:
                continue
            witness_path = _shortest_cross_package_cycle(scc, get_scc_adj(idx, scc), pkg_map)
            witness_str = " -> ".join(witness_path)
            violations.append(
                {
                    "rule": "allow_cross_package_scc",
                    "packages": list(scc.packages),
                    "scc_files": list(scc.files),
                    "scc_file_count": len(scc.files),
                    "scc_def_count": len(scc.nodes),
                    "witness_path": witness_path,
                    "witness": witness_str,
                    "message": (
                        f"cross-package SCC spans packages {list(scc.packages)} "
                        f"({len(scc.files)} files, {len(scc.nodes)} defs): {witness_str}"
                    ),
                }
            )

    for pattern in eff_config.forbid_scc_files:
        for idx, scc in enumerate(multi_sccs):
            matched_files = [f for f in scc.files if _matches_path_or_glob(f, pattern)]
            for mf in matched_files:
                witness_path = _shortest_cycle_through_file(scc, get_scc_adj(idx, scc), mf)
                witness_str = " -> ".join(witness_path)
                violations.append(
                    {
                        "rule": "forbid_scc_files",
                        "pattern": pattern,
                        "file": mf,
                        "scc_files": list(scc.files),
                        "scc_file_count": len(scc.files),
                        "scc_def_count": len(scc.nodes),
                        "witness_path": witness_path,
                        "witness": witness_str,
                        "message": (
                            f"forbidden SCC file {mf!r} (matching {pattern!r}) participates in a "
                            f"multi-file SCC ({len(scc.files)} files, {len(scc.nodes)} defs): {witness_str}"
                        ),
                    }
                )

    # 2. Per-suite conftest.py closure ceilings (ISP).
    conftest_reports: list[dict] = []
    wildcard_conftest_measured: list[int] = []
    for suite in manifest.suites:
        suite_cfs = _suite_conftest_files(manifest, suite, visit_budget)
        cf_closure: set[str] = set()
        if dep_graph.config.include_conftest:
            for cf in suite_cfs:
                scope, _ = dep_graph.resolve_file_union(cf)
                cf_closure.update(scope.inputs)
        measured_cf = len(cf_closure)
        fan_out = (
            _compute_outgoing_fan_out(
                dep_graph, set(suite_cfs), reach_memo, include_pytest_plugins=True
            )
            if suite_cfs and dep_graph.config.include_conftest
            else []
        )
        matched_key: str | None = None
        ceiling_cf: int | None = None
        if suite.name in eff_config.conftest_max_files:
            matched_key = suite.name
            ceiling_cf = eff_config.conftest_max_files[suite.name]
        elif "*" in eff_config.conftest_max_files:
            matched_key = "*"
            ceiling_cf = eff_config.conftest_max_files["*"]

        if ceiling_cf is not None:
            if measured_cf > ceiling_cf:
                violations.append(
                    {
                        "rule": "conftest_max_files",
                        "suite": suite.name,
                        "conftest_files": suite_cfs,
                        "ceiling": ceiling_cf,
                        "measured": measured_cf,
                        "top_fan_out": fan_out,
                        "message": (
                            f"suite {suite.name!r} conftest.py closure has {measured_cf} files, "
                            f"exceeding conftest_max_files ceiling {ceiling_cf}"
                        ),
                    }
                )
            elif matched_key == suite.name and measured_cf < ceiling_cf:
                tightenable.append(
                    {
                        "rule": "conftest_max_files",
                        "target": suite.name,
                        "ceiling": ceiling_cf,
                        "measured": measured_cf,
                        "headroom": ceiling_cf - measured_cf,
                        "suggested": measured_cf,
                    }
                )
            if matched_key == "*":
                wildcard_conftest_measured.append(measured_cf)

        conftest_reports.append(
            {
                "suite": suite.name,
                "conftest_files": suite_cfs,
                "reachable_files": measured_cf,
                "ceiling": ceiling_cf,
                "top_fan_out": fan_out,
            }
        )

    if wildcard_conftest_measured:
        wc_ceiling = eff_config.conftest_max_files["*"]
        wc_max = max(wildcard_conftest_measured)
        if wc_max < wc_ceiling:
            tightenable.append(
                {
                    "rule": "conftest_max_files",
                    "target": "*",
                    "ceiling": wc_ceiling,
                    "measured": wc_max,
                    "headroom": wc_ceiling - wc_max,
                    "suggested": wc_max,
                }
            )

    # 3. Declarative layer / Dependency-Inversion rules.
    layer_reports: list[dict] = []
    for layer in eff_config.layers:
        l_report, l_violations, l_tighten = _evaluate_layer(
            manifest, layer, visit_budget, reach_memo
        )
        layer_reports.append(l_report)
        violations.extend(l_violations)
        tightenable.extend(l_tighten)

    # 4. Reverse-reachability blast-radius ratchets.
    production_files, total_scoped, ranked_modules = _compute_reverse_reachability(
        manifest, repo_py_files, whole_repo_adj, visit_budget
    )
    measured_max_br_files = max((row["test_file_count"] for row in ranked_modules), default=0)
    measured_max_br_fraction = max(
        (row["test_file_fraction"] for row in ranked_modules), default=0.0
    )

    has_br_rules = (
        eff_config.max_blast_radius_files is not None
        or eff_config.max_blast_radius_fraction is not None
        or bool(eff_config.blast_radius_overrides)
    )
    if has_br_rules:
        non_overridden_counts: list[int] = []
        override_matched_counts: dict[str, list[int]] = {
            pat: [] for pat in eff_config.blast_radius_overrides
        }
        for row in ranked_modules:
            pf = row["file"]
            count = row["test_file_count"]
            fraction = row["test_file_fraction"]
            ov = _match_blast_radius_override(pf, eff_config.blast_radius_overrides)
            if ov is not None:
                override_matched_counts[ov.pattern].append(count)
                eff_max_files = ov.max_files
                eff_max_fraction = ov.max_fraction
                ov_key: str | None = ov.pattern
            else:
                non_overridden_counts.append(count)
                eff_max_files = eff_config.max_blast_radius_files
                eff_max_fraction = eff_config.max_blast_radius_fraction
                ov_key = None

            if eff_max_files is not None and count > eff_max_files:
                violations.append(
                    {
                        "rule": "max_blast_radius_files",
                        "file": pf,
                        "override": ov_key,
                        "ceiling": eff_max_files,
                        "measured": count,
                        "test_file_count": count,
                        "scoped_test_file_count": total_scoped,
                        "test_file_fraction": fraction,
                        "affected_suites": row["affected_suites"],
                        "top_incoming_edges": row["incoming_edges"],
                        "message": (
                            f"production module {pf!r} invalidates {count}/{total_scoped} scoped test files, "
                            f"exceeding blast-radius file ceiling {eff_max_files}"
                        ),
                    }
                )
            if eff_max_fraction is not None and fraction > eff_max_fraction + 1e-12:
                violations.append(
                    {
                        "rule": "max_blast_radius_fraction",
                        "file": pf,
                        "override": ov_key,
                        "ceiling": eff_max_fraction,
                        "measured": fraction,
                        "test_file_count": count,
                        "scoped_test_file_count": total_scoped,
                        "test_file_fraction": fraction,
                        "affected_suites": row["affected_suites"],
                        "top_incoming_edges": row["incoming_edges"],
                        "message": (
                            f"production module {pf!r} invalidates {count}/{total_scoped} "
                            f"({fraction:.3f}) scoped test files, exceeding blast-radius fraction ceiling "
                            f"{eff_max_fraction}"
                        ),
                    }
                )

        if non_overridden_counts:
            max_non_ov = max(non_overridden_counts)
            if (
                eff_config.max_blast_radius_files is not None
                and max_non_ov < eff_config.max_blast_radius_files
            ):
                tightenable.append(
                    {
                        "rule": "max_blast_radius_files",
                        "target": "*",
                        "ceiling": eff_config.max_blast_radius_files,
                        "measured": max_non_ov,
                        "headroom": eff_config.max_blast_radius_files - max_non_ov,
                        "suggested": max_non_ov,
                    }
                )
            if eff_config.max_blast_radius_fraction is not None:
                _check_fraction_tightenable(
                    rule="max_blast_radius_fraction",
                    target="*",
                    ceiling=eff_config.max_blast_radius_fraction,
                    measured_count=max_non_ov,
                    total_scoped=total_scoped,
                    tightenable=tightenable,
                )

        for pat, ov in eff_config.blast_radius_overrides.items():
            matched_counts = override_matched_counts[pat]
            if not matched_counts:
                continue
            max_ov_count = max(matched_counts)
            if ov.max_files is not None and max_ov_count < ov.max_files:
                tightenable.append(
                    {
                        "rule": "blast_radius_overrides.max_files",
                        "target": pat,
                        "ceiling": ov.max_files,
                        "measured": max_ov_count,
                        "headroom": ov.max_files - max_ov_count,
                        "suggested": max_ov_count,
                    }
                )
            if ov.max_fraction is not None:
                _check_fraction_tightenable(
                    rule="blast_radius_overrides.max_fraction",
                    target=pat,
                    ceiling=ov.max_fraction,
                    measured_count=max_ov_count,
                    total_scoped=total_scoped,
                    tightenable=tightenable,
                )

    ok = not violations and not (strict_tighten and bool(tightenable))
    return {
        "mode": "check",
        "status": "passed" if ok else "failed",
        "ok": ok,
        "configured": configured,
        "strict_tighten": strict_tighten,
        "python_roots": list(dep_graph.config.python_roots),
        "suites": [suite.name for suite in manifest.suites],
        "summary": {
            "multi_file_scc_count": len(multi_sccs),
            "max_scc_files": measured_max_scc_files,
            "max_scc_defs": measured_max_scc_defs,
            "cross_package_scc_count": len(cross_pkg_sccs),
            "production_file_count": len(production_files),
            "scoped_test_file_count": total_scoped,
            "max_blast_radius_files": measured_max_br_files,
            "max_blast_radius_fraction": measured_max_br_fraction,
            "rules_checked": eff_config.rule_count,
            "violation_count": len(violations),
            "tightenable_count": len(tightenable),
        },
        "checks": {
            "adp": {
                "multi_file_scc_count": len(multi_sccs),
                "max_scc_files": {
                    "ceiling": eff_config.max_scc_files,
                    "measured": measured_max_scc_files,
                },
                "max_scc_defs": {
                    "ceiling": eff_config.max_scc_defs,
                    "measured": measured_max_scc_defs,
                },
                "allow_cross_package_scc": eff_config.allow_cross_package_scc,
                "cross_package_scc_count": len(cross_pkg_sccs),
                "forbid_scc_files": list(eff_config.forbid_scc_files),
            },
            "conftest": conftest_reports,
            "layers": layer_reports,
            "blast_radius": {
                "max_blast_radius_files": eff_config.max_blast_radius_files,
                "max_blast_radius_fraction": eff_config.max_blast_radius_fraction,
                "override_count": len(eff_config.blast_radius_overrides),
                "measured_max_files": measured_max_br_files,
                "measured_max_fraction": measured_max_br_fraction,
                "top_modules": ranked_modules[:TOP_FAN_OUT_LIMIT],
            },
        },
        "violations": violations,
        "tightenable": tightenable,
    }


def check_hygiene(
    root,
    *,
    suites=None,
    cache_dir=None,
    dep_graph_cache_dir=None,
    no_cache: bool = False,
    strict_tighten: bool = False,
) -> dict:
    """Load ``root`` and evaluate ``[tool.pytest_telescope.hygiene]`` rules."""
    if type(no_cache) is not bool:
        raise DeclarationError("no_cache must be a boolean")
    if type(strict_tighten) is not bool:
        raise DeclarationError("strict_tighten must be a boolean")
    root_path = Path(root).resolve()
    state = (
        Path(cache_dir).resolve()
        if cache_dir is not None
        else root_path / ".pytest-telescope/cache"
    )
    manifest = load(
        root_path,
        cache_dir=state,
        dep_graph_cache_dir=dep_graph_cache_dir,
        suite_names=suites,
        use_dep_cache=not no_cache,
    )
    if manifest.dep_graph is None:
        raise DeclarationError(
            "dependency_graph is not enabled in [tool.pytest_telescope.dependency_graph]"
        )
    try:
        result = evaluate_hygiene(manifest, strict_tighten=strict_tighten)
        if not no_cache:
            manifest.dep_graph.flush_cache()
        render_json(result, manifest.max_output_bytes)
        return result
    finally:
        manifest.dep_graph.close_readers()


def blast_radius(
    root,
    *,
    top: int = 20,
    suites=None,
    cache_dir=None,
    dep_graph_cache_dir=None,
    no_cache: bool = False,
) -> dict:
    """Load ``root`` and compute ranked reverse-reachability blast radius."""
    if type(no_cache) is not bool:
        raise DeclarationError("no_cache must be a boolean")
    if type(top) is not int or top < 1:
        raise DeclarationError("top must be a positive integer")
    root_path = Path(root).resolve()
    state = (
        Path(cache_dir).resolve()
        if cache_dir is not None
        else root_path / ".pytest-telescope/cache"
    )
    manifest = load(
        root_path,
        cache_dir=state,
        dep_graph_cache_dir=dep_graph_cache_dir,
        suite_names=suites,
        use_dep_cache=not no_cache,
    )
    if manifest.dep_graph is None:
        raise DeclarationError(
            "dependency_graph is not enabled in [tool.pytest_telescope.dependency_graph]"
        )
    try:
        blast = compute_blast_radius(manifest, top=top)
        if not no_cache:
            manifest.dep_graph.flush_cache()
        result = {
            **blast,
            "cache_hits": manifest.dep_graph.cache_hits,
            "cache_misses": manifest.dep_graph.cache_misses,
            "snapshot_hit": manifest.dep_graph.snapshot_hit,
            "tree_digest": manifest.dep_graph.tree_digest,
        }
        render_json(result, manifest.max_output_bytes)
        return result
    finally:
        manifest.dep_graph.close_readers()
