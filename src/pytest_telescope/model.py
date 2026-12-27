"""Pre-import declarations and immutable project snapshots."""

import fnmatch
import glob
import hashlib
import io
import json
import os
import posixpath
import stat
import tomllib
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from pathlib import Path, PurePosixPath

from . import markers


class DeclarationError(ValueError):
    def __init__(self, *args, accounting=None):
        super().__init__(*args)
        self._accounting = None
        if accounting is not None:
            self.attach_accounting(accounting)

    @property
    def accounting(self):
        return self._accounting

    def attach_accounting(self, value):
        from .accounting import RefusalAccounting

        if type(value) is not RefusalAccounting or self._accounting is not None:
            raise TypeError("refusal accounting requires one validated immutable value")
        self._accounting = value


class UnsupportedCapability(DeclarationError):
    def __init__(self, capability, message):
        super().__init__(message)
        self.capability = capability


class InfrastructureError(RuntimeError):
    pass


# Every structured result (plan, run result, refusal) is bounded by one configured limit.
DEFAULT_OUTPUT_BYTES = 256 * 1024 * 1024
MAX_CONFIGURED_OUTPUT_BYTES = 2 * 1024 * 1024 * 1024
MAX_INPUT_PATHS = 100_000
MAX_VISITS = 200_000
MAX_CONFIGURED_VISITS = 100_000_000
SCOPE_FIELDS = frozenset({"inputs", "bundles", "distributions", "env", "tools"})


def render_json(value, maximum):
    """Encode bounded public output completely before writing any bytes."""
    output = io.StringIO()
    size = 0
    for chunk in json.JSONEncoder(sort_keys=True, indent=2, allow_nan=False).iterencode(value):
        size += len(chunk.encode("utf-8"))
        if size > maximum:
            raise InfrastructureError(
                f"structured result exceeds the {maximum}-byte output limit; "
                "raise max_output_bytes in [tool.pytest_telescope]"
            )
        output.write(chunk)
    return output.getvalue()


@dataclass
class Unit:
    name: str
    tests: list[str]
    inputs: list[str]
    absent: list[str]
    cache: bool
    distributions: list[str] = field(default_factory=list)
    env: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    tool_links: dict = field(default_factory=dict)


@dataclass
class Manifest:
    root: Path
    raw: bytes
    units: list[Unit | None]
    env: list[str]
    inventory: list[str]
    pytest_args: list[str]
    registry: list[dict]
    declarations: dict[str, Unit]
    defaults: Unit
    source_hashes: dict[str, str]
    suites: list = field(default_factory=list)
    distributions: dict = field(default_factory=dict)
    execution: dict = field(default_factory=dict)
    scoped_files: dict = field(default_factory=dict)
    ordinary_files: dict = field(default_factory=dict)
    pool: Unit | None = None
    tools: dict = field(default_factory=dict)
    # Each Python import origin of the pool that has a source, mapped to its file's scan.
    scans: dict = field(default_factory=dict)
    dep_graph: object = None
    hygiene: object = None
    max_visits: int = MAX_VISITS
    max_output_bytes: int = DEFAULT_OUTPUT_BYTES
    # Admitted entry kinds/link text and ancestor conftest presence captured during load().
    admitted_entries: dict = field(default_factory=dict)
    admitted_conftests: frozenset = field(default_factory=frozenset)

    def item_scope_key(self, item):
        if self.dep_graph is None:
            return ()
        return self.dep_graph.item_scope_key(item["file"], item["owners"])

    @cached_property
    def registry_by_id(self):
        return {row["id"]: row for row in self.registry}

    @cached_property
    def ownership_index(self):
        from .result import ownership_index

        return ownership_index(self.registry)

    @property
    def scope_possible(self):
        """Any scope declaration in the effective structural boundary needs the sandbox."""
        return self.pool is not None


def scoping(row):
    return bool(SCOPE_FIELDS.intersection(row["kwargs"]))


def module_scoped(rows):
    """Only an unconditional module-level scope keeps a whole file off the host."""
    has_module_scope = any(
        row["kind"] == "scope" and not row["owner"] and scoping(row) for row in rows
    )
    if not has_module_scope:
        return False
    return not any(row["kwargs"].get("telescoped") is False for row in rows)


def sequence(value, label):
    if (
        not isinstance(value, list)
        or len(value) > 4096
        or any(not isinstance(item, str) or not item or len(item) > 4096 for item in value)
    ):
        raise DeclarationError(f"{label} requires at most 4096 nonempty strings")
    return value


def environment_names(value):
    names = sequence(value, "env")
    forbidden = {
        "PATH",
        "HOME",
        "TMPDIR",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    }
    if any(
        not name.isidentifier() or name in forbidden or name.startswith("TELESCOPE_")
        for name in names
    ):
        raise DeclarationError(
            "environment names must not override the controlled Python/pytest runtime"
        )
    return sorted(set(names))


def mapping(value, label, allowed=None):
    if not isinstance(value, dict):
        raise DeclarationError(f"{label} must be a table")
    if allowed is not None and set(value) - allowed:
        raise DeclarationError(f"{label} contains unsupported fields")
    return value


def relative(name):
    path = Path(name)
    if len(name) > 4096 or len(path.parts) > 64:
        raise DeclarationError("paths exceed 4096 characters or 64 levels")
    if path.is_absolute() or ".." in path.parts or "\\" in name or "\x00" in name:
        raise DeclarationError("paths must remain project-relative without traversal")
    return path.as_posix()


@contextmanager
def parent_fd(root, name):
    parts = Path(relative(name)).parts
    if not parts:
        raise DeclarationError("a regular input file is required")
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor, parts[-1]
    finally:
        os.close(descriptor)


def regular_bytes(root, name, limit, *, oversize="declared file exceeds its size limit"):
    with parent_fd(root, name) as (directory, leaf):
        descriptor = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise DeclarationError("declared file is not a regular file")
            content = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ):
                raise InfrastructureError("input changed while freezing its snapshot")
            if len(content) > limit:
                raise DeclarationError(oversize)
            return content, before


def canonical_path(name):
    return (
        type(name) is str
        and bool(name)
        and len(name) <= 4096
        and not name.startswith("/")
        and "\\" not in name
        and "\x00" not in name
        and len(PurePosixPath(name).parts) <= 64
        and all(part not in ("", ".", "..") for part in name.split("/"))
    )


class SourceLinkError(InfrastructureError):
    """A leaf-link chain that a view cannot follow to a declared source."""


def _stat_kind(metadata):
    if stat.S_ISLNK(metadata.st_mode):
        return "symlink"
    if stat.S_ISREG(metadata.st_mode):
        return "file"
    if stat.S_ISDIR(metadata.st_mode):
        return "directory"
    return "other"


def _validate_leaf_link(
    origin,
    entry,
    inputs,
    absent,
    tool_links,
    *,
    error_cls,
    scope_error_cls=None,
    dir_error_cls=None,
    pool_tool_links=None,
    deferred_locks=(),
):
    """Follow a non-tool leaf link strictly within ``inputs`` / ``absent`` entries.

    Every hop must be relative, canonical, non-cyclic (at most 64 hops), not a tool
    link, and inside ``inputs``. The chain must terminate at a regular file in
    ``inputs`` or an explicitly absent entry in ``absent`` (never a directory or other
    file type).
    """
    if scope_error_cls is None:
        scope_error_cls = error_cls
    if dir_error_cls is None:
        dir_error_cls = error_cls
    name, seen = origin, set()
    while True:
        kind, text = entry(name)
        if name in tool_links:
            if kind == "deferred":
                raise scope_error_cls("cannot verify the declared frozen-tool project link")
            raise error_cls("leaf symlink target cannot traverse a frozen tool link")
        if pool_tool_links and name in pool_tool_links:
            if kind == "deferred":
                raise scope_error_cls("cannot verify the declared frozen-tool project link")
            if kind != "symlink" or text != pool_tool_links[name]["target"]:
                if error_cls is InfrastructureError:
                    raise error_cls("frozen tool link disagrees with its admitted binding")
                raise scope_error_cls("frozen-tool project link differs from its declaration")
            raise scope_error_cls("project link requires its selected frozen tool")
        if kind == "deferred":
            if name in deferred_locks:
                return
            raise error_cls("leaf symlink target must be a regular file or explicitly absent")
        if kind in {"file", "absent"}:
            return
        if kind == "directory":
            raise dir_error_cls("symlink directories are unsupported")
        if kind != "symlink":
            raise error_cls("leaf symlink target must be a regular file or explicitly absent")
        if name in seen or len(seen) >= 64:
            raise error_cls("cyclic or overly deep leaf symlink chain")
        if not text or "\x00" in text or Path(text).is_absolute():
            raise error_cls("leaf symlinks must use relative targets")
        seen.add(name)
        target = posixpath.normpath(posixpath.join(posixpath.dirname(name), text))
        if not canonical_path(target):
            raise scope_error_cls("project link requires its selected frozen tool")
        if target in absent:
            if target in inputs:
                raise error_cls("leaf symlink target cannot be both declared and absent")
            target_kind, _ = entry(target)
            if target_kind != "absent":
                raise error_cls("expected-absent symlink target is present")
            return
        if target not in inputs:
            raise scope_error_cls("declare a symlink's target or its expected absence explicitly")
        name = target


def _admit_entries(root, pool, *, lock_paths=()):
    """Capture each pool member's kind and raw link text once without following links."""
    admitted = {}
    deferred = set(pool.tool_links) | set(lock_paths)
    for name in pool.inputs:
        try:
            with parent_fd(root, name) as (directory, leaf):
                metadata = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                kind = _stat_kind(metadata)
                target = os.readlink(leaf, dir_fd=directory) if kind == "symlink" else None
        except OSError as exc:
            if name in deferred:
                # Defer missing or unstatable frozen-tool locks and links to their
                # canonical validators (tool_capture._pins / _validate_scope_records).
                admitted[name] = ("deferred", None)
                continue
            raise InfrastructureError("cannot verify declared input during admission") from exc
        admitted[name] = (kind, target)
    for name in pool.absent:
        admitted.setdefault(name, ("absent", None))
    return admitted


def _admit_conftests(root, files):
    """Record existing ancestor conftest.py files across all files that may run scoped."""
    found = set()
    seen_dirs = set()
    for filename in files:
        for parent in (root / filename).parents:
            if not parent.is_relative_to(root) or parent in seen_dirs:
                break
            seen_dirs.add(parent)
            conftest = parent / "conftest.py"
            if conftest.is_file():
                found.add(conftest.relative_to(root).as_posix())
    return frozenset(found)


def _validate_pool_links(pool, admitted_entries, *, lock_paths=()):
    """Reject initially undeclared non-tool leaf-link targets across mixed or scoped files."""
    inputs, absent = set(pool.inputs), set(pool.absent)
    for name in pool.inputs:
        if name in pool.tool_links:
            continue
        if name in lock_paths and admitted_entries[name][0] == "deferred":
            continue
        if admitted_entries[name][0] == "symlink":
            _validate_leaf_link(
                name,
                admitted_entries.__getitem__,
                inputs,
                absent,
                pool.tool_links,
                error_cls=DeclarationError,
                dir_error_cls=lambda message: UnsupportedCapability("project:links", message),
                deferred_locks=lock_paths,
            )


def follow_source(origin, entry, inputs, absent, tool_links):
    """Return the regular file that a Python origin's leaf-link chain reaches in a view.

    ``entry(name)`` returns the kind of a view member and, for a symlink, its target text.
    None means the origin has no source: a directory, or a dangling link to a declared
    expected-absent path. A chain the view cannot follow raises ``SourceLinkError``.
    """
    name, seen = origin, set()
    while True:
        kind, text = entry(name)
        if kind != "symlink":
            return name if kind == "file" else None
        if name in seen or len(seen) >= 64:
            raise SourceLinkError("cyclic frozen declaration source link")
        if name in tool_links:
            raise SourceLinkError("a tool link is not a project declaration source")
        seen.add(name)
        target = posixpath.normpath(posixpath.join(posixpath.dirname(name), text))
        if not canonical_path(target) or target not in inputs:
            # A supported dangling leaf remains absent, never an authentication source.
            if canonical_path(target) and target in absent:
                return None
            raise SourceLinkError("frozen declaration source link escaped its view")
        name = target


class StaticDiscovery:
    """One parse budget over test files and declared Python sources, shared by plan and run.

    Static discovery reads and parses each distinct regular file once; its bytes and AST
    nodes count once. Literal marker calls count once per import origin, because a
    leaf-link alias authenticates its own records, which relabel the single parse. A run
    verifies each file's frozen copy once per invocation, so an alias costs relabeling only.
    """

    def __init__(self, root, *, dep_graph=None):
        self.root = root
        self.dep_graph = dep_graph
        self.files = {}
        self.origins = set()
        self.source = self.nodes = self.markers = 0

    def _charge_budgets(self, byte_size, nodes):
        self.source += byte_size
        if self.source > markers.MAX_TOTAL_SOURCE:
            raise DeclarationError(
                "Python source for static discovery exceeds the "
                f"{markers.size_text(markers.MAX_TOTAL_SOURCE)} total budget"
            )
        self.nodes += nodes
        if self.nodes > markers.MAX_TOTAL_NODES:
            raise DeclarationError(
                "Python syntax for static discovery exceeds the total budget of "
                f"{markers.MAX_TOTAL_NODES:,} AST nodes"
            )

    def scan(self, name):
        found = self.files.get(name)
        if found is not None:
            return found
        if self.dep_graph is not None:
            cached = self.dep_graph.cached_marker_scan(name)
            if cached is not None:
                sha, byte_size, nodes, depth, rows = cached
                if (
                    0 <= byte_size <= markers.MAX_SOURCE
                    and 0 < nodes <= markers.MAX_NODES
                    and 0 <= depth <= markers.MAX_DEPTH
                    and len(rows) <= markers.MAX_MARKERS
                ):
                    self._charge_budgets(byte_size, nodes)
                    found = self.files[name] = markers.Scan(name, sha, rows)
                    return found
        try:
            content, _ = regular_bytes(
                self.root, name, markers.MAX_SOURCE, oversize=markers.oversize_message()
            )
        except DeclarationError as exc:
            raise DeclarationError(f"{exc}: {name}") from exc
        byte_size = len(content)
        sha = hashlib.sha256(content).hexdigest()
        if self.dep_graph is not None:
            hit = self.dep_graph.lookup_cached_summary_for_markers(name, sha)
            if hit is not None:
                nodes, depth, rows = hit
                if (
                    0 < nodes <= markers.MAX_NODES
                    and 0 <= depth <= markers.MAX_DEPTH
                    and len(rows) <= markers.MAX_MARKERS
                ):
                    self.dep_graph.record_discovered_file(name, sha, byte_size, nodes, depth, rows)
                    self._charge_budgets(byte_size, nodes)
                    found = self.files[name] = markers.Scan(name, sha, rows)
                    return found
        if self.source + byte_size > markers.MAX_TOTAL_SOURCE:
            raise DeclarationError(
                "Python source for static discovery exceeds the "
                f"{markers.size_text(markers.MAX_TOTAL_SOURCE)} total budget"
            )
        try:
            tree, nodes_list, parents, max_depth = markers.parse_bounded(content)
            rows = markers.scan_parsed(parents, nodes_list)
        except markers.MarkerError as exc:
            raise DeclarationError(f"{exc}: {name}") from exc
        nodes = len(nodes_list)
        if self.dep_graph is not None:
            self.dep_graph.record_parsed_ast(sha, tree, nodes, max_depth, rows)
            self.dep_graph.attach_marker_rows(name, sha, rows)
            self.dep_graph.record_discovered_file(name, sha, byte_size, nodes, max_depth, rows)
        self._charge_budgets(byte_size, nodes)
        found = self.files[name] = markers.Scan(name, sha, rows)
        return found

    def origin(self, origin, name):
        """Count one import origin of the regular file ``name`` and return its scan."""
        found = self.scan(name)
        if origin not in self.origins:
            self.origins.add(origin)
            self.markers += len(found.rows)
            if self.markers > markers.MAX_MARKERS:
                raise DeclarationError(
                    "static discovery exceeds the total budget of "
                    f"{markers.MAX_MARKERS:,} literal telescope marker calls"
                )
        return found

    def live_entry(self, name):
        """A pool member's kind and link text, without following links or replaced parents."""
        with parent_fd(self.root, name) as (directory, leaf):
            metadata = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISLNK(metadata.st_mode):
                return "symlink", os.readlink(leaf, dir_fd=directory)
        if stat.S_ISREG(metadata.st_mode):
            return "file", None
        return "directory" if stat.S_ISDIR(metadata.st_mode) else "other", None

    def pool(self, pool, *, entries=None):
        """Scan every Python origin that a scoped view of ``pool`` could authenticate."""
        scans = {}
        entry = self.live_entry if entries is None else entries.__getitem__
        inputs, absent = set(pool.inputs), set(pool.absent)
        for origin in pool.inputs:
            if not origin.endswith(".py") or origin in pool.tool_links:
                continue
            try:
                name = follow_source(origin, entry, inputs, absent, pool.tool_links)
            except SourceLinkError:
                # Every view containing this origin refuses before authenticating it.
                continue
            if name is not None:
                scans[origin] = self.origin(origin, name)
        return scans


EXCLUDED = {
    ".git",
    ".hg",
    ".svn",
    ".pytest-telescope",
    ".pytest_cache",
    "__pycache__",
    ".venv",
    "venv",
}


def excluded_path(name, excluded=()):
    return bool(set(Path(name).parts) & EXCLUDED) or any(
        name == path or name.startswith(path + "/") for path in excluded
    )


def excluded_namespace(root, name, excluded=(), memo=None):
    """Apply the same environment boundary to explicit and discovered inputs.

    `memo` keeps each ancestor directory's verdict across the names of one declaration
    set, so a shared ancestor is examined once.
    """
    if excluded_path(name, excluded):
        return True
    parts = Path(name).parts
    linked = False
    for depth in range(1, len(parts) + 1):
        directory = "/".join(parts[:depth])
        known = None if memo is None else memo.get(directory)
        if known is None:
            known = _environment_directory(root, directory, linked)
            if memo is not None:
                memo[directory] = known
        linked, environment = known
        if environment:
            return True
    return False


def _environment_directory(root, directory, linked):
    """Whether `directory` is reached through a link, and whether it is an environment.

    Uses checks that report an unsearchable path as absent rather than raising.
    """
    path = os.path.join(root, directory)
    config = os.path.join(path, "pyvenv.cfg")
    linked = linked or os.path.islink(path)
    if linked and (os.path.isfile(config) or conda_environment(path)):
        # An environment reached through a link: never read through the link.
        return linked, True
    if conda_environment(path, follow=False):
        return linked, True
    if os.path.lexists(config):
        regular_bytes(root, directory + "/pyvenv.cfg", 65536)
        return linked, True
    return linked, False


def conda_environment(directory, *, follow=True):
    """A conda-style environment, which has no pyvenv.cfg, is marked by `conda-meta`."""
    records = os.path.join(directory, "conda-meta")
    if follow:
        return os.path.isdir(records)
    return not os.path.islink(records) and os.path.isdir(records)


def walk_bounded(
    root,
    start,
    *,
    prune=True,
    include_hidden=False,
    excluded=(),
    budget=None,
    max_visits=MAX_VISITS,
):
    pending = [start]
    if budget is None:
        budget = [0]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                budget[0] += 1
                if budget[0] > max_visits:
                    raise DeclarationError(f"filesystem discovery exceeds {max_visits} entries")
                path = Path(entry.path)
                name = path.relative_to(root).as_posix()
                relative(name)
                if excluded_path(name, excluded):
                    continue
                if entry.is_dir(follow_symlinks=False) and conda_environment(path, follow=False):
                    continue
                if entry.is_dir(follow_symlinks=False) and os.path.lexists(path / "pyvenv.cfg"):
                    regular_bytes(root, name + "/pyvenv.cfg", 65536)
                    continue
                yield path
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)


def glob_match(name, pattern):
    names, patterns = Path(name).parts, Path(pattern).parts

    @lru_cache(maxsize=4096)
    def match(i, j):
        if j == len(patterns):
            return i == len(names)
        if patterns[j] == "**":
            return match(i, j + 1) or (i < len(names) and match(i + 1, j))
        return i < len(names) and fnmatch.fnmatchcase(names[i], patterns[j]) and match(i + 1, j + 1)

    return match(0, 0)


def _glob_anchor(root, name, excluded, budget, max_visits):
    """Validate the literal directory prefix without following directory symlinks."""
    anchor = root
    for part in Path(name).parts:
        if glob.has_magic(part):
            break
        anchor = anchor / part
        budget[0] += 1
        if budget[0] > max_visits:
            raise DeclarationError(f"filesystem discovery exceeds {max_visits} entries")
        rel = anchor.relative_to(root).as_posix()
        if excluded_path(rel, excluded):
            return None
        try:
            if not stat.S_ISDIR(anchor.lstat().st_mode):
                return None
        except (FileNotFoundError, NotADirectoryError):
            return None
        if conda_environment(anchor, follow=False):
            return None
        if os.path.lexists(anchor / "pyvenv.cfg"):
            regular_bytes(root, rel + "/pyvenv.cfg", 65536)
            return None
    return anchor


def expand(
    root,
    names,
    label,
    *,
    missing=False,
    excluded=(),
    budget=None,
    tool_links=None,
    max_visits=MAX_VISITS,
    scan_cache=None,
):
    found = set()
    if budget is None:
        budget = [0]
    if scan_cache is None:
        scan_cache = {}

    def scanned(start, *, include_hidden=False):
        key = (start.relative_to(root).as_posix(), include_hidden)
        if key not in scan_cache:
            scan_cache[key] = tuple(
                walk_bounded(
                    root,
                    start,
                    include_hidden=include_hidden,
                    excluded=excluded,
                    budget=budget,
                    max_visits=max_visits,
                )
            )
            yield from scan_cache[key]
        else:
            for path in scan_cache[key]:
                # Reusing directory reads does not make another pattern's work free.
                budget[0] += 1
                if budget[0] > max_visits:
                    raise DeclarationError(f"filesystem discovery exceeds {max_visits} entries")
                yield path

    memo = {}
    for name in sequence(names, label):
        name = relative(name)
        if excluded_namespace(root, name, excluded, memo):
            raise DeclarationError("metadata, cache and host environments are not project inputs")
        if name == ".":
            raise DeclarationError("declare project subdirectories or files, not the checkout root")
        if not missing and tool_links:
            from .tool_context import linked_input

            linked = linked_input(name, tool_links)
            if linked is not None:
                found.add(linked)
                continue
        if missing:
            if glob.has_magic(name):
                raise DeclarationError("expected-absent paths cannot contain globs")
            if os.path.lexists(root / name):
                raise DeclarationError("an expected-absent input exists")
            if not (root / name).parent.resolve().is_relative_to(root):
                raise DeclarationError("expected-absent path escapes project root")
            found.add(name)
            continue
        if glob.has_magic(name):
            anchor = _glob_anchor(root, name, excluded, budget, max_visits)
            walked = () if anchor is None else scanned(anchor, include_hidden=True)
            if anchor is not None and anchor != root:
                walked = _with_first(anchor, walked)
            candidates = (
                path for path in walked if glob_match(path.relative_to(root).as_posix(), name)
            )
        else:
            path = root / name
            if not os.path.lexists(path):
                raise DeclarationError(f"missing {label}; declare expected absence explicitly")
            candidates = [path]
        for candidate in candidates:
            paths = scanned(candidate) if candidate.is_dir() and not candidate.is_symlink() else ()
            for selected in _with_first(candidate, paths):
                rel = selected.relative_to(root).as_posix()
                if excluded_path(rel, excluded):
                    raise DeclarationError("repository metadata and cache are not project inputs")
                if tool_links and rel in tool_links:
                    found.add(rel)
                    continue
                if not selected.resolve(strict=False).is_relative_to(root):
                    raise DeclarationError("input symlink escapes project root")
                if any(
                    parent.is_symlink()
                    for parent in selected.parents
                    if parent != root and parent.is_relative_to(root)
                ):
                    raise UnsupportedCapability(
                        "project:links", "symlink directories are unsupported"
                    )
                if selected.is_symlink() and Path(os.readlink(selected)).is_absolute():
                    raise DeclarationError("leaf symlinks must use relative targets")
                if selected.is_symlink() and selected.is_dir():
                    raise UnsupportedCapability(
                        "project:links", "symlink directories are unsupported"
                    )
                if not (selected.is_file() or selected.is_dir() or selected.is_symlink()):
                    raise DeclarationError(
                        "inputs must be regular files, directories, or leaf symlinks"
                    )
                found.add(rel)
                if len(found) > MAX_INPUT_PATHS:
                    raise DeclarationError("expanded declarations exceed 100000 paths")
    return sorted(found)


def _with_first(first, rest):
    yield first
    yield from rest


REMOVED_SETTINGS = {
    "runtime": "runtime profiles were removed; scoped tests use the invoking interpreter "
    "and environment read-only",
    "python": "Python source lookup profiles were removed; give child interpreters an "
    "explicit PYTHONPATH",
}


def load(
    root,
    *,
    cache_dir=None,
    dep_graph_cache_dir=None,
    suite_names=None,
    structural_files=None,
    use_dep_cache=True,
):
    from . import dep_graph as dep_graph_mod
    from . import hygiene as hygiene_mod
    from . import tool_context

    root = Path(root).resolve()
    excluded = set()
    budget = [0]
    cache = None
    if cache_dir is not None:
        cache = Path(cache_dir).resolve()
        if cache == root:
            raise DeclarationError("cache directory cannot be the project root")
        if cache.is_relative_to(root):
            excluded.add(cache.relative_to(root).as_posix())
    try:
        raw, _ = regular_bytes(root, "pyproject.toml", 1_048_576)
        data = tomllib.loads(raw.decode())
    except (OSError, UnicodeError, tomllib.TOMLDecodeError, RecursionError) as exc:
        raise DeclarationError("cannot read valid project pyproject.toml") from exc
    tool = mapping(data.get("tool", {}), "tool")
    spec = mapping(tool.get("pytest_telescope", {}), "pytest_telescope")
    if "targets" in spec:
        raise DeclarationError(
            "central targets are unsupported; migrate inputs to literal pytest.mark.telescope markers"
        )
    for name, message in REMOVED_SETTINGS.items():
        if name in spec:
            raise DeclarationError(message)
    mapping(
        spec,
        "pytest_telescope",
        {
            "defaults",
            "bundles",
            "test_roots",
            "env",
            "suites",
            "distributions",
            "execution",
            "tools",
            "max_visits",
            "max_output_bytes",
            "dependency_graph",
            "hygiene",
        },
    )
    raw_dep_graph = spec.get("dependency_graph")
    config_dg_cache = raw_dep_graph.get("cache_dir") if isinstance(raw_dep_graph, dict) else None
    resolved_dg_cache, extra_dg_excluded = dep_graph_mod.resolve_dep_graph_cache_path(
        root,
        cache_dir=cache,
        config_cache_dir=config_dg_cache,
        dep_graph_cache_dir=dep_graph_cache_dir,
    )
    excluded.update(extra_dg_excluded)
    max_visits = spec.get("max_visits", MAX_VISITS)
    if type(max_visits) is not int or not 1 <= max_visits <= MAX_CONFIGURED_VISITS:
        raise DeclarationError("max_visits must be an integer from 1 to 100000000")
    max_output_bytes = spec.get("max_output_bytes", DEFAULT_OUTPUT_BYTES)
    if (
        type(max_output_bytes) is not int
        or not 1 <= max_output_bytes <= MAX_CONFIGURED_OUTPUT_BYTES
    ):
        raise DeclarationError(
            f"max_output_bytes must be an integer from 1 to {MAX_CONFIGURED_OUTPUT_BYTES}"
        )
    tool_definitions = tool_context.registrations(spec.get("tools", {}))
    tool_links = {}
    bundles = mapping(spec.get("bundles", {}), "bundles")
    if len(bundles) > 256 or any(not name or len(name) > 128 for name in bundles):
        raise DeclarationError("declare at most 256 bundles with names of 1 to 128 characters")
    resolved, active, depths = {}, set(), {}
    expansions = {}
    scan_cache = {}

    def expanded(names, label, *, missing=False):
        names = sequence(names, label)
        found = set()
        for name in names:
            key = (name, missing)
            if key not in expansions:
                # Cache successes only, so missing literals retain this caller's label.
                expansions[key] = expand(
                    root,
                    [name],
                    label,
                    missing=missing,
                    excluded=excluded,
                    budget=budget,
                    tool_links=tool_links,
                    max_visits=max_visits,
                    scan_cache=scan_cache,
                )
            found.update(expansions[key])
            if len(found) > MAX_INPUT_PATHS:
                raise DeclarationError("expanded declarations exceed 100000 paths")
        return sorted(found)

    from .execution import result_store_url, rootfs_settings, worker_count
    from .execution import suites as parse_suites
    from .project_metadata import load_distributions

    configured_suites = parse_suites(root, spec, suite_names)
    raw_suites_table = spec.get("suites")
    all_suite_names = (
        frozenset({"default"})
        if raw_suites_table is None
        else frozenset(mapping(raw_suites_table, "suites"))
    )
    hygiene_config = hygiene_mod.parse_hygiene_config(
        root,
        spec.get("hygiene"),
        all_suite_names=all_suite_names,
        excluded=excluded,
    )
    overrides = mapping({} if structural_files is None else structural_files, "structural_files")
    if set(overrides) - {suite.name for suite in configured_suites}:
        raise DeclarationError("structural_files keys must name selected configured suites")
    for suite in configured_suites:
        if suite.name not in overrides:
            continue
        names = sequence(overrides[suite.name], "structural_files")
        if len(names) != len(set(names)):
            raise DeclarationError("structural_files cannot contain duplicate paths")
        memo = {}
        for name in names:
            if (
                relative(name) != name
                or not name.endswith(".py")
                or len(name.encode()) > 4096
                or any(ord(char) < 32 for char in name)
                or excluded_namespace(root, name, excluded, memo)
            ):
                raise DeclarationError(
                    "structural_files requires canonical project-relative Python test files"
                )
            try:
                with parent_fd(root, name) as (directory, leaf):
                    metadata = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                    if not stat.S_ISREG(metadata.st_mode):
                        raise DeclarationError(
                            "structural_files requires regular files without symlinks"
                        )
            except OSError as exc:
                raise DeclarationError(
                    "structural_files requires existing regular files without symlink ancestors"
                ) from exc
        suite.structural_files = sorted(names)
    execution = spec.get("execution", {})
    worker_count(execution)
    result_store_url(execution)
    configured_rootfs, _ = rootfs_settings(execution, root=root)
    distributions = load_distributions(root, spec.get("distributions", {}), expanded)
    pending_inputs = []

    def declaration(item, label, *, allow_telescoped=False):
        allowed = {"inputs", "bundles", "absent", "cache", "distributions", "env", "tools"}
        if allow_telescoped:
            allowed.add("telescoped")
        item = mapping(item, label, allowed)
        if allow_telescoped and "telescoped" in item and type(item["telescoped"]) is not bool:
            raise DeclarationError("telescoped must be a boolean")
        # Expand after structural discovery establishes the potential tool bindings.
        # A function may inherit the tool owning one of its project directory links.
        inputs = sorted(set(sequence(item.get("inputs", []), label + " inputs")))
        dependencies = []
        absent = set(expanded(item.get("absent", []), label + " absence", missing=True))
        metadata = set(sequence(item.get("distributions", []), "distributions"))
        selected_tools = set(sequence(item.get("tools", []), "tools"))
        env = set(environment_names(item.get("env", [])))
        if selected_tools - tool_definitions.keys():
            raise DeclarationError("unknown frozen tool")
        if metadata - distributions.keys():
            raise DeclarationError("unknown local distribution")
        for dependency in sequence(item.get("bundles", []), "bundle references"):
            child = bundle(dependency)
            dependencies.append(child)
            absent.update(child.absent)
            metadata.update(child.distributions)
            selected_tools.update(child.tools)
            env.update(child.env)
        if type(item.get("cache", True)) is not bool:
            raise DeclarationError("cache must be a boolean")
        if len(inputs) + len(absent) > MAX_INPUT_PATHS:
            raise DeclarationError("effective declaration exceeds 100000 paths")
        unit = Unit(
            label,
            [],
            [],
            sorted(absent),
            item.get("cache", True),
            sorted(metadata),
            env=sorted(env),
            tools=sorted(selected_tools),
        )
        # Dependencies are appended first by bundle(), so resolution below is
        # topological. Only this declaration's own raw patterns are expanded.
        pending_inputs.append((unit, inputs, dependencies))
        return unit

    def bundle(name):
        if name not in bundles:
            raise DeclarationError("unknown dependency bundle")
        if name in active:
            raise DeclarationError("dependency bundle cycle")
        if len(active) >= 32:
            raise DeclarationError("bundle nesting exceeds 32 levels")
        if name not in resolved:
            active.add(name)
            mapping(
                bundles[name],
                "bundle",
                {"inputs", "bundles", "absent", "distributions", "env", "tools"},
            )
            resolved[name] = declaration(bundles[name], "bundle " + name)
            depth = 1 + max((depths[dep] for dep in bundles[name].get("bundles", [])), default=0)
            if depth > 32:
                raise DeclarationError("bundle nesting exceeds 32 levels")
            depths[name] = depth
            active.remove(name)
        return resolved[name]

    for name in bundles:
        bundle(name)
    defaults = declaration(spec.get("defaults", {}), "defaults")
    dep_graph_config = dep_graph_mod.parse_config(
        root,
        spec.get("dependency_graph"),
        bundles=bundles,
        distributions=distributions,
        tool_definitions=tool_definitions,
        suites=configured_suites,
        excluded=excluded,
    )
    global_env = environment_names(spec.get("env", []))
    inventory = set()
    for suite in configured_suites:
        members = set()
        suite_root = (root / suite.root).resolve()
        for name in suite.test_roots:
            if excluded_namespace(root, name, excluded):
                raise DeclarationError("test_roots cannot expose excluded namespaces")
            path = root / name
            if (
                not path.exists()
                or any(
                    (root / Path(*Path(name).parts[:depth])).is_symlink()
                    for depth in range(1, len(Path(name).parts) + 1)
                )
                or not path.resolve().is_relative_to(suite_root)
            ):
                raise DeclarationError("test_roots require existing project files or directories")
            candidates = (
                walk_bounded(root, path, excluded=excluded, budget=budget, max_visits=max_visits)
                if path.is_dir()
                else [path]
            )
            for candidate in candidates:
                if candidate.is_dir():
                    continue
                filename = candidate.relative_to(root).as_posix()
                if not any(glob_match(filename, pattern) for pattern in suite.include) or any(
                    glob_match(filename, pattern) for pattern in suite.exclude
                ):
                    continue
                if not any(
                    fnmatch.fnmatchcase(candidate.name, pattern) for pattern in suite.patterns
                ):
                    continue
                if candidate.is_symlink() or not candidate.resolve().is_relative_to(suite_root):
                    raise DeclarationError("test source must be a regular project file")
                members.add(filename)
                if len(members) > 100_000:
                    raise DeclarationError("test inventory exceeds 100000 files")
        if suite.structural_files is not None:
            if set(suite.structural_files) - members:
                raise DeclarationError("structural_files cannot widen configured suite membership")
            members = set(suite.structural_files)
        suite.inventory = sorted(members)
        inventory.update(members)
        if len(inventory) > 100_000:
            raise DeclarationError("test inventory exceeds 100000 files")
    addopts = [*configured_suites[0].config_args, *configured_suites[0].args]
    registry, declarations, hashes = [], {}, {"pyproject.toml": hashlib.sha256(raw).hexdigest()}
    for suite in configured_suites:
        hashes[suite.config] = hashlib.sha256(suite.raw).hexdigest()
    for distribution in distributions.values():
        hashes.update(distribution.source_hashes)
    graph = (
        dep_graph_mod.DependencyGraph(
            root,
            dep_graph_config,
            cache_dir=cache,
            dep_graph_cache_dir=resolved_dg_cache,
            excluded=excluded,
            budget=budget,
            max_visits=max_visits,
            expanded_fn=expanded,
            bundles={},
            distributions=distributions,
            use_cache=use_dep_cache,
        )
        if dep_graph_config is not None
        else None
    )
    try:
        if graph is not None:
            graph.preload_cache(inventory)
        # Test files and, below, the pool's declared Python sources share one parse budget.
        discovery = StaticDiscovery(root, dep_graph=graph)
        for filename in sorted(inventory):
            scan = discovery.origin(filename, filename)
            found = markers.label(scan.rows, filename)
            hashes[filename] = scan.sha256
            registry.extend(found)
            for row in found:
                declarations[row["id"]] = declaration(
                    row["kwargs"], row["id"], allow_telescoped=True
                )
        rows_by_file = {}
        for row in registry:
            rows_by_file.setdefault(row["file"], []).append(row)

        potential_files = {
            filename for filename, rows in rows_by_file.items() if any(scoping(row) for row in rows)
        }
        if dep_graph_config is not None:
            potential_files.update(inventory)
        needed_tools = set(defaults.tools) if potential_files else set()
        for row in registry:
            if row["file"] in potential_files:
                needed_tools.update(declarations[row["id"]].tools)
        if dep_graph_config is not None:
            for (ov_file, _), ov in dep_graph_config.overrides.items():
                if ov_file in potential_files:
                    needed_tools.update(ov.tools)
                    for bname in ov.bundles:
                        needed_tools.update(resolved[bname].tools)
        tools = tool_context.load_selected(
            root, tool_definitions, needed_tools, rootfs_configured=configured_rootfs is not None
        )
        tool_links = tool_context.project_links(tools, sorted(tools))
        for unit, inputs, dependencies in pending_inputs:
            effective = set(expanded(inputs, "inputs"))
            for dependency in dependencies:
                effective.update(dependency.inputs)
            for name in unit.distributions:
                effective.update(distributions[name].inputs)
            if len(effective) + len(unit.absent) > MAX_INPUT_PATHS:
                raise DeclarationError("effective declaration exceeds 100000 paths")
            unit.inputs = sorted(effective)
        if graph is not None:
            graph.set_scope_metadata(resolved, distributions)
        for tool in tools.values():
            hashes[tool.registration["manifest"]] = hashlib.sha256(tool.raw).hexdigest()

        # Validate statically certain inheritance before an ordinary body can run.
        # Parameter siblings are alternatives: only this parameter plus unconditional
        # enclosing declarations are known to coexist before actual collection.
        for row in registry:
            if graph is None and row["kwargs"].get("telescoped") is True and not scoping(row):
                raise DeclarationError(
                    "telescoped=True requires [tool.pytest_telescope.dependency_graph] enabled = true"
                    " or explicit scope fields"
                )
            selected_tools = set(defaults.tools)
            env = set(global_env) | set(defaults.env)
            scoped = False
            for ancestor in rows_by_file[row["file"]]:
                if ancestor is row or (
                    ancestor["kind"] in {"scope", "decorator"}
                    and row["owner"][: len(ancestor["owner"])] == ancestor["owner"]
                ):
                    unit = declarations[ancestor["id"]]
                    selected_tools.update(unit.tools)
                    env.update(unit.env)
                    scoped = scoped or scoping(ancestor)
            if scoped:
                tool_context.validate_environment(sorted(env), sorted(selected_tools))
        if graph is not None:
            for (ov_file, _), ov in graph.config.overrides.items():
                if ov.telescoped is False:
                    continue
                ov_tools = set(defaults.tools) | set(ov.tools)
                ov_env = set(global_env) | set(defaults.env) | set(ov.env)
                for bname in ov.bundles:
                    ov_tools.update(resolved[bname].tools)
                    ov_env.update(resolved[bname].env)
                tool_context.validate_environment(sorted(ov_env), sorted(ov_tools))

        def support(files):
            """Every file a scoped case of these files could see, plus its expected absence."""
            inputs = set(files) | set(defaults.inputs)
            absent, metadata = set(defaults.absent), set(defaults.distributions)
            selected_tools = set(defaults.tools)
            env = set(global_env) | set(defaults.env)
            cache = defaults.cache
            for filename in files:
                if graph is not None:
                    resolved_scope, _ = graph.resolve_file_union(filename)
                    inputs.update(resolved_scope.inputs)
                    absent.update(resolved_scope.absent)
                    metadata.update(resolved_scope.distributions)
                    selected_tools.update(resolved_scope.tools)
                    env.update(resolved_scope.env)
                    cache = cache and resolved_scope.cache
                for row in rows_by_file.get(filename, []):
                    unit = declarations[row["id"]]
                    inputs.update(unit.inputs)
                    absent.update(unit.absent)
                    metadata.update(unit.distributions)
                    selected_tools.update(unit.tools)
                    env.update(unit.env)
                    cache = cache and unit.cache
            for name in metadata:
                inputs.update(distributions[name].inputs)
            inputs.update(tool_context.project_inputs(tools, sorted(selected_tools)))
            return inputs, absent, metadata, cache, selected_tools, env

        collections, scoped_files, ordinary_files = [], {}, {}
        pool_inputs, pool_absent, pool_files = set(), set(), set()
        pool_tools = set()
        for suite in configured_suites:
            if graph is not None:
                policies = {
                    name: graph.file_telescoped_policy(name, rows_by_file.get(name, []))
                    for name in suite.inventory
                }
                wholly = [name for name in suite.inventory if policies[name] == "scoped"]
                ordinary_files[suite.name] = [
                    name for name in suite.inventory if policies[name] != "scoped"
                ]
                with_scope = [
                    name for name in suite.inventory if policies[name] in ("scoped", "mixed")
                ]
                graph.mark_ordinary_covered(
                    [name for name in suite.inventory if policies[name] not in ("scoped", "mixed")]
                )
            else:
                wholly = [
                    name for name in suite.inventory if module_scoped(rows_by_file.get(name, []))
                ]
                ordinary_files[suite.name] = [
                    name for name in suite.inventory if name not in wholly
                ]
                with_scope = [
                    name
                    for name in suite.inventory
                    if any(scoping(row) for row in rows_by_file.get(name, []))
                ]
            scoped_files[suite.name] = wholly
            if with_scope:
                pool_files.update(with_scope)
                inputs, absent, _, _, selected_tools, _ = support(with_scope)
                pool_inputs.update(inputs)
                pool_absent.update(absent)
                pool_tools.update(selected_tools)
            if not wholly:
                collections.append(None)
                continue
            inputs, absent, metadata, cache, selected_tools, env = support(wholly)
            collection = Unit(
                suite.name,
                wholly,
                sorted(inputs),
                sorted(absent),
                cache,
                sorted(metadata),
                env=sorted(env),
                tools=sorted(selected_tools),
                tool_links=tool_context.project_links(tools, sorted(selected_tools)),
            )
            collections.append(collection)
        pool = (
            Unit(
                "pool",
                [],
                sorted(pool_inputs),
                sorted(pool_absent),
                True,
                tools=sorted(pool_tools),
                tool_links=tool_context.project_links(tools, sorted(pool_tools)),
            )
            if pool_inputs
            else None
        )
        lock_paths = (
            {row["path"] for name in pool_tools for row in tools[name].document["locks"]}
            if pool is not None
            else set()
        )
        admitted_entries = (
            _admit_entries(root, pool, lock_paths=lock_paths) if pool is not None else {}
        )
        admitted_conftests = _admit_conftests(root, pool_files) if pool is not None else frozenset()
        if pool is not None:
            for collection in collections:
                if collection is not None:
                    collection_locks = {
                        row["path"]
                        for name in collection.tools
                        for row in tools[name].document["locks"]
                    }
                    _validate_scope_records(
                        root,
                        collection,
                        admitted_entries,
                        admitted_conftests,
                        frozen=False,
                        lock_paths=collection_locks,
                        pool_tool_links=pool.tool_links,
                    )
            _validate_pool_links(pool, admitted_entries, lock_paths=lock_paths)
        # Every scoped view is a subset of the pool, so run parses nothing plan has not bounded.
        scans = {} if pool is None else discovery.pool(pool, entries=admitted_entries)
        for scan in scans.values():
            # Freezing refuses a declared source that changed after it was parsed.
            hashes[scan.file] = scan.sha256
    finally:
        if graph is not None:
            graph.close_readers()
    return Manifest(
        root,
        raw,
        collections,
        global_env,
        sorted(inventory),
        addopts,
        registry,
        declarations,
        defaults,
        hashes,
        configured_suites,
        distributions,
        execution,
        scoped_files,
        ordinary_files,
        pool,
        tools,
        scans,
        dep_graph=graph,
        hygiene=hygiene_config,
        max_visits=max_visits,
        max_output_bytes=max_output_bytes,
        admitted_entries=admitted_entries,
        admitted_conftests=admitted_conftests,
    )


def scoped_item(manifest, item):
    """A collected case is scoped when its dependency-graph policy or literal origin scopes it."""
    from .result import ownership_matches

    registry = manifest.registry_by_id
    if not ownership_matches(item, manifest.ownership_index):
        raise InfrastructureError("collected marker ownership disagrees with static declarations")
    if manifest.dep_graph is not None:
        return manifest.dep_graph.item_is_scoped(item, registry)
    rows = [registry[origin] for origin in item["origins"]]
    inner_rows = [row for row in rows if row["owner"]]
    inner_explicit = [row for row in inner_rows if "telescoped" in row["kwargs"]]
    if inner_explicit:
        max_depth = max(len(row["owner"]) for row in inner_explicit)
        deepest = [
            row["kwargs"]["telescoped"] for row in inner_explicit if len(row["owner"]) == max_depth
        ]
        if len(set(deepest)) > 1:
            raise DeclarationError("conflicting telescoped values on the same test owner")
        return deepest[0]
    if any(scoping(row) for row in inner_rows):
        return True
    mod_rows = [row for row in rows if not row["owner"]]
    mod_explicit = [row for row in mod_rows if "telescoped" in row["kwargs"]]
    if mod_explicit:
        vals = [row["kwargs"]["telescoped"] for row in mod_explicit]
        if len(set(vals)) > 1:
            raise DeclarationError("conflicting telescoped values on the same test owner")
        return vals[0]
    return any(scoping(row) for row in mod_rows)


def _validate_scope_records(
    project, unit, records, admitted_conftests, *, frozen, lock_paths=(), pool_tool_links=None
):
    """Validate a case or collection unit against admitted/frozen records without live reads."""
    from .tool_context import validate_environment, validate_project_link_target

    validate_environment(unit.env, unit.tools)
    inputs, absent = set(unit.inputs), set(unit.absent)
    known_tool_links = unit.tool_links if pool_tool_links is None else pool_tool_links
    for test in unit.tests:
        parent = posixpath.dirname(test)
        while True:
            conftest = "conftest.py" if not parent else f"{parent}/conftest.py"
            if conftest in admitted_conftests and conftest not in inputs:
                raise DeclarationError("declare every applicable conftest.py before execution")
            if not parent:
                break
            parent = posixpath.dirname(parent)

    def entry(name):
        if name not in records:
            raise InfrastructureError("case scope was not part of the frozen discovery union")
        value = records[name]
        if type(value) is dict:
            return value["kind"], value.get("target")
        return value

    for name in unit.inputs:
        if name in unit.tool_links:
            if name not in records:
                if frozen:
                    raise InfrastructureError(
                        "case scope was not part of the frozen discovery union"
                    )
                raise DeclarationError("cannot verify the declared frozen-tool project link")
            kind, target = entry(name)
            if kind == "deferred":
                if frozen:
                    raise InfrastructureError(
                        "case scope was not part of the frozen discovery union"
                    )
                raise DeclarationError("cannot verify the declared frozen-tool project link")
            if kind != "symlink":
                if frozen:
                    raise InfrastructureError("frozen tool link record is not a symlink")
                raise DeclarationError("frozen-tool project link differs from its declaration")
            if frozen:
                try:
                    validate_project_link_target(project, unit.tool_links[name], target)
                except DeclarationError as exc:
                    raise InfrastructureError(
                        "frozen tool link disagrees with its admitted binding"
                    ) from exc
            else:
                validate_project_link_target(project, unit.tool_links[name], target)
            continue
        if name in known_tool_links:
            if name not in records:
                if frozen:
                    raise InfrastructureError(
                        "case scope was not part of the frozen discovery union"
                    )
                raise DeclarationError("cannot verify the declared frozen-tool project link")
            kind, target = entry(name)
            if kind == "deferred":
                if frozen:
                    raise InfrastructureError(
                        "case scope was not part of the frozen discovery union"
                    )
                raise DeclarationError("cannot verify the declared frozen-tool project link")
            if frozen and (kind != "symlink" or target != known_tool_links[name]["target"]):
                raise InfrastructureError("frozen tool link disagrees with its admitted binding")
            if not frozen and kind != "symlink":
                raise DeclarationError("frozen-tool project link differs from its declaration")
            raise DeclarationError("project link requires its selected frozen tool")
        if not frozen and name in lock_paths and name in records and entry(name)[0] == "deferred":
            continue
        kind, _ = entry(name)
        if kind == "symlink":
            _validate_leaf_link(
                name,
                entry,
                inputs,
                absent,
                unit.tool_links,
                error_cls=InfrastructureError if frozen else DeclarationError,
                scope_error_cls=DeclarationError,
                dir_error_cls=InfrastructureError
                if frozen
                else lambda message: UnsupportedCapability("project:links", message),
                pool_tool_links=known_tool_links,
                deferred_locks=() if frozen else lock_paths,
            )


def case_unit(manifest, item, suite, *, records=None):
    from . import tool_context

    origins = item["origins"]
    if not scoped_item(manifest, item):
        raise InfrastructureError("an ordinary case has no scoped execution unit")
    inputs = set(manifest.defaults.inputs) | {item["file"]}
    metadata = set(manifest.defaults.distributions)
    absent = set(manifest.defaults.absent)
    env = set(manifest.env) | set(manifest.defaults.env)
    cache = manifest.defaults.cache
    selected_tools = set(manifest.defaults.tools)
    if manifest.dep_graph is not None:
        resolved_scope, _ = manifest.dep_graph.resolve_item(item["file"], item["owners"])
        inputs.update(resolved_scope.inputs)
        absent.update(resolved_scope.absent)
        metadata.update(resolved_scope.distributions)
        selected_tools.update(resolved_scope.tools)
        env.update(resolved_scope.env)
        cache = cache and resolved_scope.cache
    for origin in origins:
        declaration = manifest.declarations[origin]
        inputs.update(declaration.inputs)
        absent.update(declaration.absent)
        metadata.update(declaration.distributions)
        selected_tools.update(declaration.tools)
        env.update(declaration.env)
        cache = cache and declaration.cache
    for name in metadata:
        inputs.update(manifest.distributions[name].inputs)
    inputs.update(tool_context.project_inputs(manifest.tools, sorted(selected_tools)))
    unit = Unit(
        item["case_id"],
        [item["file"]],
        sorted(inputs),
        sorted(absent),
        cache,
        sorted(metadata),
        env=sorted(env),
        tools=sorted(selected_tools),
        tool_links=tool_context.project_links(manifest.tools, sorted(selected_tools)),
    )
    lock_paths = {
        row["path"] for name in selected_tools for row in manifest.tools[name].document["locks"]
    }
    _validate_scope_records(
        manifest.root,
        unit,
        manifest.admitted_entries if records is None else records,
        manifest.admitted_conftests,
        frozen=records is not None,
        lock_paths=lock_paths,
        pool_tool_links=manifest.pool.tool_links if manifest.pool is not None else {},
    )
    return unit


def snapshot(manifest, unit, destination):
    destination.mkdir(mode=0o755)
    destination.chmod(0o755)
    records = []
    total = 0
    for name in unit.inputs:
        target = destination / name
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            for parent in [target.parent, *target.parent.parents]:
                if parent.is_relative_to(destination):
                    parent.chmod(0o755)
            with parent_fd(manifest.root, name) as (directory, leaf):
                before = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                kind = _stat_kind(before)
                admitted = manifest.admitted_entries.get(name)
                bound = unit.tool_links.get(name)
                if bound is None and admitted is not None and admitted[0] != kind:
                    raise InfrastructureError(
                        "leaf symlink changed after initial admission"
                        if admitted[0] == "symlink" or kind == "symlink"
                        else "declared input changed type after initial admission"
                    )
                if bound is not None and kind != "symlink":
                    raise InfrastructureError("frozen tool link changed after initial admission")
                if kind == "symlink":
                    text = os.readlink(leaf, dir_fd=directory)
                    if bound is not None:
                        from .tool_context import validate_project_link

                        validate_project_link(manifest.root, bound)
                    else:
                        if Path(text).is_absolute():
                            raise InfrastructureError("leaf symlink changed to an absolute target")
                        if admitted is not None and text != admitted[1]:
                            raise InfrastructureError(
                                "leaf symlink target changed after initial admission"
                            )
                    target.symlink_to(text)
                    after = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                    if (before.st_ino, before.st_mtime_ns, text) != (
                        after.st_ino,
                        after.st_mtime_ns,
                        os.readlink(leaf, dir_fd=directory),
                    ):
                        raise InfrastructureError("symlink changed during snapshot")
                    record = {"path": name, "kind": "symlink", "target": text}
                elif kind == "directory":
                    target.mkdir(exist_ok=True)
                    target.chmod(0o755)
                    record = {"path": name, "kind": "directory", "mode": 0o755}
                elif kind == "file":
                    content, measured = regular_bytes(manifest.root, name, 67_108_864)
                    total += len(content)
                    if total > 2_147_483_648:
                        raise DeclarationError("snapshot exceeds 2 GiB")
                    target.write_bytes(content)
                    target.chmod(0o444 | (stat.S_IMODE(measured.st_mode) & 0o111))
                    record = {
                        "path": name,
                        "kind": "file",
                        "sha256": hashlib.sha256(content).hexdigest(),
                        "mode": 0o444 | (stat.S_IMODE(measured.st_mode) & 0o111),
                    }
                else:
                    raise DeclarationError("input changed to an unsupported file type")
            records.append(record)
        except OSError as exc:
            raise InfrastructureError(
                "cannot freeze declared input without following replaced paths"
            ) from exc
    for path in _with_first(destination, walk_bounded(destination, destination)):
        os.utime(path, ns=(0, 0), follow_symlinks=False)
    try:
        if regular_bytes(manifest.root, "pyproject.toml", 1_048_576)[0] != manifest.raw:
            raise InfrastructureError("manifest changed while freezing inputs")
        for suite in manifest.suites:
            if regular_bytes(manifest.root, suite.config, 1_048_576)[0] != suite.raw:
                raise InfrastructureError("suite configuration changed while freezing inputs")
    except DeclarationError as exc:
        raise InfrastructureError("configuration changed while freezing inputs") from exc
    for name in unit.absent:
        if os.path.lexists(manifest.root / name):
            raise InfrastructureError("expected-absent input appeared during snapshot")
        records.append({"path": name, "kind": "absent"})
    record_map = {record["path"]: record for record in records}
    selected, absent = set(unit.inputs), set(unit.absent)

    def frozen_entry(path_name):
        if path_name not in record_map:
            raise InfrastructureError("symlink target changed outside its declaration")
        record = record_map[path_name]
        return record["kind"], record.get("target")

    for name in unit.inputs:
        if name in unit.tool_links:
            continue
        if record_map[name]["kind"] == "symlink":
            _validate_leaf_link(
                name,
                frozen_entry,
                selected,
                absent,
                unit.tool_links,
                error_cls=InfrastructureError,
            )
    measured_hashes = {
        record["path"]: record["sha256"] for record in records if record["kind"] == "file"
    }
    for name, expected in manifest.source_hashes.items():
        if name in unit.inputs and measured_hashes.get(name) != expected:
            raise InfrastructureError("declaration sources changed while freezing inputs")
    return records


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def materialize(pool, unit, destination, records, *, suite=None, marker_names=None):
    """Build a narrow view of already-frozen immutable bytes, without host reads."""
    destination.mkdir(mode=0o755)
    destination.chmod(0o755)
    selected = set(unit.inputs)
    for name in unit.inputs:
        record = records[name]
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        for parent in [target.parent, *target.parent.parents]:
            if parent.is_relative_to(destination):
                parent.chmod(0o755)
        if record["kind"] == "file":
            os.link(pool / name, target, follow_symlinks=False)
        elif record["kind"] == "symlink":
            target.symlink_to(record["target"])
        elif record["kind"] == "directory":
            target.mkdir(exist_ok=True)
            target.chmod(0o755)
        else:
            raise InfrastructureError("frozen scope contains an invalid file record")
    if suite is not None and suite.config not in selected:
        target = destination / suite.config
        target.parent.mkdir(parents=True, exist_ok=True)
        for parent in [target.parent, *target.parent.parents]:
            if parent.is_relative_to(destination):
                parent.chmod(0o755)
        content = suite.config_bytes(marker_names)
        store = pool.parent / "configurations"
        store.mkdir(mode=0o700, exist_ok=True)
        source = store / hashlib.sha256(content).hexdigest()
        if not source.exists():
            temporary = store / (source.name + "." + uuid.uuid4().hex)
            try:
                temporary.write_bytes(content)
                temporary.chmod(0o444)
                os.utime(temporary, ns=(0, 0))
                try:
                    os.link(temporary, source)
                except FileExistsError:
                    pass
            finally:
                temporary.unlink(missing_ok=True)
        os.link(source, target)
    for path in _with_first(destination, walk_bounded(destination, destination)):
        if path.is_dir() or path.is_symlink():
            os.utime(path, ns=(0, 0), follow_symlinks=False)
    if any(name not in records for name in selected):
        raise InfrastructureError("case scope was not part of the frozen discovery union")
