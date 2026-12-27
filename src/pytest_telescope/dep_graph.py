"""Cached module-level definition dependency graph for static input discovery.

Nodes are ``(file_path, def_name)`` pairs where ``def_name`` is ``"<module>"``
(module-level execution on import), a top-level function/class/constant name, or
``"ClassName.method_name"`` for class methods.

Per-file AST summaries are pure functions of file bytes, keyed by SHA-256 and
optionally cached under ``<cache_dir>/dep_graph/``. Cross-module edges, pytest
fixture links, configured non-import edges, and per-file/per-definition overrides
are resolved deterministically in memory over those summaries and projected to
bounded canonical project inputs for Bubblewrap views.
"""

import ast
import fnmatch
import os
import posixpath
import stat as stat_mod
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import markers
from .dep_graph_store import (
    SNAPSHOT_VERSION,
    SnapshotStore,
    SummaryStore,
    VerifiedDiskReader,
    compute_config_digest,
    compute_tree_digest,
    is_digest,
)
from .model import (
    MAX_INPUT_PATHS,
    DeclarationError,
    InfrastructureError,
    canonical_path,
    environment_names,
    excluded_namespace,
    mapping,
    relative,
    sequence,
)
from .result import owner_identity

CACHE_VERSION = "dep-graph-summary-v3"
MODULE_NODE = "<module>"
MAX_EDGES = 16_384
MAX_EDGE_TARGETS = 256
MAX_OVERRIDES = 16_384
MAX_PYTHON_ROOTS = 64
MAX_REEXPORT_HOPS = 32
MAX_CLOSURE_NODES = 200_000
MAX_CACHE_BYTES = 16 * 1024 * 1024
MAX_SYMLINK_HOPS = 64

_LIFECYCLE_METHODS = frozenset(
    {
        "__init__",
        "__new__",
        "__init_subclass__",
        "setup_method",
        "teardown_method",
        "setup_class",
        "teardown_class",
        "setUp",
        "tearDown",
        "setUpClass",
        "tearDownClass",
    }
)


@dataclass(frozen=True)
class OverrideSpec:
    target: str
    telescoped: bool | None = None
    discover: bool | None = None
    inputs: tuple[str, ...] = ()
    edges: tuple[str, ...] = ()
    bundles: tuple[str, ...] = ()
    distributions: tuple[str, ...] = ()
    env: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    absent: tuple[str, ...] = ()
    cache: bool | None = None


@dataclass(frozen=True)
class DepGraphConfig:
    enabled: bool
    default_scoped: bool
    python_roots: tuple[str, ...]
    include_conftest: bool
    cache: bool
    edges: dict[tuple[str, str], tuple[str, ...]]
    overrides: dict[tuple[str, str | None], OverrideSpec]
    python_functions: tuple[str, ...] = ("test_*",)
    cache_dir: str | None = None


@dataclass(frozen=True)
class ResolvedScope:
    inputs: tuple[str, ...]
    absent: tuple[str, ...]
    distributions: tuple[str, ...]
    env: tuple[str, ...]
    tools: tuple[str, ...]
    cache: bool


@dataclass
class _NodeSummary:
    kind: str
    refs: tuple[str, ...]
    attr_refs: tuple[tuple[str, ...], ...]
    local_imports: tuple[dict, ...]
    fixture_params: tuple[str, ...]
    is_fixture: bool
    autouse: bool
    fixture_name: str | None
    methods: tuple[str, ...] = ()
    has_usefixtures: bool = False


@dataclass(frozen=True)
class _StaticClosure:
    files: frozenset[str]
    raw_inputs: frozenset[str]


@dataclass
class _FileSummary:
    sha256: str
    top_imports: tuple[dict, ...]
    all_exports: tuple[str, ...] | None
    pytest_plugins: tuple[str, ...]
    defs: dict[str, _NodeSummary]
    classes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    source_bytes: int = 0
    node_count: int = 0
    max_depth: int = 0
    marker_rows: tuple[dict, ...] | None = None


def _valid_def_name(name, *, allow_module=True):
    if name == MODULE_NODE:
        return allow_module
    parts = name.split(".")
    return 1 <= len(parts) <= 16 and all(part.isidentifier() for part in parts)


def parse_node_ref(text, label, *, allow_file_only=False, allow_module=True):
    """Parse ``path.py``, ``path.py::<module>``, ``path.py::def``, or ``path.py::Cls.m``."""
    if type(text) is not str or not text or len(text) > 4096:
        raise DeclarationError(f"{label} requires a nonempty node reference string")
    if "::" in text:
        file_part, def_part = text.split("::", 1)
        if not canonical_path(file_part) or not file_part.endswith(".py"):
            raise DeclarationError(f"{label} requires a canonical project-relative Python file")
        if not _valid_def_name(def_part, allow_module=allow_module):
            raise DeclarationError(f"{label} has an invalid definition name: {def_part}")
        return file_part, def_part
    if not canonical_path(text) or not text.endswith(".py"):
        raise DeclarationError(f"{label} requires a canonical project-relative Python file")
    return text, None if allow_file_only else MODULE_NODE


def _has_symlink_component(root: Path, rel: str) -> bool:
    if rel == ".":
        return False
    parts = Path(rel).parts
    return any((root / Path(*parts[:depth])).is_symlink() for depth in range(1, len(parts) + 1))


def _follow_safe_symlink_details(
    root: Path,
    rel: str,
    excluded: set[str],
    excluded_memo: dict | None = None,
) -> tuple[list[str], list[tuple[str, str]]] | None:
    """Follow leaf symlinks inside root, returning (chain, link_pairs) or None if unsafe."""
    chain: list[str] = []
    link_pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    cur = rel
    root_str = str(root)
    while True:
        if cur in seen or len(seen) >= MAX_SYMLINK_HOPS:
            return None
        if not canonical_path(cur) or excluded_namespace(root, cur, excluded, excluded_memo):
            return None
        cur_parts = cur.split("/")
        if len(cur_parts) > 1:
            prefix = root_str
            for part in cur_parts[:-1]:
                prefix = os.path.join(prefix, part)
                if os.path.islink(prefix):
                    return None
        path = os.path.join(root_str, cur)
        try:
            st = os.lstat(path)
        except OSError:
            return None

        if stat_mod.S_ISLNK(st.st_mode):
            seen.add(cur)
            chain.append(cur)
            try:
                text = os.readlink(path)
            except OSError:
                return None
            if os.path.isabs(text) or "\x00" in text:
                return None
            link_pairs.append((cur, text))
            cur = posixpath.normpath(posixpath.join(posixpath.dirname(cur), text))
            continue
        if stat_mod.S_ISREG(st.st_mode):
            chain.append(cur)
            return chain, link_pairs
        return None


def _follow_safe_symlink_chain(
    root: Path,
    rel: str,
    excluded: set[str],
    excluded_memo: dict | None = None,
) -> list[str] | None:
    """Follow leaf symlinks inside root, returning every link plus final target or None if unsafe."""
    details = _follow_safe_symlink_details(root, rel, excluded, excluded_memo)
    return None if details is None else details[0]


def _is_type_checking_guard(test):
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if (
        isinstance(test, ast.Attribute)
        and test.attr == "TYPE_CHECKING"
        and isinstance(test.value, ast.Name)
    ):
        return True
    return False


def _is_main_guard(test):
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    left, right = test.left, test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "__name__"
        and isinstance(right, ast.Constant)
        and right.value == "__main__"
    ) or (
        isinstance(right, ast.Name)
        and right.id == "__name__"
        and isinstance(left, ast.Constant)
        and left.value == "__main__"
    )


def _attr_chain(node):
    parts = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        parts.reverse()
        return tuple(parts)
    return None


def _literal_strings(node):
    if isinstance(node, ast.Constant) and type(node.value) is str:
        return [node.value]
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        values = []
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and type(elt.value) is str:
                values.append(elt.value)
            else:
                return None
        return values
    return None


def _fixture_info(decorators):
    is_fixture = False
    autouse = False
    fixture_name = None
    usefixtures = []
    for dec in decorators:
        call = dec if isinstance(dec, ast.Call) else None
        target = dec.func if call is not None else dec
        dotted = markers.dotted(target)
        if dotted in ("pytest.fixture", "fixture") or dotted.endswith(".fixture"):
            is_fixture = True
            if call is not None:
                for kw in call.keywords:
                    if kw.arg == "autouse" and isinstance(kw.value, ast.Constant):
                        if kw.value.value is True:
                            autouse = True
                    elif kw.arg == "name" and isinstance(kw.value, ast.Constant):
                        if type(kw.value.value) is str and kw.value.value:
                            fixture_name = kw.value.value
        if call is not None and dotted == "pytest.mark.usefixtures":
            for arg in call.args:
                if isinstance(arg, ast.Constant) and type(arg.value) is str and arg.value:
                    usefixtures.append(arg.value)
    return is_fixture, autouse, fixture_name, usefixtures


def _dynamic_import_from_call(node):
    """Detect literal importlib.import_module('pkg.mod') and __import__('pkg.mod')."""
    if not isinstance(node, ast.Call) or not node.args:
        return None
    dotted = markers.dotted(node.func)
    if dotted not in ("importlib.import_module", "import_module", "__import__"):
        return None
    first = node.args[0]
    if not isinstance(first, ast.Constant) or type(first.value) is not str or not first.value:
        return None
    mod = first.value
    if dotted == "__import__":
        return {
            "kind": "import",
            "module": mod,
            "asname": mod.split(".")[0],
            "level": 0,
            "explicit_alias": False,
        }
    if mod.startswith("."):
        pkg_arg = None
        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
            if type(node.args[1].value) is str:
                pkg_arg = node.args[1].value
        for kw in node.keywords:
            if kw.arg == "package" and isinstance(kw.value, ast.Constant):
                if type(kw.value.value) is str:
                    pkg_arg = kw.value.value
        if pkg_arg:
            level = len(mod) - len(mod.lstrip("."))
            rel = mod.lstrip(".")
            parts = pkg_arg.split(".")
            if level > 1:
                parts = parts[: -(level - 1)] if level - 1 <= len(parts) else []
            full = ".".join([*parts, rel]) if rel else ".".join(parts)
            if full:
                return {
                    "kind": "import",
                    "module": full,
                    "asname": None,
                    "level": 0,
                    "explicit_alias": False,
                }
        return None
    return {
        "kind": "import",
        "module": mod,
        "asname": None,
        "level": 0,
        "explicit_alias": False,
    }


def _collect_expr_and_stmts(
    nodes,
    *,
    refs,
    attr_refs,
    imports,
    skip_nested_defs=False,
    skip_type_checking=True,
    skip_main_guard=False,
    skip_undecorated_func_annotations=False,
):
    """Iteratively collect name refs, dotted attribute chains, and imports."""
    stack = list(reversed(nodes))
    while stack:
        node = stack.pop()
        if node is None:
            continue
        if isinstance(node, ast.If):
            if skip_type_checking and _is_type_checking_guard(node.test):
                stack.extend(reversed(node.orelse))
                continue
            if skip_main_guard and _is_main_guard(node.test):
                stack.extend(reversed(node.orelse))
                continue
            stack.extend(reversed(node.orelse))
            stack.extend(reversed(node.body))
            stack.append(node.test)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                asname = alias.asname or alias.name.split(".")[0]
                imports.append(
                    {
                        "kind": "import",
                        "module": alias.name,
                        "asname": asname,
                        "level": 0,
                        "explicit_alias": alias.asname is not None,
                    }
                )
            continue
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            level = node.level or 0
            for alias in node.names:
                asname = alias.asname or alias.name
                imports.append(
                    {
                        "kind": "from",
                        "module": module,
                        "name": alias.name,
                        "asname": asname,
                        "level": level,
                    }
                )
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if skip_nested_defs:
                stack.extend(reversed(node.decorator_list))
                stack.extend(reversed(node.args.defaults))
                stack.extend(reversed(node.args.kw_defaults))
                if not (skip_undecorated_func_annotations and not node.decorator_list):
                    if node.returns is not None:
                        stack.append(node.returns)
                    for arg in (
                        *node.args.posonlyargs,
                        *node.args.args,
                        *node.args.kwonlyargs,
                        *([node.args.vararg] if node.args.vararg else []),
                        *([node.args.kwarg] if node.args.kwarg else []),
                    ):
                        if arg.annotation is not None:
                            stack.append(arg.annotation)
                continue
        if isinstance(node, ast.ClassDef) and skip_nested_defs:
            stack.extend(reversed(node.body))
            stack.extend(reversed(node.keywords))
            stack.extend(reversed(node.bases))
            stack.extend(reversed(node.decorator_list))
            continue
        if isinstance(node, ast.Call):
            dyn = _dynamic_import_from_call(node)
            if dyn is not None:
                imports.append(dyn)
        if isinstance(node, ast.Attribute):
            chain = _attr_chain(node)
            if chain is not None:
                attr_refs.add(chain)
                refs.add(chain[0])
                continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            refs.add(node.id)
            continue
        children = list(ast.iter_child_nodes(node))
        stack.extend(reversed(children))


def _assigned_top_names(stmt):
    names = []
    if isinstance(stmt, ast.Assign):
        for target in stmt.targets:
            if isinstance(target, ast.Name):
                names.append(target.id)
    elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        names.append(stmt.target.id)
    return names


def _param_names(func_node, *, is_method=False):
    args = [
        *(arg.arg for arg in func_node.args.posonlyargs),
        *(arg.arg for arg in func_node.args.args),
        *(arg.arg for arg in func_node.args.kwonlyargs),
    ]
    if is_method and args and args[0] in ("self", "cls"):
        args = args[1:]
    return args


def _dedupe_imports(items):
    seen = set()
    result = []
    for item in items:
        key = (
            item["kind"],
            item["module"],
            item.get("name"),
            item.get("asname"),
            item["level"],
            bool(item.get("explicit_alias", False)),
        )
        if key not in seen:
            seen.add(key)
            result.append(item)
    return tuple(result)


def _merge_node_summary(existing: _NodeSummary, incoming: _NodeSummary) -> _NodeSummary:
    """Conservatively union two conditional definitions sharing a name."""
    return _NodeSummary(
        kind=existing.kind if existing.kind != "assign" else incoming.kind,
        refs=tuple(sorted(set(existing.refs) | set(incoming.refs))),
        attr_refs=tuple(sorted(set(existing.attr_refs) | set(incoming.attr_refs))),
        local_imports=_dedupe_imports([*existing.local_imports, *incoming.local_imports]),
        fixture_params=tuple(dict.fromkeys([*existing.fixture_params, *incoming.fixture_params])),
        is_fixture=existing.is_fixture or incoming.is_fixture,
        autouse=existing.autouse or incoming.autouse,
        fixture_name=existing.fixture_name or incoming.fixture_name,
        methods=tuple(dict.fromkeys([*existing.methods, *incoming.methods])),
        has_usefixtures=existing.has_usefixtures or incoming.has_usefixtures,
    )


def _register_def(defs: dict[str, _NodeSummary], name: str, node: _NodeSummary):
    if name in defs:
        defs[name] = _merge_node_summary(defs[name], node)
    else:
        defs[name] = node


def extract_file_summary(
    content: bytes,
    sha256: str,
    *,
    parsed_tree=None,
    node_count: int | None = None,
    max_depth: int | None = None,
    marker_rows: tuple[dict, ...] | None = None,
) -> tuple[_FileSummary, int]:
    """Parse bounded Python bytes into a path-independent definition summary and node count."""
    if len(content) > markers.MAX_SOURCE:
        raise DeclarationError(markers.oversize_message())
    if parsed_tree is None:
        try:
            tree = ast.parse(content)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            raise DeclarationError("cannot parse Python source for dependency graph") from exc
        node_count = 0
        max_depth = 0
        has_telescope_attr = False
        pending = [(tree, 0)]
        while pending:
            node, depth = pending.pop()
            node_count += 1
            if node_count > markers.MAX_NODES:
                raise DeclarationError(
                    f"Python syntax exceeds the static discovery limit of {markers.MAX_NODES:,} AST nodes"
                    " per file"
                )
            if depth > markers.MAX_DEPTH:
                raise DeclarationError(
                    f"Python syntax exceeds the static discovery depth limit of {markers.MAX_DEPTH}"
                )
            if depth > max_depth:
                max_depth = depth
            if isinstance(node, ast.Attribute) and node.attr == "telescope":
                has_telescope_attr = True
            for child in ast.iter_child_nodes(node):
                pending.append((child, depth + 1))
        if marker_rows is None and not has_telescope_attr:
            marker_rows = ()
    else:
        tree = parsed_tree
        assert node_count is not None and max_depth is not None
        if node_count > markers.MAX_NODES:
            raise DeclarationError(
                f"Python syntax exceeds the static discovery limit of {markers.MAX_NODES:,} AST nodes"
                " per file"
            )
        if max_depth > markers.MAX_DEPTH:
            raise DeclarationError(
                f"Python syntax exceeds the static discovery depth limit of {markers.MAX_DEPTH}"
            )

    top_imports = []
    mod_refs = set()
    mod_attr_refs = set()
    all_exports = None
    pytest_plugins = []
    defs: dict[str, _NodeSummary] = {}
    classes: dict[str, tuple[str, ...]] = {}

    has_future_annotations = any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.module == "__future__"
        and stmt.level == 0
        and any(alias.name == "annotations" for alias in stmt.names)
        for stmt in tree.body
    )

    _collect_expr_and_stmts(
        tree.body,
        refs=mod_refs,
        attr_refs=mod_attr_refs,
        imports=top_imports,
        skip_nested_defs=True,
        skip_type_checking=True,
        skip_main_guard=True,
        skip_undecorated_func_annotations=has_future_annotations,
    )

    top_stmts = []
    stmt_stack = list(reversed(tree.body))
    try_types = (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
    match_type = getattr(ast, "Match", None)
    while stmt_stack:
        stmt = stmt_stack.pop()
        if isinstance(stmt, ast.If):
            if _is_type_checking_guard(stmt.test) or _is_main_guard(stmt.test):
                stmt_stack.extend(reversed(stmt.orelse))
            else:
                stmt_stack.extend(reversed(stmt.orelse))
                stmt_stack.extend(reversed(stmt.body))
            continue
        if isinstance(stmt, try_types):
            stmt_stack.extend(reversed(stmt.finalbody))
            stmt_stack.extend(reversed(stmt.orelse))
            for handler in reversed(stmt.handlers):
                stmt_stack.extend(reversed(handler.body))
            stmt_stack.extend(reversed(stmt.body))
            continue
        if match_type is not None and isinstance(stmt, match_type):
            for case in reversed(stmt.cases):
                stmt_stack.extend(reversed(case.body))
            continue
        if isinstance(stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)):
            stmt_stack.extend(reversed(stmt.body))
            if hasattr(stmt, "orelse"):
                stmt_stack.extend(reversed(stmt.orelse))
            continue
        top_stmts.append(stmt)

    def _register_class(cls_stmt: ast.ClassDef, prefix: str = "", parent_usefix=()):
        cls_qname = f"{prefix}.{cls_stmt.name}" if prefix else cls_stmt.name
        cls_refs, cls_attrs, cls_imports = set(), set(), []
        _collect_expr_and_stmts(
            [*cls_stmt.decorator_list, *cls_stmt.bases, *cls_stmt.keywords, *cls_stmt.body],
            refs=cls_refs,
            attr_refs=cls_attrs,
            imports=cls_imports,
            skip_nested_defs=True,
            skip_type_checking=True,
            skip_undecorated_func_annotations=has_future_annotations,
        )
        _, _, _, cls_usefix = _fixture_info(cls_stmt.decorator_list)
        combined_usefix = (*parent_usefix, *cls_usefix)
        methods = list(classes.get(cls_qname, ()))
        for member in cls_stmt.body:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = f"{cls_qname}.{member.name}"
                if qname not in methods:
                    methods.append(qname)
                m_refs, m_attrs, m_imports = set(), set(), []
                _collect_expr_and_stmts(
                    [member],
                    refs=m_refs,
                    attr_refs=m_attrs,
                    imports=m_imports,
                    skip_nested_defs=False,
                    skip_type_checking=True,
                )
                is_fix, autouse, fix_name, m_usefix = _fixture_info(member.decorator_list)
                params = list(_param_names(member, is_method=True))
                params.extend(combined_usefix)
                params.extend(m_usefix)
                _register_def(
                    defs,
                    qname,
                    _NodeSummary(
                        kind="method",
                        refs=tuple(sorted(m_refs)),
                        attr_refs=tuple(sorted(m_attrs)),
                        local_imports=_dedupe_imports(m_imports),
                        fixture_params=tuple(dict.fromkeys(params)),
                        is_fixture=is_fix,
                        autouse=autouse,
                        fixture_name=fix_name or (member.name if is_fix else None),
                        has_usefixtures=bool(combined_usefix or m_usefix),
                    ),
                )
            elif isinstance(member, ast.ClassDef):
                _register_class(member, prefix=cls_qname, parent_usefix=combined_usefix)
        classes[cls_qname] = tuple(methods)
        _register_def(
            defs,
            cls_qname,
            _NodeSummary(
                kind="class",
                refs=tuple(sorted(cls_refs)),
                attr_refs=tuple(sorted(cls_attrs)),
                local_imports=_dedupe_imports(cls_imports),
                fixture_params=tuple(dict.fromkeys(combined_usefix)),
                is_fixture=False,
                autouse=False,
                fixture_name=None,
                methods=tuple(methods),
                has_usefixtures=bool(combined_usefix),
            ),
        )

    mod_usefixtures = []
    for stmt in top_stmts:
        assigned = _assigned_top_names(stmt)
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
            if "__all__" in assigned:
                vals = _literal_strings(stmt.value)
                if vals is not None:
                    all_exports = tuple(vals)
            if "pytest_plugins" in assigned:
                vals = _literal_strings(stmt.value)
                if vals is not None:
                    pytest_plugins.extend(vals)
            if "pytestmark" in assigned:
                for sub in ast.walk(stmt.value):
                    if isinstance(sub, ast.Call) and markers.dotted(sub.func) == (
                        "pytest.mark.usefixtures"
                    ):
                        for arg in sub.args:
                            if isinstance(arg, ast.Constant) and type(arg.value) is str:
                                mod_usefixtures.append(arg.value)
            for name in assigned:
                assign_refs, assign_attrs, assign_imports = set(), set(), []
                _collect_expr_and_stmts(
                    [stmt.value],
                    refs=assign_refs,
                    attr_refs=assign_attrs,
                    imports=assign_imports,
                    skip_nested_defs=False,
                    skip_type_checking=True,
                )
                _register_def(
                    defs,
                    name,
                    _NodeSummary(
                        kind="assign",
                        refs=tuple(sorted(assign_refs)),
                        attr_refs=tuple(sorted(assign_attrs)),
                        local_imports=_dedupe_imports(assign_imports),
                        fixture_params=(),
                        is_fixture=False,
                        autouse=False,
                        fixture_name=None,
                    ),
                )
            continue

        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_refs, fn_attrs, fn_imports = set(), set(), []
            _collect_expr_and_stmts(
                [stmt],
                refs=fn_refs,
                attr_refs=fn_attrs,
                imports=fn_imports,
                skip_nested_defs=False,
                skip_type_checking=True,
            )
            is_fix, autouse, fix_name, usefix = _fixture_info(stmt.decorator_list)
            params = list(_param_names(stmt, is_method=False))
            params.extend(usefix)
            _register_def(
                defs,
                stmt.name,
                _NodeSummary(
                    kind="function",
                    refs=tuple(sorted(fn_refs)),
                    attr_refs=tuple(sorted(fn_attrs)),
                    local_imports=_dedupe_imports(fn_imports),
                    fixture_params=tuple(dict.fromkeys(params)),
                    is_fixture=is_fix,
                    autouse=autouse,
                    fixture_name=fix_name or (stmt.name if is_fix else None),
                    has_usefixtures=bool(usefix),
                ),
            )
            continue

        if isinstance(stmt, ast.ClassDef):
            _register_class(stmt)

    defs[MODULE_NODE] = _NodeSummary(
        kind="module",
        refs=tuple(sorted(mod_refs)),
        attr_refs=tuple(sorted(mod_attr_refs)),
        local_imports=(),
        fixture_params=tuple(dict.fromkeys(mod_usefixtures)),
        is_fixture=False,
        autouse=False,
        fixture_name=None,
        has_usefixtures=bool(mod_usefixtures),
    )

    return (
        _FileSummary(
            sha256=sha256,
            top_imports=_dedupe_imports(top_imports),
            all_exports=all_exports,
            pytest_plugins=tuple(dict.fromkeys(pytest_plugins)),
            defs=defs,
            classes=classes,
            source_bytes=len(content),
            node_count=node_count,
            max_depth=max_depth,
            marker_rows=marker_rows,
        ),
        node_count,
    )


def _summary_to_json(summary: _FileSummary) -> dict:
    return {
        "version": CACHE_VERSION,
        "sha256": summary.sha256,
        "source_bytes": summary.source_bytes,
        "node_count": summary.node_count,
        "max_depth": summary.max_depth,
        "marker_rows": None if summary.marker_rows is None else list(summary.marker_rows),
        "top_imports": list(summary.top_imports),
        "all_exports": None if summary.all_exports is None else list(summary.all_exports),
        "pytest_plugins": list(summary.pytest_plugins),
        "classes": {k: list(v) for k, v in summary.classes.items()},
        "defs": {
            name: {
                "kind": node.kind,
                "refs": list(node.refs),
                "attr_refs": [list(c) for c in node.attr_refs],
                "local_imports": list(node.local_imports),
                "fixture_params": list(node.fixture_params),
                "is_fixture": node.is_fixture,
                "autouse": node.autouse,
                "fixture_name": node.fixture_name,
                "methods": list(node.methods),
                "has_usefixtures": node.has_usefixtures,
            }
            for name, node in summary.defs.items()
        },
    }


def _valid_import_list(items) -> tuple[dict, ...] | None:
    if type(items) is not list:
        return None
    validated = []
    for entry in items:
        if type(entry) is not dict:
            return None
        kind = entry.get("kind")
        if kind not in ("import", "from"):
            return None
        if type(entry.get("module")) is not str or type(entry.get("level")) is not int:
            return None
        asname = entry.get("asname")
        if asname is not None and type(asname) is not str:
            return None
        if kind == "from" and type(entry.get("name")) is not str:
            return None
        if "explicit_alias" in entry and type(entry["explicit_alias"]) is not bool:
            return None
        validated.append(entry)
    return tuple(validated)


def _valid_str_list(items) -> tuple[str, ...] | None:
    if type(items) is not list:
        return None
    if not items:
        return ()
    for item in items:
        if type(item) is not str:
            return None
    return tuple(items)


def _summary_from_json(data: dict, expected_sha: str) -> _FileSummary | None:
    if (
        type(data) is not dict
        or data.get("version") != CACHE_VERSION
        or data.get("sha256") != expected_sha
        or type(data.get("defs")) is not dict
    ):
        return None
    top_imports = _valid_import_list(data.get("top_imports"))
    if top_imports is None:
        return None
    raw_all = data.get("all_exports")
    if raw_all is None:
        all_exports = None
    else:
        all_exports = _valid_str_list(raw_all)
        if all_exports is None:
            return None
    pytest_plugins = _valid_str_list(data.get("pytest_plugins", []))
    if pytest_plugins is None:
        return None
    raw_classes = data.get("classes", {})
    if type(raw_classes) is not dict:
        return None
    classes = {}
    for k, v in raw_classes.items():
        if type(k) is not str:
            return None
        vals = _valid_str_list(v)
        if vals is None:
            return None
        classes[k] = vals
    defs = {}
    for name, row in data["defs"].items():
        if type(name) is not str or type(row) is not dict:
            return None
        if (
            row.get("kind") not in ("module", "function", "class", "method", "assign")
            or type(row.get("is_fixture")) is not bool
            or type(row.get("autouse")) is not bool
            or type(row.get("has_usefixtures")) is not bool
            or (row.get("fixture_name") is not None and type(row.get("fixture_name")) is not str)
        ):
            return None
        refs = _valid_str_list(row.get("refs"))
        fixture_params = _valid_str_list(row.get("fixture_params"))
        methods = _valid_str_list(row.get("methods", []))
        local_imports = _valid_import_list(row.get("local_imports"))
        raw_attrs = row.get("attr_refs")
        if (
            refs is None
            or fixture_params is None
            or methods is None
            or local_imports is None
            or type(raw_attrs) is not list
        ):
            return None
        attr_refs = []
        for chain in raw_attrs:
            c = _valid_str_list(chain)
            if c is None or not c:
                return None
            attr_refs.append(c)
        defs[name] = _NodeSummary(
            kind=row["kind"],
            refs=refs,
            attr_refs=tuple(attr_refs),
            local_imports=local_imports,
            fixture_params=fixture_params,
            is_fixture=row["is_fixture"],
            autouse=row["autouse"],
            fixture_name=row["fixture_name"],
            methods=methods,
            has_usefixtures=row["has_usefixtures"],
        )
    source_bytes = data.get("source_bytes")
    node_count = data.get("node_count")
    max_depth = data.get("max_depth")
    if (
        type(source_bytes) is not int
        or source_bytes < 0
        or source_bytes > markers.MAX_SOURCE
        or type(node_count) is not int
        or node_count < 1
        or node_count > markers.MAX_NODES
        or type(max_depth) is not int
        or max_depth < 0
        or max_depth > markers.MAX_DEPTH
    ):
        return None
    raw_markers = data.get("marker_rows")
    if raw_markers is None:
        marker_rows = None
    else:
        marker_rows = markers.valid_rows(raw_markers)
        if marker_rows is None:
            return None
    if MODULE_NODE not in defs:
        return None
    return _FileSummary(
        sha256=expected_sha,
        top_imports=top_imports,
        all_exports=all_exports,
        pytest_plugins=pytest_plugins,
        defs=defs,
        classes=classes,
        source_bytes=source_bytes,
        node_count=node_count,
        max_depth=max_depth,
        marker_rows=marker_rows,
    )


def _default_python_roots(root: Path, suites, excluded: set[str]) -> tuple[str, ...]:
    roots: list[str] = []

    def add(candidate: str):
        norm = "." if candidate in ("", ".") else relative(candidate)
        if norm != ".":
            if excluded_namespace(root, norm, excluded) or _has_symlink_component(root, norm):
                return
            target = root / norm
            if not target.is_dir():
                return
            try:
                if not target.resolve().is_relative_to(root):
                    return
            except OSError:
                return
        if norm not in roots:
            roots.append(norm)

    for suite in suites:
        ini = suite.ini_options or {}
        pypath = ini.get("pythonpath", [])
        if isinstance(pypath, str):
            pypath = pypath.split()
        if isinstance(pypath, list):
            for entry in pypath:
                if type(entry) is str and entry:
                    joined = (
                        entry if suite.root == "." else PurePosixPath(suite.root, entry).as_posix()
                    )
                    try:
                        add(joined)
                    except DeclarationError:
                        pass
        if suite.root != ".":
            add(suite.root)
    if (root / "src").is_dir():
        add("src")
    add(".")
    return tuple(roots)


def validate_cache_dir_setting(value, label: str, *, allow_pathlike: bool = False) -> str:
    """Validate a configured or supplied dependency-graph cache directory path string."""
    if isinstance(value, bool) or not isinstance(
        value, (str, os.PathLike) if allow_pathlike else str
    ):
        raise DeclarationError(f"{label} requires a nonempty path string")
    text = os.fspath(value)
    if not isinstance(text, str) or not text.strip():
        raise DeclarationError(f"{label} requires a nonempty path string")
    try:
        encoded = text.encode("utf-8")
    except UnicodeError as exc:
        raise DeclarationError(f"{label} requires valid UTF-8") from exc
    if len(encoded) > 4096 or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise DeclarationError(f"{label} exceeds 4096 bytes or contains control characters")
    return text


def parse_config(
    root: Path,
    raw_spec,
    *,
    bundles,
    distributions,
    tool_definitions,
    suites,
    excluded: set[str],
) -> DepGraphConfig | None:
    """Validate [tool.pytest_telescope.dependency_graph] (enabled by default)."""
    spec = mapping(
        {} if raw_spec is None else raw_spec,
        "dependency_graph",
        {
            "enabled",
            "default_scoped",
            "python_roots",
            "include_conftest",
            "cache",
            "cache_dir",
            "edges",
            "overrides",
        },
    )
    cfg_cache_dir = None
    if "cache_dir" in spec:
        cfg_cache_dir = validate_cache_dir_setting(spec["cache_dir"], "dependency_graph.cache_dir")
    enabled = spec.get("enabled", True)
    if type(enabled) is not bool:
        raise DeclarationError("dependency_graph.enabled must be a boolean")
    if not enabled:
        return None

    default_scoped = spec.get("default_scoped", True)
    if type(default_scoped) is not bool:
        raise DeclarationError("dependency_graph.default_scoped must be a boolean")
    include_conftest = spec.get("include_conftest", True)
    if type(include_conftest) is not bool:
        raise DeclarationError("dependency_graph.include_conftest must be a boolean")
    cache = spec.get("cache", True)
    if type(cache) is not bool:
        raise DeclarationError("dependency_graph.cache must be a boolean")

    if "python_roots" in spec:
        raw_roots = sequence(spec["python_roots"], "dependency_graph.python_roots")
        if len(raw_roots) > MAX_PYTHON_ROOTS:
            raise DeclarationError(
                f"dependency_graph.python_roots allows at most {MAX_PYTHON_ROOTS} entries"
            )
        python_roots = []
        for entry in raw_roots:
            norm = "." if entry == "." else relative(entry)
            target = root if norm == "." else root / norm
            if norm != ".":
                if excluded_namespace(root, norm, excluded):
                    raise DeclarationError(
                        f"dependency_graph.python_roots cannot expose excluded namespaces: {entry}"
                    )
                if _has_symlink_component(root, norm):
                    raise DeclarationError(
                        f"dependency_graph.python_roots cannot contain symlinks: {entry}"
                    )
            if not target.is_dir() or not target.resolve().is_relative_to(root):
                raise DeclarationError(
                    f"dependency_graph.python_roots requires existing project directories: {entry}"
                )
            if norm not in python_roots:
                python_roots.append(norm)
        python_roots_tuple = tuple(python_roots)
    else:
        python_roots_tuple = _default_python_roots(root, suites, excluded)

    def _validate_edge_target(tgt: str, label: str):
        if "::" in tgt:
            f_part, _ = parse_node_ref(tgt, label)
            if excluded_namespace(root, f_part, excluded):
                raise DeclarationError(f"{label} cannot expose excluded namespaces: {tgt}")
        else:
            norm = relative(tgt)
            if excluded_namespace(root, norm, excluded):
                raise DeclarationError(f"{label} cannot expose excluded namespaces: {tgt}")

    raw_edges = mapping(spec.get("edges", {}), "dependency_graph.edges")
    if len(raw_edges) > MAX_EDGES:
        raise DeclarationError(f"dependency_graph.edges allows at most {MAX_EDGES} entries")
    edges: dict[tuple[str, str], tuple[str, ...]] = {}
    for src_text, targets in raw_edges.items():
        node_key = parse_node_ref(src_text, "dependency_graph.edges key")
        if excluded_namespace(root, node_key[0], excluded):
            raise DeclarationError(
                f"dependency_graph.edges key cannot expose excluded namespaces: {src_text}"
            )
        target_list = sequence(targets, f"dependency_graph.edges[{src_text}]")
        if len(target_list) > MAX_EDGE_TARGETS:
            raise DeclarationError(
                f"dependency_graph.edges[{src_text}] exceeds {MAX_EDGE_TARGETS} targets"
            )
        for tgt in target_list:
            _validate_edge_target(tgt, f"dependency_graph.edges[{src_text}]")
        edges[node_key] = tuple(target_list)

    raw_overrides = mapping(spec.get("overrides", {}), "dependency_graph.overrides")
    if len(raw_overrides) > MAX_OVERRIDES:
        raise DeclarationError(f"dependency_graph.overrides allows at most {MAX_OVERRIDES} entries")
    overrides: dict[tuple[str, str | None], OverrideSpec] = {}
    for target_text, raw_item in raw_overrides.items():
        file_part, def_part = parse_node_ref(
            target_text,
            "dependency_graph.overrides key",
            allow_file_only=True,
            allow_module=False,
        )
        if excluded_namespace(root, file_part, excluded):
            raise DeclarationError(
                f"dependency_graph.overrides key cannot expose excluded namespaces: {target_text}"
            )
        item = mapping(
            raw_item,
            f"dependency_graph.overrides[{target_text}]",
            {
                "telescoped",
                "discover",
                "inputs",
                "edges",
                "bundles",
                "distributions",
                "env",
                "tools",
                "absent",
                "cache",
            },
        )
        telescoped = item.get("telescoped")
        if telescoped is not None and type(telescoped) is not bool:
            raise DeclarationError("dependency_graph override telescoped must be a boolean")
        discover = item.get("discover")
        if discover is not None and type(discover) is not bool:
            raise DeclarationError("dependency_graph override discover must be a boolean")
        item_cache = item.get("cache")
        if item_cache is not None and type(item_cache) is not bool:
            raise DeclarationError("dependency_graph override cache must be a boolean")

        ov_inputs = tuple(
            sequence(item.get("inputs", []), f"dependency_graph.overrides[{target_text}].inputs")
        )
        ov_edges = tuple(
            sequence(item.get("edges", []), f"dependency_graph.overrides[{target_text}].edges")
        )
        for tgt in ov_edges:
            _validate_edge_target(tgt, f"dependency_graph.overrides[{target_text}].edges")
        ov_bundles = tuple(
            sequence(item.get("bundles", []), f"dependency_graph.overrides[{target_text}].bundles")
        )
        for name in ov_bundles:
            if name not in bundles:
                raise DeclarationError("unknown dependency bundle")
        ov_dists = tuple(
            sequence(
                item.get("distributions", []),
                f"dependency_graph.overrides[{target_text}].distributions",
            )
        )
        if set(ov_dists) - set(distributions):
            raise DeclarationError("unknown local distribution")
        ov_tools = tuple(
            sequence(item.get("tools", []), f"dependency_graph.overrides[{target_text}].tools")
        )
        if set(ov_tools) - set(tool_definitions):
            raise DeclarationError("unknown frozen tool")
        ov_env = tuple(environment_names(item.get("env", [])))
        ov_absent = tuple(
            sequence(item.get("absent", []), f"dependency_graph.overrides[{target_text}].absent")
        )

        if telescoped is False and any(
            (ov_inputs, ov_edges, ov_bundles, ov_dists, ov_tools, ov_env, ov_absent)
        ):
            raise DeclarationError(
                "dependency_graph override with telescoped = false cannot also declare scope fields"
            )

        overrides[(file_part, def_part)] = OverrideSpec(
            target=target_text,
            telescoped=telescoped,
            discover=discover,
            inputs=ov_inputs,
            edges=ov_edges,
            bundles=ov_bundles,
            distributions=ov_dists,
            env=ov_env,
            tools=ov_tools,
            absent=ov_absent,
            cache=item_cache,
        )

    python_functions: list[str] = ["test_*"]
    for suite in suites:
        ini = suite.ini_options or {}
        pyfuncs = ini.get("python_functions", [])
        if isinstance(pyfuncs, str):
            pyfuncs = pyfuncs.split()
        if isinstance(pyfuncs, list):
            for pat in pyfuncs:
                if type(pat) is str and pat and pat not in python_functions:
                    python_functions.append(pat)

    return DepGraphConfig(
        enabled=True,
        default_scoped=default_scoped,
        python_roots=python_roots_tuple,
        include_conftest=include_conftest,
        cache=cache,
        edges=edges,
        overrides=overrides,
        python_functions=tuple(python_functions),
        cache_dir=cfg_cache_dir,
    )


def resolve_dep_graph_cache_path(
    root: Path,
    *,
    cache_dir: Path | None,
    config_cache_dir: str | None,
    dep_graph_cache_dir,
) -> tuple[Path | None, list[str]]:
    """Resolve effective dependency-graph cache dir and any in-project excluded paths."""
    if dep_graph_cache_dir is not None:
        text = validate_cache_dir_setting(
            dep_graph_cache_dir, "dep_graph_cache_dir", allow_pathlike=True
        )
        raw_path = Path(text)
        abs_raw = Path(os.path.abspath(raw_path))
        resolved = raw_path.resolve()
    elif config_cache_dir is not None:
        text = validate_cache_dir_setting(config_cache_dir, "dependency_graph.cache_dir")
        raw_path = Path(text) if os.path.isabs(text) else root / text
        abs_raw = Path(os.path.abspath(raw_path))
        resolved = raw_path.resolve()
    elif cache_dir is not None:
        resolved = Path(cache_dir).resolve() / "dep_graph"
        abs_raw = resolved
    else:
        return None, []

    if resolved == root or abs_raw == root:
        raise DeclarationError("dependency graph cache directory cannot be the project root")
    extra_excluded: list[str] = []
    for candidate in (abs_raw, resolved):
        if candidate.is_relative_to(root):
            rel = candidate.relative_to(root).as_posix()
            if rel and rel not in extra_excluded:
                extra_excluded.append(rel)
    return resolved, extra_excluded


class DependencyGraph:
    """Lazy, content-addressed module-level definition dependency graph."""

    def __init__(
        self,
        root: Path,
        config: DepGraphConfig,
        *,
        cache_dir: Path | None = None,
        dep_graph_cache_dir: Path | None = None,
        excluded: set[str],
        budget: list[int],
        max_visits: int,
        expanded_fn,
        bundles: dict,
        distributions: dict,
        use_cache: bool = True,
    ):
        self.root = root
        self.config = config
        resolved_dir = (
            dep_graph_cache_dir
            if dep_graph_cache_dir is not None
            else (cache_dir / "dep_graph" if cache_dir is not None else None)
        )
        self.cache_dir = (
            resolved_dir if (resolved_dir is not None and config.cache and use_cache) else None
        )
        self.excluded = excluded
        self.budget = budget
        self.max_visits = max_visits
        self._expanded = expanded_fn
        self._bundles = bundles
        self._distributions = distributions
        self._summaries: dict[str, _FileSummary] = {}
        self._pending_cache_writes: dict[str, _FileSummary] = {}
        self._excluded_memo: dict[str, tuple[bool, bool]] = {}
        self._symlink_cache: dict[str, tuple[str, ...] | None] = {}
        self._module_cache: dict[tuple[str, str | None], str | None] = {}
        self._package_init_cache: dict[str, tuple[str, ...]] = {}
        self._package_of_cache: dict[str, str] = {}
        self._file_to_module: dict[str, tuple[str, bool] | None] = {}
        self._symbol_cache: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {}
        self._top_imports_cache: dict[
            str,
            tuple[
                tuple[tuple[str, str], ...], dict[str, tuple[tuple[str, str], ...]], dict[str, str]
            ],
        ] = {}
        self._conftest_dir_cache: dict[str, tuple[str, ...]] = {}
        self._fixture_index_cache: dict[
            str,
            tuple[dict[str, list[tuple[str, str]]], tuple[tuple[str, str], ...], tuple[str, ...]],
        ] = {}
        self._static_neighbors_cache: dict[
            tuple[str, str], tuple[tuple[tuple[str, str], ...], tuple[str, ...]]
        ] = {}
        self._static_closure_cache: dict[tuple[str, str], _StaticClosure | None] = {}
        self._file_union_cache: dict[str, ResolvedScope] = {}
        self._item_scope_cache: dict[tuple[str, tuple[str, ...]], ResolvedScope] = {}
        self._test_entry_cache: dict[str, frozenset[tuple[str, str]]] = {}
        self._python_root_prefixes = tuple("" if r == "." else r + "/" for r in config.python_roots)
        self._python_root_parts = tuple(
            () if r == "." else tuple(r.split("/")) for r in config.python_roots
        )
        self._owner_maps: dict[str, dict[str, str]] = {}
        self._file_defs_cache: dict[str, tuple[str, ...]] = {}
        self._override_by_owner: dict[str, dict[str, tuple[int, OverrideSpec]]] = {}
        self._closure_cache: dict[tuple, tuple[tuple[str, ...], dict]] = {}
        self._raw_closure_cache: dict[tuple, tuple[tuple[str, ...], tuple[str, ...]]] = {}
        self._total_source = 0
        self._total_nodes = 0
        self._counted_targets: set[str] = set()
        self.cache_hits = 0
        self.cache_misses = 0
        self.snapshot_hit = False
        self.tree_digest: str | None = None
        self.config_digest = compute_config_digest(config, CACHE_VERSION)
        self._loaded_from_snapshot = False
        self._snapshot_dirty = False
        self._scanned_regular: dict[str, str] = {}
        self._scanned_links: dict[str, str] = {}
        self._absent_probes: set[str] = set()
        self._covered_files: set[str] = set()
        self._verified_regular: dict[str, tuple[str, int, bytes | None]] = {}
        self._preloaded_by_sha: dict[str, _FileSummary] = {}
        self._file_meta_cache: dict[str, list] = {}
        self._ordinary_meta: dict[str, list] = {}
        self._parsed_cache: dict[str, tuple[object, int, int, tuple[dict, ...]]] = {}
        self._dir_listings: dict[str, list[str] | None] = {}
        self._dir_entry_sets: dict[str, frozenset[str] | None] = {}
        self._disk_reader = VerifiedDiskReader(self.root, self.excluded, self._excluded_memo)
        self._summary_store = SummaryStore(self.cache_dir) if self.cache_dir is not None else None
        self._snapshot_store = SnapshotStore(self.cache_dir) if self.cache_dir is not None else None
        for (ov_file, ov_def), ov in config.overrides.items():
            if ov_def is not None:
                parts = ov_def.split(".")
                self._override_by_owner.setdefault(ov_file, {})[owner_identity(ov_file, parts)] = (
                    len(parts),
                    ov,
                )

    def set_scope_metadata(self, bundles: dict, distributions: dict) -> None:
        self._bundles = bundles
        self._distributions = distributions

    def close_readers(self) -> None:
        self._disk_reader.close()
        if self._summary_store is not None:
            self._summary_store.close_reader()

    def _safe_symlink_chain(self, filename: str) -> tuple[str, ...] | None:
        if filename in self._symlink_cache:
            return self._symlink_cache[filename]
        details = _follow_safe_symlink_details(
            self.root, filename, self.excluded, self._excluded_memo
        )
        if details is None:
            self._symlink_cache[filename] = None
            self._absent_probes.add(filename)
            return None
        chain, link_pairs = details
        result = tuple(chain)
        for link_rel, link_text in link_pairs:
            self._scanned_links[link_rel] = link_text
        self._symlink_cache[filename] = result
        return result

    def _get_dir_entries(self, dir_rel: str) -> frozenset[str] | None:
        if dir_rel in self._dir_entry_sets:
            return self._dir_entry_sets[dir_rel]
        entries = self._disk_reader.list_dir_entries(dir_rel)
        self._dir_listings[dir_rel] = entries
        entry_set = None if entries is None else frozenset(entries)
        self._dir_entry_sets[dir_rel] = entry_set
        return entry_set

    def _safe_absent_check(self, rel: str) -> bool:
        if not self._disk_reader.lexists(rel):
            return True
        return (
            _follow_safe_symlink_details(self.root, rel, self.excluded, self._excluded_memo) is None
        )

    def _verify_manifest_on_disk(
        self,
        manifest_obj: dict,
        disk_reg_checked: dict,
        disk_lnk_checked: dict,
        disk_abs_checked: dict,
        disk_dir_checked: dict,
    ) -> bool:
        root_listings = manifest_obj["root_listings"]
        recorded_roots = {item[0] for item in root_listings}
        if not set(self.config.python_roots).issubset(recorded_roots):
            return False
        for root_rel, expected_entries in root_listings:
            if root_rel in disk_dir_checked:
                actual_entries = disk_dir_checked[root_rel]
            else:
                actual_entries = self._disk_reader.list_dir_entries(root_rel)
                disk_dir_checked[root_rel] = actual_entries
            if actual_entries != expected_entries:
                return False
        for item in manifest_obj["scanned_files"]:
            rel, sha, link = item
            if excluded_namespace(self.root, rel, self.excluded, self._excluded_memo):
                return False
            if link is None:
                if rel in disk_reg_checked:
                    cached = disk_reg_checked[rel]
                else:
                    res = self._disk_reader.read_regular(
                        rel, markers.MAX_SOURCE, oversize_msg=markers.oversize_message()
                    )
                    cached = None if res is None else (res[1], len(res[0]), res[0])
                    disk_reg_checked[rel] = cached
                if cached is None or cached[0] != sha:
                    return False
            else:
                if rel in disk_lnk_checked:
                    actual_link = disk_lnk_checked[rel]
                else:
                    actual_link = self._disk_reader.read_link(rel)
                    disk_lnk_checked[rel] = actual_link
                if actual_link != link:
                    return False
        for rel in manifest_obj["absent_probes"]:
            if rel in disk_abs_checked:
                is_absent = disk_abs_checked[rel]
            else:
                is_absent = self._safe_absent_check(rel)
                disk_abs_checked[rel] = is_absent
            if not is_absent:
                return False
        return True

    def _restore_snapshot(
        self,
        manifest_obj: dict,
        graph_obj: dict,
        disk_reg_checked: dict,
        disk_lnk_checked: dict,
    ) -> bool:
        scanned_regular: dict[str, str] = {}
        scanned_links: dict[str, str] = {}
        for rel, sha, link in manifest_obj["scanned_files"]:
            if link is None:
                scanned_regular[rel] = sha
            else:
                scanned_links[rel] = link
        scanned_paths_set = set(scanned_regular) | set(scanned_links)
        if set(scanned_regular) & set(scanned_links):
            return False

        raw_meta = graph_obj.get("file_meta")
        if type(raw_meta) is not dict:
            return False
        file_meta: dict[str, list] = {}
        for fname, entry in raw_meta.items():
            if (
                not canonical_path(fname)
                or type(entry) is not list
                or len(entry) != 5
                or not is_digest(entry[0])
            ):
                return False
            sb, nc, md, raw_rows = entry[1], entry[2], entry[3], entry[4]
            if (
                type(sb) is not int
                or type(nc) is not int
                or type(md) is not int
                or sb < 0
                or nc <= 0
                or md < 0
                or (raw_rows is not None and type(raw_rows) is not list)
            ):
                return False
            file_meta[fname] = entry

        raw_chains = graph_obj.get("symlink_chains")
        if type(raw_chains) is not list:
            return False
        symlink_cache: dict[str, tuple[str, ...] | None] = {
            p: None for p in manifest_obj["absent_probes"]
        }
        for entry in raw_chains:
            if type(entry) is not list or len(entry) != 2:
                return False
            rel, chain = entry
            if (
                not canonical_path(rel)
                or type(chain) is not list
                or not chain
                or any(not canonical_path(c) or c not in scanned_paths_set for c in chain)
                or chain[-1] not in scanned_regular
            ):
                return False
            symlink_cache[rel] = tuple(chain)

        # Ensure every loaded file entry's target matches scanned_regular and disk bytes.
        for fname, entry in file_meta.items():
            chain = symlink_cache.get(fname)
            if chain is None or scanned_regular.get(chain[-1]) != entry[0]:
                return False

        raw_ftm = graph_obj.get("file_to_module")
        raw_pkg_of = graph_obj.get("package_of")
        raw_pkg_init = graph_obj.get("package_inits")
        raw_mods = graph_obj.get("modules")
        raw_conftests = graph_obj.get("conftest_dirs")
        raw_syms = graph_obj.get("symbol_resolutions")
        raw_top = graph_obj.get("top_imports")
        raw_fx = graph_obj.get("fixture_indices")
        raw_entries = graph_obj.get("test_entries")
        raw_owners = graph_obj.get("owner_maps")
        raw_neighbors = graph_obj.get("static_neighbors")
        raw_pool = graph_obj.get("closure_pool")
        raw_sc = graph_obj.get("static_closures")
        raw_rc = graph_obj.get("raw_closures")
        if any(
            type(x) is not expected
            for x, expected in (
                (raw_ftm, dict),
                (raw_pkg_of, dict),
                (raw_pkg_init, dict),
                (raw_mods, list),
                (raw_conftests, dict),
                (raw_syms, list),
                (raw_top, dict),
                (raw_fx, dict),
                (raw_entries, dict),
                (raw_owners, dict),
                (raw_neighbors, list),
                (raw_pool, list),
                (raw_sc, list),
                (raw_rc, list),
            )
        ):
            return False

        def _valid_pair_list(val) -> tuple[tuple[str, str], ...] | None:
            if type(val) is not list:
                return None
            out = []
            for item in val:
                if (
                    type(item) is not list
                    or len(item) != 2
                    or type(item[0]) is not str
                    or type(item[1]) is not str
                ):
                    return None
                out.append((item[0], item[1]))
            return tuple(out)

        file_to_module: dict[str, tuple[str, bool] | None] = {}
        for k, v in raw_ftm.items():
            if type(k) is not str:
                return False
            if v is None:
                file_to_module[k] = None
            elif type(v) is list and len(v) == 2 and type(v[0]) is str and type(v[1]) is bool:
                file_to_module[k] = (v[0], v[1])
            else:
                return False

        package_of: dict[str, str] = {}
        for k, v in raw_pkg_of.items():
            if type(k) is not str or type(v) is not str:
                return False
            package_of[k] = v

        package_inits: dict[str, tuple[str, ...]] = {}
        for k, v in raw_pkg_init.items():
            if type(k) is not str:
                return False
            sv = _valid_str_list(v)
            if sv is None:
                return False
            package_inits[k] = sv

        module_cache: dict[tuple[str, str | None], str | None] = {}
        for entry in raw_mods:
            if type(entry) is not list or len(entry) != 3:
                return False
            mn, imp_d, fnd = entry
            if (
                type(mn) is not str
                or (imp_d is not None and type(imp_d) is not str)
                or (fnd is not None and type(fnd) is not str)
            ):
                return False
            module_cache[(mn, imp_d)] = fnd

        conftest_dirs: dict[str, tuple[str, ...]] = {}
        for k, v in raw_conftests.items():
            if type(k) is not str:
                return False
            sv = _valid_str_list(v)
            if sv is None:
                return False
            conftest_dirs[k] = sv

        symbol_cache: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {}
        for entry in raw_syms:
            if type(entry) is not list or len(entry) != 3:
                return False
            tf, sym, pairs = entry
            if type(tf) is not str or type(sym) is not str:
                return False
            pl = _valid_pair_list(pairs)
            if pl is None:
                return False
            symbol_cache[(tf, sym)] = pl

        top_imports_cache = {}
        for k, v in raw_top.items():
            if type(k) is not str or type(v) is not list or len(v) != 3:
                return False
            edges_p = _valid_pair_list(v[0])
            if edges_p is None or type(v[1]) is not dict or type(v[2]) is not dict:
                return False
            syms_out = {}
            for sk, sv in v[1].items():
                if type(sk) is not str:
                    return False
                spl = _valid_pair_list(sv)
                if spl is None:
                    return False
                syms_out[sk] = spl
            mods_out = {}
            for mk, mv in v[2].items():
                if type(mk) is not str or type(mv) is not str:
                    return False
                mods_out[mk] = mv
            top_imports_cache[k] = (edges_p, syms_out, mods_out)

        fixture_index_cache = {}
        for k, v in raw_fx.items():
            if type(k) is not str or type(v) is not list or len(v) != 3:
                return False
            by_name_raw, auto_raw, supp_raw = v
            if type(by_name_raw) is not dict:
                return False
            by_name = {}
            for fk, fv in by_name_raw.items():
                if type(fk) is not str:
                    return False
                fpl = _valid_pair_list(fv)
                if fpl is None:
                    return False
                by_name[fk] = list(fpl)
            auto_pl = _valid_pair_list(auto_raw)
            supp_sl = _valid_str_list(supp_raw)
            if auto_pl is None or supp_sl is None:
                return False
            fixture_index_cache[k] = (by_name, auto_pl, supp_sl)

        test_entry_cache: dict[str, frozenset[tuple[str, str]]] = {}
        for k, v in raw_entries.items():
            if type(k) is not str:
                return False
            pl = _valid_pair_list(v)
            if pl is None:
                return False
            test_entry_cache[k] = frozenset(pl)

        owner_maps: dict[str, dict[str, str]] = {}
        for k, v in raw_owners.items():
            if type(k) is not str or type(v) is not dict:
                return False
            omap = {}
            for dk, dv in v.items():
                if type(dk) is not str or type(dv) is not str:
                    return False
                omap[dk] = dv
            owner_maps[k] = omap

        raw_file_defs = graph_obj.get("file_defs", {})
        if type(raw_file_defs) is not dict:
            return False
        file_defs_cache: dict[str, tuple[str, ...]] = {}
        for k, v in raw_file_defs.items():
            if not canonical_path(k):
                return False
            dl = _valid_str_list(v)
            if dl is None:
                return False
            file_defs_cache[k] = dl

        static_neighbors_cache = {}
        for entry in raw_neighbors:
            if type(entry) is not list or len(entry) != 4:
                return False
            nf, nd, npy, nraw = entry
            if type(nf) is not str or type(nd) is not str:
                return False
            pl = _valid_pair_list(npy)
            sl = _valid_str_list(nraw)
            if pl is None or sl is None:
                return False
            static_neighbors_cache[(nf, nd)] = (pl, sl)

        pool_static: list[_StaticClosure] = []
        pool_raw: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        for entry in raw_pool:
            if type(entry) is not list or len(entry) != 2:
                return False
            f_sl = _valid_str_list(entry[0])
            r_sl = _valid_str_list(entry[1])
            if (
                f_sl is None
                or r_sl is None
                or any(not canonical_path(p) for p in f_sl)
                or any(f_sl[i] >= f_sl[i + 1] for i in range(len(f_sl) - 1))
                or any(not s for s in r_sl)
            ):
                return False
            pool_static.append(_StaticClosure(frozenset(f_sl), frozenset(r_sl)))
            pool_raw.append((f_sl, r_sl))

        static_closure_cache: dict[tuple[str, str], _StaticClosure | None] = {}
        for entry in raw_sc:
            if type(entry) is not list or len(entry) != 3:
                return False
            sf, sd, cid = entry
            if type(sf) is not str or type(sd) is not str or type(cid) is not int:
                return False
            if cid == -1:
                static_closure_cache[(sf, sd)] = None
            elif 0 <= cid < len(pool_static):
                static_closure_cache[(sf, sd)] = pool_static[cid]
            else:
                return False

        raw_closure_cache = {}
        for entry in raw_rc:
            if type(entry) is not list or len(entry) != 4:
                return False
            tf, sdefs_raw, ee_raw, cid = entry
            sdefs = _valid_str_list(sdefs_raw)
            if (
                type(tf) is not str
                or sdefs is None
                or type(ee_raw) is not list
                or type(cid) is not int
                or not 0 <= cid < len(pool_raw)
            ):
                return False
            ee_items = []
            for pair in ee_raw:
                if (
                    type(pair) is not list
                    or len(pair) != 2
                    or type(pair[0]) is not list
                    or len(pair[0]) != 2
                    or type(pair[0][0]) is not str
                    or type(pair[0][1]) is not str
                ):
                    return False
                tsl = _valid_str_list(pair[1])
                if tsl is None:
                    return False
                ee_items.append(((pair[0][0], pair[0][1]), tsl))
            raw_closure_cache[(tf, sdefs, tuple(ee_items))] = pool_raw[cid]

        # Enforce verified byte sizes and runtime source/node bounds on restored files.
        total_source = 0
        total_nodes = 0
        counted_targets: set[str] = set()
        for fname, entry in file_meta.items():
            target = symlink_cache[fname][-1]
            reg_info = disk_reg_checked.get(target)
            sb, nc, md = entry[1], entry[2], entry[3]
            if reg_info is not None and reg_info[1] != sb:
                return False
            if target not in counted_targets:
                counted_targets.add(target)
                total_source += sb
                total_nodes += nc
                if (
                    sb > markers.MAX_SOURCE
                    or nc > markers.MAX_NODES
                    or md > markers.MAX_DEPTH
                    or total_source > markers.MAX_TOTAL_SOURCE
                    or total_nodes > markers.MAX_TOTAL_NODES
                ):
                    return False

        # Commit validated state atomically.
        dir_listings: dict[str, list[str] | None] = {}
        dir_entry_sets: dict[str, frozenset[str] | None] = {}
        for root_rel, entries in manifest_obj["root_listings"]:
            dir_listings[root_rel] = None if entries is None else list(entries)
            dir_entry_sets[root_rel] = None if entries is None else frozenset(entries)
        self._dir_listings = dir_listings
        self._dir_entry_sets = dir_entry_sets
        self._scanned_regular = scanned_regular
        self._scanned_links = scanned_links
        self._absent_probes = set(manifest_obj["absent_probes"])
        self._covered_files = set(manifest_obj["covered_files"])
        self._summaries = {}
        self._file_meta_cache = file_meta
        self._symlink_cache = symlink_cache
        self._file_to_module = file_to_module
        self._package_of_cache = package_of
        self._package_init_cache = package_inits
        self._module_cache = module_cache
        self._conftest_dir_cache = conftest_dirs
        self._symbol_cache = symbol_cache
        self._top_imports_cache = top_imports_cache
        self._fixture_index_cache = fixture_index_cache
        self._test_entry_cache = test_entry_cache
        self._owner_maps = owner_maps
        self._file_defs_cache = file_defs_cache
        self._static_neighbors_cache = static_neighbors_cache
        self._static_closure_cache = static_closure_cache
        self._raw_closure_cache = raw_closure_cache
        self._total_source = total_source
        self._total_nodes = total_nodes
        self._counted_targets = counted_targets
        self.cache_hits += len(file_meta)
        for rel in scanned_regular:
            cached = disk_reg_checked.get(rel)
            if cached is not None:
                self._verified_regular[rel] = (cached[0], cached[1], None)
        return True

    def preload_cache(self, inventory: list[str] | set[str]) -> None:
        """Attempt lock-free snapshot reuse, or batch-preload unchanged AST summaries."""
        if self._snapshot_store is None or self._summary_store is None:
            return
        heads = self._snapshot_store.read_heads(self.config_digest)
        if not heads:
            return
        inv_set = set(inventory)
        disk_reg_checked: dict[str, tuple[str, int, bytes | None] | None] = {}
        disk_lnk_checked: dict[str, str | None] = {}
        disk_abs_checked: dict[str, bool] = {}
        disk_dir_checked: dict[str, list[str] | None] = {}
        first_candidate_shas: list[str] = []
        best_partial = None

        for cand_td in heads:
            res = self._snapshot_store.read_snapshot_manifest(cand_td, self.config_digest)
            if res is None:
                continue
            manifest_obj, graph_token = res
            if not first_candidate_shas:
                first_candidate_shas = [
                    item[1] for item in manifest_obj["scanned_files"] if item[2] is None
                ]
            if not self._verify_manifest_on_disk(
                manifest_obj,
                disk_reg_checked,
                disk_lnk_checked,
                disk_abs_checked,
                disk_dir_checked,
            ):
                continue
            graph_obj = SnapshotStore.decode_graph(graph_token)
            if graph_obj is None:
                continue
            covered_set = set(manifest_obj["covered_files"])
            if inv_set <= covered_set:
                if self._restore_snapshot(
                    manifest_obj, graph_obj, disk_reg_checked, disk_lnk_checked
                ):
                    self.snapshot_hit = True
                    self.tree_digest = cand_td
                    self._loaded_from_snapshot = True
                    self._snapshot_dirty = False
                    return
            elif best_partial is None or (
                len(covered_set),
                len(manifest_obj["scanned_files"]),
            ) > (
                len(best_partial[0]["covered_files"]),
                len(best_partial[0]["scanned_files"]),
            ):
                best_partial = (manifest_obj, graph_obj, cand_td)

        if best_partial is not None:
            manifest_obj, graph_obj, _ = best_partial
            if self._restore_snapshot(manifest_obj, graph_obj, disk_reg_checked, disk_lnk_checked):
                self.snapshot_hit = False
                self._loaded_from_snapshot = True
                self._snapshot_dirty = True
                return

        # Snapshot missed: preserve already-verified directory listings and hashes
        # (without keeping large buffers) and batch-load unchanged AST summaries in one SQLite query.
        for dir_rel, entries in disk_dir_checked.items():
            self._dir_listings[dir_rel] = None if entries is None else list(entries)
            self._dir_entry_sets[dir_rel] = None if entries is None else frozenset(entries)
        for rel, val in disk_reg_checked.items():
            if val is not None:
                self._verified_regular[rel] = (val[0], val[1], None)
        batch_shas = set(first_candidate_shas)
        for val in disk_reg_checked.values():
            if val is not None:
                batch_shas.add(val[0])
        if batch_shas:
            self._preloaded_by_sha = self._summary_store.load_batch(
                batch_shas, CACHE_VERSION, _summary_from_json
            )

    def cached_marker_scan(
        self, filename: str
    ) -> tuple[str, int, int, int, tuple[dict, ...]] | None:
        """Return verified cached marker scan metadata if already read on disk this run."""
        if filename not in self._verified_regular:
            return None
        sha, byte_size, _ = self._verified_regular[filename]
        summ = self._summaries.get(filename)
        if summ is not None:
            if summ.marker_rows is None or summ.sha256 != sha:
                return None
            return (sha, byte_size, summ.node_count, summ.max_depth, summ.marker_rows)
        meta = self._file_meta_cache.get(filename)
        if meta is None or meta[0] != sha or meta[4] is None:
            return None
        raw_rows = meta[4]
        rows = () if raw_rows == [] else markers.valid_rows(raw_rows)
        if rows is None:
            return None
        return (sha, byte_size, meta[2], meta[3], rows)

    def lookup_cached_summary_for_markers(
        self, filename: str, sha: str
    ) -> tuple[int, int, tuple[dict, ...]] | None:
        """Look up preloaded/cached marker rows by verified SHA-256 without counting hits twice."""
        if self.cache_dir is None:
            return None
        cached = self._preloaded_by_sha.get(sha)
        if cached is None and self._summary_store is not None:
            cached = self._summary_store.get(sha, CACHE_VERSION, _summary_from_json)
            if cached is not None:
                self._preloaded_by_sha[sha] = cached
        if cached is None or cached.marker_rows is None:
            return None
        return cached.node_count, cached.max_depth, cached.marker_rows

    def record_parsed_ast(
        self, sha: str, tree, node_count: int, max_depth: int, rows: tuple[dict, ...]
    ) -> None:
        self._parsed_cache[sha] = (tree, node_count, max_depth, rows)

    def record_discovered_file(
        self,
        filename: str,
        sha: str,
        byte_size: int,
        node_count: int,
        max_depth: int,
        rows: tuple[dict, ...],
    ) -> None:
        """Record verified inventory scan bytes and markers so ordinary files can hit snapshots."""
        if filename not in self._verified_regular:
            self._verified_regular[filename] = (sha, byte_size, None)
        if filename not in self._symlink_cache:
            self._symlink_cache[filename] = (filename,)
        if filename not in self._scanned_regular:
            self._scanned_regular[filename] = sha
        if filename not in self._ordinary_meta:
            self._ordinary_meta[filename] = [sha, byte_size, node_count, max_depth, list(rows)]

    def mark_ordinary_covered(self, filenames: list[str] | tuple[str, ...]) -> None:
        """Record verified ordinary test files as covered by the graph snapshot."""
        for filename in filenames:
            if filename not in self._symlink_cache:
                self._symlink_cache[filename] = (filename,)
            meta = self._ordinary_meta.get(filename) or self._file_meta_cache.get(filename)
            if meta is not None and filename not in self._scanned_regular:
                self._scanned_regular[filename] = meta[0]
            if filename not in self._covered_files:
                self._covered_files.add(filename)
                self._snapshot_dirty = True

    def attach_marker_rows(self, filename: str, sha: str, rows: tuple[dict, ...]) -> None:
        summ = self._summaries.get(filename)
        if summ is not None and summ.sha256 == sha and summ.marker_rows is None:
            summ.marker_rows = rows
            if self.cache_dir is not None:
                self._pending_cache_writes[sha] = summ
                self._snapshot_dirty = True

    def _module_info_for_file(self, filename: str) -> tuple[str, bool] | None:
        if filename in self._file_to_module:
            return self._file_to_module[filename]
        file_parts = tuple(filename.split("/"))
        info = None
        for root_parts in self._python_root_parts:
            if root_parts and file_parts[: len(root_parts)] != root_parts:
                continue
            rel_parts = file_parts[len(root_parts) :]
            if not rel_parts or not rel_parts[-1].endswith(".py"):
                continue
            is_pkg = rel_parts[-1] == "__init__.py"
            mod_parts = rel_parts[:-1] if is_pkg else (*rel_parts[:-1], rel_parts[-1][:-3])
            if mod_parts and all(p.isidentifier() for p in mod_parts):
                info = (".".join(mod_parts), is_pkg)
                break
        self._file_to_module[filename] = info
        return info

    def _build_snapshot_payload(self) -> tuple[str, dict, dict] | None:
        # Ensure every regular target recorded in _symlink_cache has its SHA verified in _scanned_regular
        # so probed-but-unsummarized files (e.g. package __init__.py or discover=False edge targets)
        # restore cleanly without failing snapshot verification.
        for chain in self._symlink_cache.values():
            if chain is None:
                continue
            target = chain[-1]
            if target not in self._scanned_regular:
                verified = self._verified_regular.get(target)
                if verified is not None:
                    self._scanned_regular[target] = verified[0]
                else:
                    res = self._disk_reader.read_regular(
                        target, markers.MAX_SOURCE, oversize_msg=markers.oversize_message()
                    )
                    if res is None:
                        return None
                    raw_bytes, sha = res
                    self._verified_regular[target] = (sha, len(raw_bytes), None)
                    self._scanned_regular[target] = sha
        scanned_files = sorted(
            [
                *[
                    [rel, sha, None]
                    for rel, sha in self._scanned_regular.items()
                    if rel not in self._scanned_links
                ],
                *[[rel, "", link] for rel, link in self._scanned_links.items()],
            ],
            key=lambda item: item[0],
        )
        for root_rel in self.config.python_roots:
            self._get_dir_entries(root_rel)
        root_listings = sorted(
            [
                [rel, None if entries is None else list(entries)]
                for rel, entries in self._dir_listings.items()
            ],
            key=lambda item: item[0],
        )
        absent_probes = sorted(self._absent_probes)
        covered_files = sorted(self._covered_files)
        tree_digest = compute_tree_digest(
            self.config_digest, scanned_files, absent_probes, root_listings
        )
        manifest_obj = {
            "version": SNAPSHOT_VERSION,
            "tree_digest": tree_digest,
            "config_digest": self.config_digest,
            "scanned_files": scanned_files,
            "absent_probes": absent_probes,
            "covered_files": covered_files,
            "root_listings": root_listings,
        }

        closure_pool: list[list[list[str]]] = []
        pool_index: dict[tuple[tuple[str, ...], tuple[str, ...]], int] = {}

        def intern_closure(files_iter, raw_iter) -> int:
            f_tuple = tuple(sorted(files_iter))
            r_tuple = tuple(sorted(raw_iter))
            key = (f_tuple, r_tuple)
            idx = pool_index.get(key)
            if idx is None:
                idx = len(closure_pool)
                pool_index[key] = idx
                closure_pool.append([list(f_tuple), list(r_tuple)])
            return idx

        file_meta: dict[str, list] = dict(self._ordinary_meta)
        file_meta.update(self._file_meta_cache)
        for fname, summ in self._summaries.items():
            file_meta[fname] = [
                summ.sha256,
                summ.source_bytes,
                summ.node_count,
                summ.max_depth,
                None if summ.marker_rows is None else list(summ.marker_rows),
            ]

        static_closures_out = []
        for (sf, sd), cl in self._static_closure_cache.items():
            cid = -1 if cl is None else intern_closure(cl.files, cl.raw_inputs)
            static_closures_out.append([sf, sd, cid])

        raw_closures_out = []
        for (tf, sdefs, ee_key), (py_files, raw_items) in self._raw_closure_cache.items():
            cid = intern_closure(py_files, raw_items)
            ee_list = [[[of, od], list(tgts)] for (of, od), tgts in ee_key]
            raw_closures_out.append([tf, list(sdefs), ee_list, cid])

        graph_obj = {
            "file_meta": file_meta,
            "symlink_chains": [
                [rel, list(chain)]
                for rel, chain in self._symlink_cache.items()
                if chain is not None
            ],
            "file_to_module": {
                k: (None if v is None else [v[0], v[1]]) for k, v in self._file_to_module.items()
            },
            "package_of": dict(self._package_of_cache),
            "package_inits": {k: list(v) for k, v in self._package_init_cache.items()},
            "modules": [[mn, imp_d, fnd] for (mn, imp_d), fnd in self._module_cache.items()],
            "conftest_dirs": {k: list(v) for k, v in self._conftest_dir_cache.items()},
            "symbol_resolutions": [
                [tf, sym, [[pf, pd] for pf, pd in res]]
                for (tf, sym), res in self._symbol_cache.items()
            ],
            "top_imports": {
                k: [
                    [[ef, ed] for ef, ed in edges],
                    {sk: [[sf, sd] for sf, sd in sv] for sk, sv in syms.items()},
                    dict(mods),
                ]
                for k, (edges, syms, mods) in self._top_imports_cache.items()
            },
            "fixture_indices": {
                k: [
                    {fk: [[cf, cd] for cf, cd in fv] for fk, fv in by_name.items()},
                    [[af, ad] for af, ad in autouse],
                    list(support),
                ]
                for k, (by_name, autouse, support) in self._fixture_index_cache.items()
            },
            "test_entries": {
                k: [[tf, td] for tf, td in sorted(v)] for k, v in self._test_entry_cache.items()
            },
            "owner_maps": {k: dict(v) for k, v in self._owner_maps.items()},
            "file_defs": {k: list(v) for k, v in self._file_defs_cache.items()},
            "static_neighbors": [
                [nf, nd, [[pf, pd] for pf, pd in py_n], list(raw_n)]
                for (nf, nd), (py_n, raw_n) in self._static_neighbors_cache.items()
            ],
            "closure_pool": closure_pool,
            "static_closures": static_closures_out,
            "raw_closures": raw_closures_out,
        }
        return tree_digest, manifest_obj, graph_obj

    def flush_cache(self) -> None:
        """Persist buffered per-file AST summaries and whole-repo graph snapshot atomically."""
        if self.cache_dir is None:
            return
        if self._pending_cache_writes and self._summary_store is not None:
            pending = self._pending_cache_writes
            self._pending_cache_writes = {}
            self._summary_store.write_batch(pending, CACHE_VERSION, _summary_to_json)
        if (
            self._snapshot_store is not None
            and (self._scanned_regular or self._scanned_links)
            and (not self._loaded_from_snapshot or self._snapshot_dirty)
        ):
            built = self._build_snapshot_payload()
            if built is None:
                return
            tree_digest, manifest_obj, graph_obj = built
            if self._snapshot_store.write_snapshot(
                tree_digest, self.config_digest, manifest_obj, graph_obj
            ):
                self.tree_digest = tree_digest
                self._snapshot_dirty = False

    def summary(self, filename: str) -> _FileSummary | None:
        if filename in self._summaries:
            return self._summaries[filename]
        meta = self._file_meta_cache.get(filename)
        if meta is not None and self.cache_dir is not None:
            meta_sha = meta[0]
            cached = self._preloaded_by_sha.get(meta_sha)
            if cached is None and self._summary_store is not None:
                cached = self._summary_store.get(meta_sha, CACHE_VERSION, _summary_from_json)
                if cached is not None:
                    self._preloaded_by_sha[meta_sha] = cached
            if cached is not None:
                self._summaries[filename] = cached
                return cached
        chain = self._safe_symlink_chain(filename)
        if chain is None:
            return None
        read_name = chain[-1]
        verified = self._verified_regular.get(read_name)
        cached_content = None
        if verified is not None:
            sha, source_bytes, cached_content = verified
        else:
            res = self._disk_reader.read_regular(
                read_name, markers.MAX_SOURCE, oversize_msg=markers.oversize_message()
            )
            if res is None:
                return None
            cached_content, sha = res
            source_bytes = len(cached_content)
            self._verified_regular[read_name] = (sha, source_bytes, None)
        self._scanned_regular[read_name] = sha
        if read_name not in self._counted_targets:
            self._total_source += source_bytes
            if self._total_source > markers.MAX_TOTAL_SOURCE:
                raise DeclarationError(
                    "Python source for static discovery exceeds the "
                    f"{markers.size_text(markers.MAX_TOTAL_SOURCE)} total budget"
                )
        if self.cache_dir is not None:
            cached = self._preloaded_by_sha.get(sha)
            if cached is None and self._summary_store is not None:
                cached = self._summary_store.get(sha, CACHE_VERSION, _summary_from_json)
                if cached is not None:
                    self._preloaded_by_sha[sha] = cached
            if (
                cached is not None
                and cached.source_bytes <= markers.MAX_SOURCE
                and cached.node_count <= markers.MAX_NODES
                and cached.max_depth <= markers.MAX_DEPTH
            ):
                if read_name not in self._counted_targets:
                    self._counted_targets.add(read_name)
                    self._total_nodes += cached.node_count
                    if self._total_nodes > markers.MAX_TOTAL_NODES:
                        raise DeclarationError(
                            "Python syntax for static discovery exceeds the total budget of "
                            f"{markers.MAX_TOTAL_NODES:,} AST nodes"
                        )
                self.cache_hits += 1
                self._summaries[filename] = cached
                self._snapshot_dirty = True
                return cached
        if cached_content is None:
            res = self._disk_reader.read_regular(
                read_name, markers.MAX_SOURCE, oversize_msg=markers.oversize_message()
            )
            if res is None:
                return None
            cached_content, re_sha = res
            if re_sha != sha:
                raise InfrastructureError("dependency graph source changed while reading snapshot")
        pre_parsed = self._parsed_cache.get(sha)
        if pre_parsed is not None:
            tree, p_nodes, p_depth, p_rows = pre_parsed
            parsed, node_count = extract_file_summary(
                cached_content,
                sha,
                parsed_tree=tree,
                node_count=p_nodes,
                max_depth=p_depth,
                marker_rows=p_rows,
            )
        else:
            parsed, node_count = extract_file_summary(cached_content, sha)
        if read_name not in self._counted_targets:
            self._counted_targets.add(read_name)
            self._total_nodes += node_count
            if self._total_nodes > markers.MAX_TOTAL_NODES:
                raise DeclarationError(
                    "Python syntax for static discovery exceeds the total budget of "
                    f"{markers.MAX_TOTAL_NODES:,} AST nodes"
                )
        self.cache_misses += 1
        self._summaries[filename] = parsed
        self._snapshot_dirty = True
        if self.cache_dir is not None:
            self._pending_cache_writes[sha] = parsed
        return parsed

    def _package_of(self, filename: str) -> str:
        cached = self._package_of_cache.get(filename)
        if cached is not None:
            return cached
        info = self._module_info_for_file(filename)
        if info is not None:
            mod_name, is_pkg = info
            result = mod_name if is_pkg else mod_name.rpartition(".")[0]
            self._package_of_cache[filename] = result
            return result
        parts = filename.split("/")
        if len(parts) <= 1:
            self._package_of_cache[filename] = ""
            return ""
        parent_parts = parts[:-1]
        pkg = []
        for idx in range(len(parent_parts), 0, -1):
            candidate = "/".join((*parent_parts[:idx], "__init__.py"))
            if self._safe_symlink_chain(candidate) is not None:
                pkg.append(parent_parts[idx - 1])
            else:
                break
        pkg.reverse()
        result = ".".join(pkg)
        self._package_of_cache[filename] = result
        return result

    def _resolve_import_module_name(self, importing_file: str, module: str, level: int) -> str:
        if level == 0:
            return module
        pkg = self._package_of(importing_file)
        if not pkg:
            return ""
        parts = pkg.split(".")
        up = level - 1
        if up > len(parts):
            return ""
        base_parts = parts[: len(parts) - up] if up else parts
        if module:
            return ".".join([*base_parts, module])
        return ".".join(base_parts)

    def _resolve_module_file(
        self, mod_name: str, *, importing_file: str | None = None
    ) -> str | None:
        if not mod_name:
            return None
        imp_dir = (
            (posixpath.dirname(importing_file) or ".")
            if importing_file is not None and "." not in mod_name
            else None
        )
        cache_key = (mod_name, imp_dir)
        if cache_key in self._module_cache:
            return self._module_cache[cache_key]

        parts = mod_name.split(".")
        if not all(p.isidentifier() for p in parts):
            self._module_cache[cache_key] = None
            return None

        top = parts[0]
        top_py = f"{top}.py"
        multi = len(parts) > 1
        rel_mod = "/".join(parts)
        found = None
        for root_rel, prefix in zip(self.config.python_roots, self._python_root_prefixes):
            entries = self._get_dir_entries(root_rel)
            if entries is None:
                continue
            if multi:
                if top not in entries:
                    continue
                pkg_cand = f"{prefix}{rel_mod}/__init__.py"
                if self._safe_symlink_chain(pkg_cand) is not None:
                    found = pkg_cand
                    break
                mod_cand = f"{prefix}{rel_mod}.py"
                if self._safe_symlink_chain(mod_cand) is not None:
                    found = mod_cand
                    break
            else:
                if top in entries:
                    pkg_cand = f"{prefix}{rel_mod}/__init__.py"
                    if self._safe_symlink_chain(pkg_cand) is not None:
                        found = pkg_cand
                        break
                if top_py in entries:
                    mod_cand = f"{prefix}{rel_mod}.py"
                    if self._safe_symlink_chain(mod_cand) is not None:
                        found = mod_cand
                        break

        # Sibling fallback for non-package test directories (matches pytest prepend mode).
        if found is None and imp_dir is not None and imp_dir != ".":
            imp_entries = self._get_dir_entries(imp_dir)
            if imp_entries is not None:
                init_file = f"{imp_dir}/__init__.py"
                is_pkg_dir = False
                if "__init__.py" in imp_entries:
                    is_pkg_dir = (
                        self._safe_symlink_chain(init_file) is not None
                        or (self.root / init_file).is_file()
                    )
                if not is_pkg_dir:
                    if top in imp_entries:
                        cand = f"{imp_dir}/{mod_name}/__init__.py"
                        if self._safe_symlink_chain(cand) is not None:
                            found = cand
                    if found is None and top_py in imp_entries:
                        cand = f"{imp_dir}/{mod_name}.py"
                        if self._safe_symlink_chain(cand) is not None:
                            found = cand

        self._module_cache[cache_key] = found
        return found

    def _package_init_files(self, mod_name: str) -> tuple[str, ...]:
        """Return every ancestor package __init__.py file for mod_name."""
        cached = self._package_init_cache.get(mod_name)
        if cached is not None:
            return cached
        files = []
        parts = mod_name.split(".")
        for depth in range(1, len(parts)):
            prefix = ".".join(parts[:depth])
            target = self._resolve_module_file(prefix)
            if target is not None and (target.endswith("/__init__.py") or target == "__init__.py"):
                files.append(target)
        result = tuple(files)
        self._package_init_cache[mod_name] = result
        return result

    def _ancestor_conftests(self, filename: str) -> tuple[str, ...]:
        if not self.config.include_conftest:
            return ()
        parent_dir = posixpath.dirname(filename)
        cached = self._conftest_dir_cache.get(parent_dir)
        if cached is not None:
            return cached
        found = []
        for parent in (self.root / filename).parents:
            if not parent.is_relative_to(self.root):
                break
            parent_rel = "." if parent == self.root else parent.relative_to(self.root).as_posix()
            if parent_rel in self._dir_entry_sets:
                entries = self._dir_entry_sets[parent_rel]
                if entries is None or "conftest.py" not in entries:
                    continue
            rel = "conftest.py" if parent_rel == "." else f"{parent_rel}/conftest.py"
            if self._safe_symlink_chain(rel) is not None:
                found.append(rel)
        found.reverse()
        result = tuple(found)
        self._conftest_dir_cache[parent_dir] = result
        return result

    def _resolve_symbol(
        self, target_file: str, symbol: str, *, _hops: int = 0
    ) -> tuple[tuple[str, str], ...]:
        """Resolve symbol inside target_file, following re-exports and submodules."""
        if _hops == 0:
            cached = self._symbol_cache.get((target_file, symbol))
            if cached is not None:
                return cached
        if _hops > MAX_REEXPORT_HOPS:
            return ((target_file, MODULE_NODE),)
        summ = self.summary(target_file)
        if summ is None:
            if _hops == 0:
                self._symbol_cache[(target_file, symbol)] = ()
            return ()
        results: list[tuple[str, str]] = [(target_file, MODULE_NODE)]
        if symbol in summ.defs:
            results.append((target_file, symbol))
            out = tuple(results)
            if _hops == 0:
                self._symbol_cache[(target_file, symbol)] = out
            return out
        info = self._module_info_for_file(target_file)
        if info is not None and info[1]:
            sub_mod = f"{info[0]}.{symbol}"
            sub_file = self._resolve_module_file(sub_mod)
            if sub_file is not None:
                results.append((sub_file, MODULE_NODE))
        for imp in summ.top_imports:
            if imp["asname"] == symbol:
                if imp["kind"] == "from" and imp["name"] != "*":
                    full = self._resolve_import_module_name(
                        target_file, imp["module"], imp["level"]
                    )
                    mod_file = self._resolve_module_file(full, importing_file=target_file)
                    if mod_file is not None:
                        results.extend(self._resolve_symbol(mod_file, imp["name"], _hops=_hops + 1))
                    elif full:
                        sub_file = self._resolve_module_file(
                            f"{full}.{imp['name']}", importing_file=target_file
                        )
                        if sub_file is not None:
                            results.append((sub_file, MODULE_NODE))
                elif imp["kind"] == "import":
                    mod_file = self._resolve_module_file(imp["module"], importing_file=target_file)
                    if mod_file is not None:
                        results.append((mod_file, MODULE_NODE))
                out = tuple(results)
                if _hops == 0:
                    self._symbol_cache[(target_file, symbol)] = out
                return out
        if len(results) > 1:
            out = tuple(results)
            if _hops == 0:
                self._symbol_cache[(target_file, symbol)] = out
            return out
        for imp in summ.top_imports:
            if imp["kind"] == "from" and imp["name"] == "*":
                full = self._resolve_import_module_name(target_file, imp["module"], imp["level"])
                mod_file = self._resolve_module_file(full, importing_file=target_file)
                if mod_file is not None:
                    sub_summ = self.summary(mod_file)
                    if sub_summ is not None and (
                        symbol in sub_summ.defs
                        or (sub_summ.all_exports is not None and symbol in sub_summ.all_exports)
                    ):
                        results.extend(self._resolve_symbol(mod_file, symbol, _hops=_hops + 1))
        out = tuple(results)
        if _hops == 0:
            self._symbol_cache[(target_file, symbol)] = out
        return out

    def _top_import_bindings(
        self, filename: str, summ: _FileSummary
    ) -> tuple[tuple[tuple[str, str], ...], dict[str, tuple[tuple[str, str], ...]], dict[str, str]]:
        cached = self._top_imports_cache.get(filename)
        if cached is not None:
            return cached
        edges, sym_bindings, mod_bindings = self._import_edges_and_bindings(
            filename, summ.top_imports
        )
        result = (
            tuple(dict.fromkeys(edges)),
            {k: tuple(v) for k, v in sym_bindings.items()},
            mod_bindings,
        )
        self._top_imports_cache[filename] = result
        return result

    def _import_edges_and_bindings(self, filename: str, imports: tuple[dict, ...]):
        """Return (immediate_node_edges, symbol_bindings, module_bindings) for a set of imports."""
        edges: list[tuple[str, str]] = []
        sym_bindings: dict[str, tuple[tuple[str, str], ...]] = {}
        mod_bindings: dict[str, str] = {}

        for imp in imports:
            if imp["kind"] == "import":
                mod_name = imp["module"]
                for init_file in self._package_init_files(mod_name):
                    edges.append((init_file, MODULE_NODE))
                mod_file = self._resolve_module_file(mod_name, importing_file=filename)
                if mod_file is not None:
                    edges.append((mod_file, MODULE_NODE))
                asname = imp.get("asname")
                explicit_alias = bool(imp.get("explicit_alias", False))
                if asname:
                    if not explicit_alias and "." in mod_name:
                        mod_bindings[asname] = asname
                        top_file = self._resolve_module_file(asname, importing_file=filename)
                        if top_file is not None:
                            edges.append((top_file, MODULE_NODE))
                    else:
                        mod_bindings[asname] = mod_name
            else:
                full = self._resolve_import_module_name(filename, imp["module"], imp["level"])
                name = imp["name"]
                asname = imp["asname"]
                if full:
                    for init_file in self._package_init_files(full):
                        edges.append((init_file, MODULE_NODE))
                mod_file = (
                    self._resolve_module_file(full, importing_file=filename) if full else None
                )
                if mod_file is not None:
                    edges.append((mod_file, MODULE_NODE))
                if name == "*":
                    if mod_file is not None:
                        sub_summ = self.summary(mod_file)
                        if sub_summ is not None:
                            exported = (
                                sub_summ.all_exports
                                if sub_summ.all_exports is not None
                                else tuple(
                                    k
                                    for k in sub_summ.defs
                                    if k != MODULE_NODE and "." not in k and not k.startswith("_")
                                )
                            )
                            for sym in exported:
                                resolved = self._resolve_symbol(mod_file, sym)
                                edges.extend(resolved)
                                sym_bindings[sym] = resolved
                else:
                    if (
                        mod_file is None
                        or mod_file == "__init__.py"
                        or mod_file.endswith("/__init__.py")
                    ):
                        sub_mod_name = f"{full}.{name}" if full else name
                        sub_file = self._resolve_module_file(sub_mod_name, importing_file=filename)
                        if sub_file is not None:
                            for init_file in self._package_init_files(sub_mod_name):
                                edges.append((init_file, MODULE_NODE))
                            edges.append((sub_file, MODULE_NODE))
                            mod_bindings[asname] = sub_mod_name
                    if mod_file is not None:
                        sym_bindings[asname] = self._resolve_symbol(mod_file, name)
        return edges, sym_bindings, mod_bindings

    def _fixture_index(
        self, test_file: str
    ) -> tuple[dict[str, list[tuple[str, str]]], tuple[tuple[str, str], ...], tuple[str, ...]]:
        """Build fixture lookup for test_file from ancestor conftests, pytest_plugins, and test_file."""
        cached = self._fixture_index_cache.get(test_file)
        if cached is not None:
            return cached
        conftests = self._ancestor_conftests(test_file)
        plugin_files: list[str] = []
        plugin_seen: set[str] = set()

        def collect_plugins(f: str):
            s = self.summary(f)
            if s is None:
                return
            for mod_name in s.pytest_plugins:
                for init_f in self._package_init_files(mod_name):
                    if init_f not in plugin_seen:
                        plugin_seen.add(init_f)
                        plugin_files.append(init_f)
                pf = self._resolve_module_file(mod_name, importing_file=f)
                if pf is not None and pf not in plugin_seen:
                    plugin_seen.add(pf)
                    plugin_files.append(pf)
                    collect_plugins(pf)

        for cf in conftests:
            collect_plugins(cf)
        collect_plugins(test_file)

        ordered_sources = [*conftests, *plugin_files, test_file]
        by_name: dict[str, list[tuple[str, str]]] = {}
        autouse_nodes: list[tuple[str, str]] = []
        for src in ordered_sources:
            summ = self.summary(src)
            if summ is None:
                continue
            for def_name, node in summ.defs.items():
                if node.is_fixture and node.fixture_name:
                    by_name.setdefault(node.fixture_name, []).append((src, def_name))
                    if node.autouse:
                        autouse_nodes.append((src, def_name))
            # Also register fixtures imported/re-exported into conftest.py / plugin / test_file.
            for imp in summ.top_imports:
                if imp["kind"] != "from" or imp["name"] == "*":
                    continue
                full = self._resolve_import_module_name(src, imp["module"], imp["level"])
                mod_file = self._resolve_module_file(full, importing_file=src) if full else None
                if mod_file is None:
                    continue
                for tgt_file, tgt_def in self._resolve_symbol(mod_file, imp["name"]):
                    if tgt_def == MODULE_NODE:
                        continue
                    tgt_summ = self.summary(tgt_file)
                    if tgt_summ is None:
                        continue
                    tgt_node = tgt_summ.defs.get(tgt_def)
                    if tgt_node is not None and tgt_node.is_fixture:
                        reg_name = (
                            tgt_node.fixture_name
                            if tgt_node.fixture_name and tgt_node.fixture_name != tgt_def
                            else imp["asname"]
                        )
                        if reg_name:
                            by_name.setdefault(reg_name, []).append((tgt_file, tgt_def))
                            if tgt_node.autouse:
                                autouse_nodes.append((tgt_file, tgt_def))
        result = (by_name, tuple(autouse_nodes), (*conftests, *plugin_files))
        self._fixture_index_cache[test_file] = result
        return result

    def _edge_targets(
        self, targets: tuple[str, ...], py_neighbors: list[tuple[str, str]], raw_inputs: list[str]
    ) -> None:
        for tgt in targets:
            if "::" in tgt:
                tgt_file, tgt_def = parse_node_ref(tgt, "edge")
                if self._safe_symlink_chain(tgt_file) is None:
                    raise DeclarationError(
                        f"dependency_graph edge target is missing or excluded: {tgt}"
                    )
                py_neighbors.append((tgt_file, tgt_def))
            elif (
                tgt.endswith(".py")
                and canonical_path(tgt)
                and self._safe_symlink_chain(tgt) is not None
            ):
                py_neighbors.append((tgt, MODULE_NODE))
            else:
                raw_inputs.append(tgt)

    def _static_neighbors(
        self, node: tuple[str, str]
    ) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...]]:
        """Cached test-independent outgoing edges (config edges + AST/import edges) for one node."""
        cached = self._static_neighbors_cache.get(node)
        if cached is not None:
            return cached
        filename, def_name = node
        py_neighbors: list[tuple[str, str]] = []
        raw_inputs: list[str] = []

        cfg_edges = self.config.edges.get(node)
        if cfg_edges:
            self._edge_targets(cfg_edges, py_neighbors, raw_inputs)

        summ = self.summary(filename)
        if summ is None:
            result = (tuple(dict.fromkeys(py_neighbors)), tuple(dict.fromkeys(raw_inputs)))
            self._static_neighbors_cache[node] = result
            return result

        if def_name != MODULE_NODE:
            py_neighbors.append((filename, MODULE_NODE))

        node_summ = summ.defs.get(def_name)
        if node_summ is None:
            result = (tuple(dict.fromkeys(py_neighbors)), tuple(dict.fromkeys(raw_inputs)))
            self._static_neighbors_cache[node] = result
            return result

        top_edges, top_syms, top_mods = self._top_import_bindings(filename, summ)
        if def_name == MODULE_NODE:
            py_neighbors.extend(top_edges)

        loc_syms: dict[str, tuple[tuple[str, str], ...]] = {}
        loc_mods: dict[str, str] = {}
        if node_summ.local_imports:
            loc_edges, loc_syms, loc_mods = self._import_edges_and_bindings(
                filename, node_summ.local_imports
            )
            py_neighbors.extend(loc_edges)

        sym_bindings = {**top_syms, **loc_syms} if loc_syms else top_syms
        mod_bindings = {**top_mods, **loc_mods} if loc_mods else top_mods

        if node_summ.kind == "class":
            for method_qname in node_summ.methods:
                py_neighbors.append((filename, method_qname))

        if node_summ.kind == "method" and "." in def_name:
            cls_name = def_name.rsplit(".", 1)[0]
            cls_methods = summ.classes.get(cls_name, ())
            for method_qname in cls_methods:
                m_short = method_qname.rsplit(".", 1)[1]
                m_summ = summ.defs.get(method_qname)
                if m_short in _LIFECYCLE_METHODS or (m_summ is not None and m_summ.is_fixture):
                    py_neighbors.append((filename, method_qname))
            cls_summ = summ.defs.get(cls_name)
            if cls_summ is not None:
                for ref in cls_summ.refs:
                    if ref in summ.defs and ref != cls_name:
                        py_neighbors.append((filename, ref))
                    elif ref in sym_bindings:
                        py_neighbors.extend(sym_bindings[ref])

        # Local imports shadow module-level definitions; module-level definitions precede top_imports.
        for ref in node_summ.refs:
            if ref in loc_syms:
                py_neighbors.extend(loc_syms[ref])
            elif ref in loc_mods:
                mf = self._resolve_module_file(loc_mods[ref], importing_file=filename)
                if mf is not None:
                    py_neighbors.append((mf, MODULE_NODE))
            elif ref in summ.defs and ref != def_name:
                py_neighbors.append((filename, ref))
            elif ref in top_syms:
                py_neighbors.extend(top_syms[ref])
            elif ref in top_mods:
                mf = self._resolve_module_file(top_mods[ref], importing_file=filename)
                if mf is not None:
                    py_neighbors.append((mf, MODULE_NODE))

        for chain in node_summ.attr_refs:
            head = chain[0]
            if head in ("self", "cls") and "." in def_name and len(chain) >= 2:
                cls_name = def_name.rsplit(".", 1)[0]
                cand = f"{cls_name}.{chain[1]}"
                if cand in summ.defs:
                    py_neighbors.append((filename, cand))
            elif head in mod_bindings:
                base_mod = mod_bindings[head]
                matched = False
                for split in range(len(chain), 0, -1):
                    cand_mod = ".".join([base_mod, *chain[1:split]])
                    cand_file = self._resolve_module_file(cand_mod, importing_file=filename)
                    if cand_file is not None:
                        for init_file in self._package_init_files(cand_mod):
                            py_neighbors.append((init_file, MODULE_NODE))
                        py_neighbors.append((cand_file, MODULE_NODE))
                        if split < len(chain):
                            py_neighbors.extend(self._resolve_symbol(cand_file, chain[split]))
                        matched = True
                        break
                if not matched and len(chain) >= 2:
                    base_file = self._resolve_module_file(base_mod, importing_file=filename)
                    if base_file is not None:
                        py_neighbors.extend(self._resolve_symbol(base_file, chain[1]))
            elif head in sym_bindings and len(chain) >= 2:
                for target_file, target_def in sym_bindings[head]:
                    if target_def == MODULE_NODE:
                        py_neighbors.extend(self._resolve_symbol(target_file, chain[1]))
                    else:
                        py_neighbors.append((target_file, target_def))
            elif head in summ.defs and len(chain) >= 2:
                cand = f"{head}.{chain[1]}"
                if cand in summ.defs:
                    py_neighbors.append((filename, cand))

        result = (tuple(dict.fromkeys(py_neighbors)), tuple(dict.fromkeys(raw_inputs)))
        self._static_neighbors_cache[node] = result
        return result

    def _matches_test_function(self, short_name: str) -> bool:
        if short_name.startswith("test"):
            return True
        return any(
            short_name.startswith(pat) or fnmatch.fnmatchcase(short_name, pat)
            for pat in self.config.python_functions
        )

    def _test_entry_nodes(self, test_file: str) -> frozenset[tuple[str, str]]:
        """Imported or assigned aliases in test_file whose names match pytest test patterns."""
        cached = self._test_entry_cache.get(test_file)
        if cached is not None:
            return cached
        summ = self.summary(test_file)
        if summ is None:
            self._test_entry_cache[test_file] = frozenset()
            return frozenset()
        entries: set[tuple[str, str]] = set()
        _, top_syms, _ = self._top_import_bindings(test_file, summ)
        for alias, targets in top_syms.items():
            if self._matches_test_function(alias):
                for tf, td in targets:
                    if td != MODULE_NODE:
                        entries.add((tf, td))
        for def_name, node_summ in summ.defs.items():
            if node_summ.kind == "assign" and self._matches_test_function(def_name):
                nbrs, _ = self._static_neighbors((test_file, def_name))
                for tf, td in nbrs:
                    if td != MODULE_NODE:
                        entries.add((tf, td))
        result = frozenset(entries)
        self._test_entry_cache[test_file] = result
        return result

    def _may_use_fixtures(self, node: tuple[str, str]) -> bool:
        filename, def_name = node
        summ = self.summary(filename)
        if summ is None:
            return False
        node_summ = summ.defs.get(def_name)
        if node_summ is None:
            return False
        if node_summ.is_fixture or node_summ.has_usefixtures:
            return True
        if not node_summ.fixture_params:
            return False
        short = def_name.rsplit(".", 1)[-1]
        return self._matches_test_function(short)

    def _neighbors(
        self,
        node: tuple[str, str],
        *,
        test_file: str | None = None,
        fixture_map: dict[str, list[tuple[str, str]]] | None = None,
        extra_edges: dict[tuple[str, str], tuple[str, ...]] | None = None,
        test_entry_nodes: frozenset[tuple[str, str]] = frozenset(),
    ) -> tuple[list[tuple[str, str]] | tuple[tuple[str, str], ...], list[str] | tuple[str, ...]]:
        """Return (python_node_neighbors, raw_non_python_inputs) for one node."""
        static_py, static_raw = self._static_neighbors(node)
        extra_targets = extra_edges.get(node) if extra_edges else None
        filename, def_name = node
        want_fixtures = False
        node_summ = None
        if fixture_map:
            summ = self.summary(filename)
            if summ is not None:
                node_summ = summ.defs.get(def_name)
                if node_summ is not None and node_summ.fixture_params:
                    if (
                        filename == test_file
                        or node in test_entry_nodes
                        or node_summ.is_fixture
                        or node_summ.has_usefixtures
                        or self._matches_test_function(def_name.rsplit(".", 1)[-1])
                    ):
                        want_fixtures = True

        if not extra_targets and not want_fixtures:
            return static_py, static_raw

        py_neighbors = list(static_py)
        raw_inputs = list(static_raw)
        if extra_targets:
            self._edge_targets(extra_targets, py_neighbors, raw_inputs)

        if want_fixtures and node_summ is not None and fixture_map is not None:
            current_cls = def_name.rsplit(".", 1)[0] if "." in def_name else None
            for fname in node_summ.fixture_params:
                candidates = fixture_map.get(fname)
                if not candidates:
                    continue
                chosen = None
                if current_cls is not None:
                    for cf, cdef in reversed(candidates):
                        if (cf, cdef) == node:
                            continue
                        if cf == filename and cdef.startswith(f"{current_cls}."):
                            chosen = (cf, cdef)
                            break
                if chosen is None:
                    for cf, cdef in reversed(candidates):
                        if (cf, cdef) == node:
                            continue
                        if "." not in cdef:
                            chosen = (cf, cdef)
                            break
                if chosen is not None:
                    py_neighbors.append(chosen)

        return py_neighbors, raw_inputs

    def _compute_static_closure(self, start: tuple[str, str]) -> _StaticClosure | None:
        """Memoize reachable files/raw edges for pure-static subgraphs via iterative Tarjan SCC."""
        if start in self._static_closure_cache:
            return self._static_closure_cache[start]
        if self._may_use_fixtures(start):
            self._static_closure_cache[start] = None
            return None

        index_counter = 0
        indices: dict[tuple[str, str], int] = {}
        lowlink: dict[tuple[str, str], int] = {}
        on_stack: set[tuple[str, str]] = set()
        tarjan_stack: list[tuple[str, str]] = []
        call_stack: list[list] = []

        def enter(u: tuple[str, str]) -> None:
            nonlocal index_counter
            if len(indices) >= MAX_CLOSURE_NODES:
                raise DeclarationError(
                    f"dependency graph closure exceeds {MAX_CLOSURE_NODES} nodes"
                )
            indices[u] = lowlink[u] = index_counter
            index_counter += 1
            tarjan_stack.append(u)
            on_stack.add(u)
            py_neighbors, _ = self._static_neighbors(u)
            call_stack.append([u, 0, py_neighbors])

        enter(start)
        while call_stack:
            frame = call_stack[-1]
            u = frame[0]
            idx = frame[1]
            neighbors = frame[2]
            if idx < len(neighbors):
                v = neighbors[idx]
                frame[1] = idx + 1
                if v in self._static_closure_cache:
                    continue
                if v not in indices:
                    if self._may_use_fixtures(v):
                        self._static_closure_cache[v] = None
                        continue
                    enter(v)
                elif v in on_stack:
                    if indices[v] < lowlink[u]:
                        lowlink[u] = indices[v]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[u] < lowlink[parent]:
                        lowlink[parent] = lowlink[u]
                if lowlink[u] == indices[u]:
                    scc: list[tuple[str, str]] = []
                    while True:
                        member = tarjan_stack.pop()
                        on_stack.remove(member)
                        scc.append(member)
                        if member == u:
                            break
                    scc_set = set(scc)
                    pure = True
                    files_set: set[str] = set()
                    raw_set: set[str] = set()
                    for member in scc:
                        chain = self._safe_symlink_chain(member[0])
                        if chain is not None:
                            files_set.update(chain)
                        m_neighbors, m_raw = self._static_neighbors(member)
                        if m_raw:
                            raw_set.update(m_raw)
                        for nbr in m_neighbors:
                            if nbr in scc_set:
                                continue
                            nbr_cl = self._static_closure_cache.get(nbr)
                            if nbr_cl is None:
                                pure = False
                                break
                            files_set.update(nbr_cl.files)
                            if nbr_cl.raw_inputs:
                                raw_set.update(nbr_cl.raw_inputs)
                        if not pure:
                            break
                    if pure:
                        if len(files_set) > MAX_INPUT_PATHS:
                            raise DeclarationError("effective declaration exceeds 100000 paths")
                        result_obj: _StaticClosure | None = _StaticClosure(
                            frozenset(files_set), frozenset(raw_set)
                        )
                    else:
                        result_obj = None
                    for member in scc:
                        self._static_closure_cache[member] = result_obj

        return self._static_closure_cache[start]

    def compute_closure(
        self,
        test_file: str,
        start_defs: tuple[str, ...],
        *,
        extra_edges: dict[tuple[str, str], tuple[str, ...]] | None = None,
        record_paths: bool = False,
    ) -> tuple[tuple[str, ...], dict[str, list[str]]]:
        """Compute transitive closure for ``(test_file, start_defs)``."""
        extra_key = tuple(sorted(extra_edges.items())) if extra_edges else ()
        cache_key = (test_file, start_defs, extra_key)
        if not record_paths and cache_key in self._closure_cache:
            return self._closure_cache[cache_key]
        if not record_paths and cache_key in self._raw_closure_cache:
            py_files, raw_items = self._raw_closure_cache[cache_key]
            if not raw_items:
                result = (py_files, {})
            else:
                files_set = set(py_files)
                for raw_item in raw_items:
                    files_set.update(self._expanded([raw_item], "dependency_graph edge"))
                if len(files_set) > MAX_INPUT_PATHS:
                    raise DeclarationError("effective declaration exceeds 100000 paths")
                result = (tuple(sorted(files_set)), {})
            self._closure_cache[cache_key] = result
            return result

        fixture_map, autouse_nodes, support_files = self._fixture_index(test_file)

        test_entry_nodes = self._test_entry_nodes(test_file)

        seeds: list[tuple[str, str]] = [(test_file, MODULE_NODE)]
        for def_name in start_defs:
            if (test_file, def_name) not in seeds:
                seeds.append((test_file, def_name))
        if MODULE_NODE in start_defs:
            for ten in sorted(test_entry_nodes):
                if ten not in seeds:
                    seeds.append(ten)
        for sf in support_files:
            if (sf, MODULE_NODE) not in seeds:
                seeds.append((sf, MODULE_NODE))
        for an in autouse_nodes:
            if an not in seeds:
                seeds.append(an)

        visited: set[tuple[str, str]] = set()
        parent_of: dict[tuple[str, str], tuple[str, str] | None] = {}
        queue: deque[tuple[str, str]] = deque()
        for seed in seeds:
            if seed not in visited:
                visited.add(seed)
                parent_of[seed] = None
                queue.append(seed)

        files: set[str] = {test_file}
        file_origin: dict[str, tuple[str, str]] = {test_file: (test_file, MODULE_NODE)}
        raw_extra_inputs: list[tuple[str, tuple[str, str]]] = []
        can_shortcut = not record_paths
        blocked_files = {test_file}
        if extra_edges:
            blocked_files.update(k[0] for k in extra_edges)
        if test_entry_nodes:
            blocked_files.update(n[0] for n in test_entry_nodes)

        while queue:
            current = queue.popleft()
            cur_file = current[0]
            if can_shortcut and cur_file not in blocked_files:
                cl = self._compute_static_closure(current)
                if cl is not None and cl.files.isdisjoint(blocked_files):
                    files.update(cl.files)
                    for raw_item in cl.raw_inputs:
                        raw_extra_inputs.append((raw_item, current))
                    continue
            if cur_file not in files:
                chain = self._safe_symlink_chain(cur_file)
                if chain is not None:
                    for link_or_target in chain:
                        if link_or_target not in files:
                            files.add(link_or_target)
                            file_origin[link_or_target] = current
            neighbors, raw_inputs = self._neighbors(
                current,
                test_file=test_file,
                fixture_map=fixture_map,
                extra_edges=extra_edges,
                test_entry_nodes=test_entry_nodes,
            )
            for raw_item in raw_inputs:
                raw_extra_inputs.append((raw_item, current))
            for nxt in neighbors:
                if nxt not in visited:
                    if len(visited) >= MAX_CLOSURE_NODES:
                        raise DeclarationError(
                            f"dependency graph closure exceeds {MAX_CLOSURE_NODES} nodes"
                        )
                    visited.add(nxt)
                    parent_of[nxt] = current
                    queue.append(nxt)

        if len(files) > MAX_INPUT_PATHS:
            raise DeclarationError("effective declaration exceeds 100000 paths")
        pre_expand_files = tuple(sorted(files))
        raw_items_ordered: list[str] = []
        if raw_extra_inputs:
            seen_raw: set[str] = set()
            for raw_item, source_node in raw_extra_inputs:
                if raw_item in seen_raw:
                    continue
                seen_raw.add(raw_item)
                raw_items_ordered.append(raw_item)
                for expanded_path in self._expanded([raw_item], "dependency_graph edge"):
                    if expanded_path not in files:
                        files.add(expanded_path)
                        file_origin[expanded_path] = source_node

            if len(files) > MAX_INPUT_PATHS:
                raise DeclarationError("effective declaration exceeds 100000 paths")

        sorted_files = tuple(sorted(files)) if raw_extra_inputs else pre_expand_files
        provenance: dict[str, list[str]] = {}
        if record_paths:
            for rel in sorted_files:
                node = file_origin.get(rel)
                chain_nodes = []
                while node is not None:
                    chain_nodes.append(f"{node[0]}::{node[1]}")
                    node = parent_of.get(node)
                chain_nodes.reverse()
                provenance[rel] = chain_nodes

        result = (sorted_files, provenance)
        if not record_paths:
            # Store unexpanded raw_items separately so non-Python globs re-expand on live disk.
            self._raw_closure_cache[cache_key] = (pre_expand_files, tuple(raw_items_ordered))
            self._snapshot_dirty = True
            self._closure_cache[cache_key] = result
        return result

    def _owner_map(self, filename: str) -> dict[str, str]:
        """Map owner_identity digests for defs/methods in filename back to def_name."""
        cached = self._owner_maps.get(filename)
        if cached is not None:
            return cached
        mapping_out: dict[str, str] = {}
        summ = self.summary(filename)
        if summ is not None:
            for def_name in summ.defs:
                if def_name == MODULE_NODE:
                    continue
                parts = def_name.split(".")
                mapping_out[owner_identity(filename, parts)] = def_name
        self._owner_maps[filename] = mapping_out
        return mapping_out

    def item_targets(self, filename: str, owners: list[str]) -> tuple[str, ...]:
        """Identify the most-specific AST definition(s) in filename for a collected item."""
        owner_map = self._owner_map(filename)
        matched = [owner_map[digest] for digest in owners if digest in owner_map]
        if not matched:
            return (MODULE_NODE,)
        max_parts = max(len(name.split(".")) for name in matched)
        deepest = [name for name in matched if len(name.split(".")) == max_parts]
        return tuple(sorted(set(deepest)))

    def _matched_owner_overrides(
        self, filename: str, owners: list[str]
    ) -> list[tuple[int, OverrideSpec]]:
        ov_map = self._override_by_owner.get(filename, {})
        matched = [ov_map[digest] for digest in owners if digest in ov_map]
        matched.sort(key=lambda pair: (pair[0], pair[1].target))
        return matched

    def item_scope_key(self, filename: str, owners: list[str]) -> tuple:
        targets = self.item_targets(filename, owners)
        matched_ovs = tuple(ov.target for _, ov in self._matched_owner_overrides(filename, owners))
        return (targets, matched_ovs)

    def _override_for(self, filename: str, def_name: str | None) -> OverrideSpec | None:
        return self.config.overrides.get((filename, def_name))

    def _marker_telescoped(self, rows: list[dict]) -> bool | None:
        """Resolve explicit telescoped=bool from literal marker rows (most-specific owner wins)."""
        relevant = [row for row in rows if "telescoped" in row["kwargs"]]
        if not relevant:
            return None
        max_depth = max(len(row["owner"]) for row in relevant)
        deepest = [
            row["kwargs"]["telescoped"] for row in relevant if len(row["owner"]) == max_depth
        ]
        if len(set(deepest)) > 1:
            raise DeclarationError("conflicting telescoped values on the same test owner")
        return deepest[0]

    def file_telescoped_policy(self, filename: str, rows: list[dict]) -> str:
        """Return 'scoped' (wholly), 'mixed' (some scoped, some ordinary), or 'ordinary'."""
        mod_rows = [row for row in rows if row["kind"] == "scope" and not row["owner"]]
        mod_marker_t = self._marker_telescoped(mod_rows)
        file_ov = self._override_for(filename, None)

        if mod_marker_t is not None:
            base_scoped = mod_marker_t
        elif file_ov is not None and file_ov.telescoped is not None:
            base_scoped = file_ov.telescoped
        elif any(
            row["kind"] == "scope"
            and not row["owner"]
            and any(
                k in row["kwargs"] for k in ("inputs", "bundles", "distributions", "env", "tools")
            )
            for row in rows
        ):
            base_scoped = True
        else:
            base_scoped = self.config.default_scoped

        has_opt_out = False
        has_opt_in = False
        for row in rows:
            if row["owner"]:
                t_val = row["kwargs"].get("telescoped")
                if t_val is False:
                    has_opt_out = True
                elif t_val is True or any(
                    k in row["kwargs"]
                    for k in ("inputs", "bundles", "distributions", "env", "tools")
                ):
                    has_opt_in = True
        for (ov_file, ov_def), ov in self.config.overrides.items():
            if ov_file == filename and ov_def is not None:
                if ov.telescoped is False:
                    has_opt_out = True
                elif ov.telescoped is True:
                    has_opt_in = True

        if base_scoped:
            return "mixed" if has_opt_out else "scoped"
        return "mixed" if has_opt_in else "ordinary"

    def item_is_scoped(self, item: dict, registry_by_id: dict[str, dict]) -> bool:
        """Determine whether one collected item is scoped (telescoped) or ordinary."""
        filename = item["file"]
        rows = [registry_by_id[origin] for origin in item["origins"]]

        # 1. Inner (class/function/param) marker telescoped=bool.
        inner_rows = [row for row in rows if row["owner"]]
        inner_marker_t = self._marker_telescoped(inner_rows)
        if inner_marker_t is not None:
            return inner_marker_t

        # 2. Per-definition config override telescoped=bool (deepest owner matches worker.py).
        matched_t = [
            (depth, ov.telescoped)
            for depth, ov in self._matched_owner_overrides(filename, item["owners"])
            if ov.telescoped is not None
        ]
        if matched_t:
            max_d = max(d for d, _ in matched_t)
            vals = [v for d, v in matched_t if d == max_d]
            if len(set(vals)) > 1:
                raise DeclarationError(
                    f"conflicting dependency_graph telescoped overrides for {filename}"
                )
            return vals[0]

        # 3. Inner scoping marker (inputs/bundles/distributions/env/tools).
        if any(
            any(k in row["kwargs"] for k in ("inputs", "bundles", "distributions", "env", "tools"))
            for row in inner_rows
        ):
            return True

        # 4. Module-level marker telescoped=bool.
        mod_rows = [row for row in rows if not row["owner"]]
        mod_marker_t = self._marker_telescoped(mod_rows)
        if mod_marker_t is not None:
            return mod_marker_t

        # 5. File-level config override telescoped=bool.
        file_ov = self._override_for(filename, None)
        if file_ov is not None and file_ov.telescoped is not None:
            return file_ov.telescoped

        # 6. Module-level scoping marker.
        if any(
            any(k in row["kwargs"] for k in ("inputs", "bundles", "distributions", "env", "tools"))
            for row in mod_rows
        ):
            return True

        # 7. Repository default_scoped policy.
        return self.config.default_scoped

    def _apply_override(
        self,
        ov: OverrideSpec | None,
        *,
        inputs: set[str],
        absent: set[str],
        dists: set[str],
        env: set[str],
        tools: set[str],
        cache: bool,
        extra_edges: dict[tuple[str, str], list[str]],
        edge_owner: tuple[str, str],
        provenance: dict[str, list[str]] | None = None,
    ) -> tuple[bool, bool | None]:
        if ov is None:
            return cache, None
        if ov.inputs:
            for item_path in self._expanded(list(ov.inputs), f"override {ov.target} inputs"):
                inputs.add(item_path)
                if provenance is not None:
                    provenance.setdefault(item_path, [f"override:{ov.target}"])
        if ov.absent:
            absent.update(
                self._expanded(list(ov.absent), f"override {ov.target} absent", missing=True)
            )
        dists.update(ov.distributions)
        env.update(ov.env)
        tools.update(ov.tools)
        for bname in ov.bundles:
            child = self._bundles[bname]
            for item_path in child.inputs:
                inputs.add(item_path)
                if provenance is not None:
                    provenance.setdefault(item_path, [f"bundle:{bname}"])
            absent.update(child.absent)
            dists.update(child.distributions)
            env.update(child.env)
            tools.update(child.tools)
        if ov.edges:
            extra_edges.setdefault(edge_owner, []).extend(ov.edges)
        if ov.cache is not None:
            cache = cache and ov.cache
        return cache, ov.discover

    def _expand_non_discovered_edges(
        self,
        extra_edges: dict[tuple[str, str], list[str]],
        inputs: set[str],
        provenance: dict[str, list[str]] | None = None,
    ):
        for owner_node, targets_list in extra_edges.items():
            for tgt in targets_list:
                if "::" in tgt:
                    f, _ = parse_node_ref(tgt, "override edge")
                    chain = self._safe_symlink_chain(f)
                    if chain is None:
                        raise DeclarationError(
                            f"dependency_graph override edge target is missing or excluded: {tgt}"
                        )
                    for item_path in chain:
                        inputs.add(item_path)
                        if provenance is not None:
                            provenance.setdefault(
                                item_path, [f"{owner_node[0]}::{owner_node[1]}", tgt]
                            )
                else:
                    for item_path in self._expanded([tgt], "override edge"):
                        inputs.add(item_path)
                        if provenance is not None:
                            provenance.setdefault(
                                item_path, [f"{owner_node[0]}::{owner_node[1]}", tgt]
                            )

    def needed_tools_for_file(self, filename: str) -> set[str]:
        found = set()
        for (ov_file, _), ov in self.config.overrides.items():
            if ov_file != filename:
                continue
            found.update(ov.tools)
            for bname in ov.bundles:
                found.update(self._bundles[bname].tools)
        return found

    def all_declared_env(self) -> set[str]:
        found = set()
        for ov in self.config.overrides.values():
            found.update(ov.env)
            for bname in ov.bundles:
                found.update(self._bundles[bname].env)
        return found

    def resolve_item(
        self,
        filename: str,
        owners: list[str],
        *,
        record_paths: bool = False,
    ) -> tuple[ResolvedScope, dict[str, list[str]]]:
        """Resolve discovered inputs and override fields for a single collected item."""
        cache_key = (filename, tuple(owners))
        if not record_paths and cache_key in self._item_scope_cache:
            return self._item_scope_cache[cache_key], {}
        targets = self.item_targets(filename, owners)
        inputs: set[str] = {filename}
        absent: set[str] = set()
        dists: set[str] = set()
        env: set[str] = set()
        tools: set[str] = set()
        cache = True
        discover = True
        extra_edges: dict[tuple[str, str], list[str]] = {}
        provenance: dict[str, list[str]] | None = (
            {filename: [f"{filename}::{MODULE_NODE}"]} if record_paths else None
        )

        file_ov = self._override_for(filename, None)
        cache, file_discover = self._apply_override(
            file_ov,
            inputs=inputs,
            absent=absent,
            dists=dists,
            env=env,
            tools=tools,
            cache=cache,
            extra_edges=extra_edges,
            edge_owner=(filename, MODULE_NODE),
            provenance=provenance,
        )
        if file_discover is not None:
            discover = file_discover

        # Apply matched owner overrides in ascending specificity order (class -> subclass -> method).
        for _, ov in self._matched_owner_overrides(filename, owners):
            edge_target = (filename, targets[0] if targets else MODULE_NODE)
            cache, ov_discover = self._apply_override(
                ov,
                inputs=inputs,
                absent=absent,
                dists=dists,
                env=env,
                tools=tools,
                cache=cache,
                extra_edges=extra_edges,
                edge_owner=edge_target,
                provenance=provenance,
            )
            if ov_discover is not None:
                discover = ov_discover

        if discover:
            edge_tuples = {k: tuple(v) for k, v in extra_edges.items()}
            discovered, disc_prov = self.compute_closure(
                filename, targets, extra_edges=edge_tuples or None, record_paths=record_paths
            )
            inputs.update(discovered)
            if provenance is not None:
                for rel, chain in disc_prov.items():
                    provenance[rel] = chain
        elif extra_edges:
            self._expand_non_discovered_edges(extra_edges, inputs, provenance=provenance)

        for dname in dists:
            for item_path in self._distributions[dname].inputs:
                inputs.add(item_path)
                if provenance is not None:
                    provenance.setdefault(item_path, [f"distribution:{dname}"])

        if len(inputs) + len(absent) > MAX_INPUT_PATHS:
            raise DeclarationError("effective declaration exceeds 100000 paths")

        scope = ResolvedScope(
            inputs=tuple(sorted(inputs)),
            absent=tuple(sorted(absent)),
            distributions=tuple(sorted(dists)),
            env=tuple(sorted(env)),
            tools=tuple(sorted(tools)),
            cache=cache,
        )
        if not record_paths:
            self._item_scope_cache[cache_key] = scope
        return scope, provenance or {}

    def resolve_file_union(
        self, filename: str, *, record_paths: bool = False
    ) -> tuple[ResolvedScope, dict[str, list[str]]]:
        """Union of discovered scopes across all definitions in filename (for collection/pool)."""
        if not record_paths and filename in self._file_union_cache:
            return self._file_union_cache[filename], {}
        if filename in self._file_defs_cache:
            all_defs = self._file_defs_cache[filename]
        else:
            summ = self.summary(filename)
            all_defs = (
                tuple(sorted(k for k in summ.defs if k != MODULE_NODE)) if summ is not None else ()
            )
            self._file_defs_cache[filename] = all_defs
        inputs: set[str] = {filename}
        absent: set[str] = set()
        dists: set[str] = set()
        env: set[str] = set()
        tools: set[str] = set()
        cache = True
        extra_edges: dict[tuple[str, str], list[str]] = {}
        non_discovered_edges: dict[tuple[str, str], list[str]] = {}
        provenance: dict[str, list[str]] | None = (
            {filename: [f"{filename}::{MODULE_NODE}"]} if record_paths else None
        )

        file_ov = self._override_for(filename, None)
        cache, file_discover = self._apply_override(
            file_ov,
            inputs=inputs,
            absent=absent,
            dists=dists,
            env=env,
            tools=tools,
            cache=cache,
            extra_edges=extra_edges,
            edge_owner=(filename, MODULE_NODE),
            provenance=provenance,
        )
        if file_discover is False and file_ov is not None and file_ov.edges:
            non_discovered_edges.setdefault((filename, MODULE_NODE), []).extend(file_ov.edges)

        discover_any = file_discover is not False
        for (ov_file, ov_def), ov in self.config.overrides.items():
            if ov_file == filename and ov_def is not None:
                if ov.telescoped is False:
                    continue
                cache, def_discover = self._apply_override(
                    ov,
                    inputs=inputs,
                    absent=absent,
                    dists=dists,
                    env=env,
                    tools=tools,
                    cache=cache,
                    extra_edges=extra_edges,
                    edge_owner=(filename, ov_def),
                    provenance=provenance,
                )
                eff_ov_discover = (
                    def_discover
                    if def_discover is not None
                    else (file_discover if file_discover is not None else True)
                )
                if eff_ov_discover:
                    discover_any = True
                elif ov.edges:
                    non_discovered_edges.setdefault((filename, ov_def), []).extend(ov.edges)

        if non_discovered_edges:
            self._expand_non_discovered_edges(non_discovered_edges, inputs, provenance=provenance)

        if discover_any:
            # Keep every def whose effective discover policy is True (even if telescoped=False
            # in config, because an inner literal marker `telescoped=True` can override it,
            # guaranteeing pool is always a superset of every case_unit).
            active_defs = []
            for d in all_defs:
                parts = d.split(".")
                eff_discover = file_discover if file_discover is not None else True
                for depth in range(1, len(parts) + 1):
                    prefix = ".".join(parts[:depth])
                    ov = self._override_for(filename, prefix)
                    if ov is not None and ov.discover is not None:
                        eff_discover = ov.discover
                if eff_discover:
                    active_defs.append(d)
            if active_defs or file_discover is not False:
                # Also seed <module> (when file discovery is active) and any extra_edges owners
                # so imported test aliases and class overrides stay inside the pool superset.
                seeds = ([MODULE_NODE] if file_discover is not False else []) + [
                    d for d in active_defs if d != MODULE_NODE
                ]
                for _, owner_def in extra_edges:
                    if owner_def not in seeds:
                        seeds.append(owner_def)
                edge_tuples = {k: tuple(v) for k, v in extra_edges.items()}
                discovered, disc_prov = self.compute_closure(
                    filename,
                    tuple(seeds),
                    extra_edges=edge_tuples or None,
                    record_paths=record_paths,
                )
                inputs.update(discovered)
                if provenance is not None:
                    for rel, chain in disc_prov.items():
                        provenance[rel] = chain

        for dname in dists:
            for item_path in self._distributions[dname].inputs:
                inputs.add(item_path)
                if provenance is not None:
                    provenance.setdefault(item_path, [f"distribution:{dname}"])

        if len(inputs) + len(absent) > MAX_INPUT_PATHS:
            raise DeclarationError("effective declaration exceeds 100000 paths")

        scope = ResolvedScope(
            inputs=tuple(sorted(inputs)),
            absent=tuple(sorted(absent)),
            distributions=tuple(sorted(dists)),
            env=tuple(sorted(env)),
            tools=tuple(sorted(tools)),
            cache=cache,
        )
        if not record_paths:
            self._file_union_cache[filename] = scope
            if filename not in self._covered_files:
                self._covered_files.add(filename)
                self._snapshot_dirty = True
        return scope, provenance or {}

    def ordinary_routing_for_files(self, files: list[str]) -> dict:
        """Compact per-file/owner routing metadata for ordinary_main mixed-file filtering."""
        file_overrides: dict[str, bool] = {}
        owner_overrides: dict[str, dict[str, list]] = {}
        for filename in files:
            file_ov = self._override_for(filename, None)
            if file_ov is not None and file_ov.telescoped is not None:
                file_overrides[filename] = file_ov.telescoped
            ov_map: dict[str, list] = {}
            for digest, (depth, ov) in self._override_by_owner.get(filename, {}).items():
                if ov.telescoped is not None:
                    ov_map[digest] = [depth, ov.telescoped]
            if ov_map:
                owner_overrides[filename] = ov_map
        return {
            "default_scoped": self.config.default_scoped,
            "file_overrides": file_overrides,
            "owner_overrides": owner_overrides,
        }

    def safe_python_file(self, filename: str) -> tuple[str, ...] | None:
        """Return the validated in-project symlink/regular file chain for ``filename``."""
        return self._safe_symlink_chain(filename)

    def static_neighbors(
        self, node: tuple[str, str]
    ) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...]]:
        """Return cached static ``(python_node_neighbors, raw_edge_inputs)`` for ``node``."""
        return self._static_neighbors(node)

    def resolve_module_file(
        self, mod_name: str, *, importing_file: str | None = None
    ) -> str | None:
        """Resolve an import module name under ``python_roots`` to a project-relative path."""
        return self._resolve_module_file(mod_name, importing_file=importing_file)

    def package_init_files(self, mod_name: str) -> tuple[str, ...]:
        """Return every ancestor package ``__init__.py`` path for ``mod_name``."""
        return self._package_init_files(mod_name)

    def expand_paths(self, items: list[str], label: str = "dependency_graph edge") -> list[str]:
        """Expand project-relative file, directory, or glob patterns under discovery bounds."""
        return self._expanded(items, label)

    def explain(self, target: str) -> dict:
        """Explain discovered dependencies and provenance paths for a file or file::def."""
        filename, def_name = parse_node_ref(target, "deps target", allow_file_only=True)
        if self._safe_symlink_chain(filename) is None:
            raise DeclarationError(
                f"dependency target file does not exist or is excluded: {filename}"
            )
        if def_name is None:
            summ = self.summary(filename)
            defs = (
                tuple(sorted(k for k in summ.defs if k != MODULE_NODE))
                if summ is not None
                else (MODULE_NODE,)
            )
            scope, provenance = self.resolve_file_union(filename, record_paths=True)
            return {
                "target": filename,
                "defs": list(defs),
                "inputs": list(scope.inputs),
                "absent": list(scope.absent),
                "distributions": list(scope.distributions),
                "env": list(scope.env),
                "tools": list(scope.tools),
                "cache": scope.cache,
                "provenance": provenance,
            }
        parts = def_name.split(".")
        owners = [owner_identity(filename, [])]
        for depth in range(1, len(parts) + 1):
            owners.append(owner_identity(filename, parts[:depth]))
        scope, provenance = self.resolve_item(filename, owners, record_paths=True)
        return {
            "target": f"{filename}::{def_name}",
            "defs": [def_name],
            "inputs": list(scope.inputs),
            "absent": list(scope.absent),
            "distributions": list(scope.distributions),
            "env": list(scope.env),
            "tools": list(scope.tools),
            "cache": scope.cache,
            "provenance": provenance,
        }
