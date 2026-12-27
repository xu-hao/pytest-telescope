"""Complete-inventory execution: ordinary sessions and cache-first Bubblewrap views."""

import argparse
import contextlib
import hashlib
import heapq
import io
import math
import posixpath
import re
import shutil
import stat
import sys
from importlib.metadata import version

try:
    import fcntl
except ModuleNotFoundError:
    fcntl = None
import json
import os
import time
import uuid
from pathlib import Path

from . import sandbox
from .frozen_registry import FrozenRegistry
from .model import (
    DEFAULT_OUTPUT_BYTES,
    DeclarationError,
    InfrastructureError,
    UnsupportedCapability,
    case_unit,
    environment_names,
    fingerprint,
    load,
    materialize,
    render_json,
    snapshot,
)

# Cache record format; records from earlier backends are never eligible.
SCHEMA = 9
RESULT_SCHEMA = 4
OUTCOMES = (
    "executed",
    "reused",
    "failed",
    "unsupported",
    "infrastructure_error",
    "not-selected",
)
ROUTES = ("ordinary", "scoped")


class _FixtureDrift(InfrastructureError):
    """A guarded execution cannot safely continue or publish results."""


def _is_cleanup_failure(error):
    return isinstance(error, sandbox.CleanupError) and not isinstance(
        error, sandbox.InvocationInterrupted
    )


def suite_directories(snapshot, suite):
    """Create only structural directories needed for rootdir and cwd."""
    for name in (suite.root, suite.cwd):
        directory = snapshot / name
        directory.mkdir(parents=True, exist_ok=True)
        while True:
            directory.chmod(0o755)
            os.utime(directory, ns=(0, 0))
            if directory == snapshot:
                break
            directory = directory.parent


@contextlib.contextmanager
def lock(path, timeout):
    if fcntl is None:
        raise InfrastructureError("scoped execution requires Linux with file locking")
    with path.open("a+b") as stream:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise InfrastructureError("cache lock deadline exceeded")
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def record_limit(kind):
    return 64 * 1024 * 1024 if kind in {"collection", "batch", "guarded-batch"} else 1_048_576


def record_bytes(path, limit):
    """At most `limit + 1` bytes of a regular record file, or None."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            return stream.read(limit + 1)
    except OSError:
        return None


def read_record(path, key, *, kind="execution", **binding):
    return parse_record(record_bytes(path, record_limit(kind)), key, kind=kind, **binding)


def parse_record(
    data,
    key,
    *,
    kind="execution",
    case_id=None,
    group_id=None,
    case_ids=None,
    registry_id=None,
    graph_id=None,
):
    """The validated result of one record's bytes, local or remote; None is a miss."""
    try:
        if type(data) is not bytes or len(data) > record_limit(kind):
            return None
        record = json.loads(data)
        if type(record) is not dict or set(record) != {"schema", "key", "result", "checksum"}:
            return None
        result = record["result"]
        if (
            type(record["schema"]) is not int
            or record["schema"] != SCHEMA
            or record["key"] != key
            or record["checksum"] != fingerprint(result)
        ):
            return None
        from .result import (
            validate_batch,
            validate_collection,
            validate_guarded_batch,
            validate_result,
        )

        valid = (
            validate_collection(result, successful_only=True, context_id=key)
            if kind == "collection"
            else validate_guarded_batch(
                result,
                successful_only=True,
                group_id=group_id,
                case_ids=case_ids,
                registry_id=registry_id,
                graph_id=graph_id,
            )
            if kind == "guarded-batch"
            else validate_batch(
                result, successful_only=True, group_id=group_id, case_ids=case_ids, context_id=key
            )
            if kind == "batch"
            else validate_result(result, successful_only=True, case_id=case_id, context_id=key)
        )
        if not valid:
            return None
        return result
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def record_content(key, result):
    """The exact bytes of the record of `result` under `key`, as the cache writes them."""
    record = {"schema": SCHEMA, "key": key, "result": result, "checksum": fingerprint(result)}
    return json.dumps(record, sort_keys=True).encode()


def parse_shared_record(data, key, **binding):
    """The validated result of a shared record, only if its bytes are the cache's own.

    A shared record is written into the local cache, and uploaded, byte for byte, so any
    other serialization of a valid result is a miss.
    """
    result = parse_record(data, key, **binding)
    if result is None or data != record_content(key, result):
        return None
    return result


def write_record(path, key, result, *, kind="execution"):
    limit = (
        64 * 1024 * 1024
        if kind in {"collection", "guarded-batch"} or result["protocol"] == 10
        else 1_048_576
    )
    content = record_content(key, result)
    if len(content) > limit:
        raise InfrastructureError("successful result exceeds record size limit")
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


# Execution records: count and total bytes, in the cache and in one invocation's staging.
RECORD_BOUNDS = (100_000, 256 * 1024 * 1024)
INVENTORY_BYTES = 64 * 1024 * 1024
# Staging directories of concurrent or abandoned invocations sharing one cache.
STAGING_LIMIT = 1024


def _fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class CacheStore:
    """One bounded scan per publication, then incremental owned-record accounting.

    Construct and use it only under the cache lock.
    """

    def __init__(self, state, *, count=RECORD_BOUNDS[0], size=RECORD_BOUNDS[1]):
        self.state = state
        self.count, self.size = count, size
        self.records, self.heap, self.total = {}, [], 0
        with os.scandir(state) as entries:
            for visited, entry in enumerate(entries, 1):
                if visited > 200_000:
                    raise InfrastructureError("cache directory entry limit exceeded")
                if re.fullmatch(
                    r"[0-9a-f]{64}\.[0-9a-f]{32}\.(?:tmp|pending)(?:\.[0-9a-f]{32}\.tmp)?",
                    entry.name,
                ):
                    # Staging left here by an earlier release, which held the cache lock
                    # for its whole run. No invocation stages beside the records any more.
                    Path(entry.path).unlink(missing_ok=True)
                elif re.fullmatch(r"[0-9a-f]{64}\.json", entry.name):
                    self.add(Path(entry.path), trim=False)
        self.trim()

    def add(self, path, *, trim=True):
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            raise InfrastructureError("cache records must be regular owned files")
        previous = self.records.get(path)
        if previous is not None:
            self.total -= previous[1]
        self.records[path] = (metadata.st_mtime_ns, metadata.st_size)
        self.total += metadata.st_size
        heapq.heappush(self.heap, (metadata.st_mtime_ns, path))
        if trim:
            self.trim()

    def trim(self):
        while len(self.records) > self.count or self.total > self.size:
            timestamp, path = heapq.heappop(self.heap)
            current = self.records.get(path)
            if current is None or current[0] != timestamp:
                continue
            path.unlink(missing_ok=True)
            self.total -= current[1]
            del self.records[path]


def collect_cache(state):
    return CacheStore(state)


def recover_staging(staging):
    """Remove the staging of invocations that no longer hold their owner lock.

    Call only under the cache lock. Staging directories are created under it, each with
    its owner lock already held, so one whose owner lock can be taken is abandoned and
    one without an owner lock is an owner's empty directory that is being removed.
    """
    with os.scandir(staging) as entries:
        paths = []
        for entry in entries:
            if len(paths) >= STAGING_LIMIT:
                raise InfrastructureError("cache staging entry limit exceeded")
            if not re.fullmatch(r"inv-[0-9a-f]{32}", entry.name) or not entry.is_dir(
                follow_symlinks=False
            ):
                raise InfrastructureError("unrecognized cache staging entry; recovery stopped")
            paths.append(Path(entry.path))
    for directory in paths:
        try:
            try:
                descriptor = os.open(directory / "owner.lock", os.O_RDWR | os.O_NOFOLLOW)
            except FileNotFoundError:
                # Its owner removed every staged record before its owner lock, so only
                # the empty directory can remain.
                with contextlib.suppress(FileNotFoundError):
                    directory.rmdir()
                continue
        except OSError as error:
            raise InfrastructureError(
                "unrecognized cache staging entry; recovery stopped"
            ) from error
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            # Either its owner ended without cleanup, or it finished retiring the
            # directory after the open above; nothing staged there can be published.
            shutil.rmtree(directory)
        except FileNotFoundError:
            pass
        except OSError as error:
            raise InfrastructureError("abandoned cache staging could not be removed") from error
        finally:
            os.close(descriptor)


class PendingRecords:
    """Keep new records ineligible until the complete frozen-pool invocation cleans.

    Each invocation stages its records in its own directory below the cache, held by an
    owner lock, and moves them into the cache only when it publishes. The cache lock is
    held only to create that directory, to recover abandoned ones and to publish: never
    while a sandbox runs, so invocations that share a cache overlap.
    """

    def __init__(self, state, *, inventory_count, timeout):
        self.state = state
        self.inventory = state / "inventory"
        self.bounds = {
            "execution": RECORD_BOUNDS,
            "collection": (inventory_count, INVENTORY_BYTES),
        }
        self.timeout = timeout
        self.publish_on_exit = False
        self.paths = {}
        self.queues = {"execution": [], "collection": []}
        self.sizes = {"execution": 0, "collection": 0}
        self.counts = {"execution": 0, "collection": 0}
        self.sequence = 0
        self.token = uuid.uuid4().hex
        self.directory = None
        self.descriptor = None

    def __enter__(self):
        with lock(self.state / ".lock", self.timeout):
            self.inventory.mkdir(exist_ok=True, mode=0o700)
            staging = self.state / "staging"
            staging.mkdir(exist_ok=True, mode=0o700)
            if staging.is_symlink() or not staging.is_dir():
                raise InfrastructureError("cache staging must be an owned directory")
            recover_staging(staging)
            directory = staging / ("inv-" + self.token)
            directory.mkdir(mode=0o700)
            try:
                descriptor = os.open(
                    directory / "owner.lock",
                    os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                    0o600,
                )
            except OSError:
                directory.rmdir()
                raise
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        self.directory, self.descriptor = directory, descriptor
        return self

    def stage(self, final, key, result, *, kind="execution", guarded=False):
        path = self.directory / f"{key}.{kind}.pending"
        write_record(path, key, result, kind="guarded-batch" if guarded else kind)
        size = path.stat().st_size
        self.paths[path] = (final, kind, size)
        self.sequence += 1
        heapq.heappush(self.queues[kind], (self.sequence, path))
        self.sizes[kind] += size
        self.counts[kind] += 1
        count, limit = self.bounds[kind]
        while self.sizes[kind] > limit or self.counts[kind] > count:
            _, old = heapq.heappop(self.queues[kind])
            _, _, removed = self.paths.pop(old)
            old.unlink()
            self.sizes[kind] -= removed
            self.counts[kind] -= 1

    def publish(self):
        """Make every staged record eligible; return the published execution records."""
        published = []
        if not self.paths:
            return published
        with lock(self.state / ".lock", self.timeout):
            stores = {
                kind: CacheStore(state, count=count, size=size)
                for kind, state, (count, size) in (
                    ("execution", self.state, self.bounds["execution"]),
                    ("collection", self.inventory, self.bounds["collection"]),
                )
            }
            while self.paths:
                path = next(iter(self.paths))
                final, kind, _ = self.paths[path]
                os.replace(path, final)
                del self.paths[path]
                stores[kind].add(final)
                if kind == "execution":
                    published.append(final)
            for store in stores.values():
                _fsync_directory(store.state)
        return published

    def __exit__(self, *exc):
        try:
            if exc[0] is None and self.publish_on_exit:
                self.publish()
        finally:
            with sandbox.ignore_termination_signals():
                try:
                    # Everything below the directory is this owner's while it holds the lock.
                    with os.scandir(self.directory) as entries:
                        for visited, entry in enumerate(entries, 1):
                            if visited > 2 * RECORD_BOUNDS[0] + 2:
                                raise InfrastructureError("cache staging entry limit exceeded")
                            if entry.name != "owner.lock":
                                Path(entry.path).unlink()
                    self.paths.clear()
                    (self.directory / "owner.lock").unlink()
                    with contextlib.suppress(FileNotFoundError):
                        # Recovery may already have removed the emptied directory.
                        self.directory.rmdir()
                except (OSError, InfrastructureError) as error:
                    raise sandbox.CleanupError(
                        "pending result cleanup failed; no new records were eligible"
                    ) from error
                finally:
                    os.close(self.descriptor)


def runner_identity():
    digest = hashlib.sha256()
    for name in sorted(
        path.name for path in Path(__file__).parent.iterdir() if path.suffix in {".py", ".json"}
    ):
        digest.update(name.encode())
        digest.update(Path(__file__).with_name(name).read_bytes())
    return {"version": version("pytest-telescope"), "implementation": digest.hexdigest()}


def selected_arguments(arguments, unit, all_tests):
    options, selectors = [], []
    values = {"-k", "-m", "-o", "--override-ini", "-p", "--maxfail", "--tb", "--capture", "--color"}
    switches = {
        "-x",
        "--exitfirst",
        "-q",
        "--quiet",
        "-v",
        "--verbose",
        "-s",
        "--disable-warnings",
        "--strict-markers",
        "--strict-config",
        "--runxfail",
        "--showlocals",
        "--no-header",
        "--no-summary",
    }
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument in values:
            if index + 1 == len(arguments):
                raise DeclarationError("pytest option requires a value")
            value = arguments[index + 1]
            if argument in {"-o", "--override-ini"} and value.split("=", 1)[0] in {
                "python_files",
                "testpaths",
                "addopts",
            }:
                raise DeclarationError(
                    "collection overrides belong in the declared pyproject configuration"
                )
            options.extend([argument, value])
            index += 2
        elif argument in switches or (
            argument.startswith("-") and len(argument) > 2 and set(argument[1:]) <= {"v", "q"}
        ):
            options.append(argument)
            index += 1
        elif any(argument.startswith(option + "=") for option in values if option.startswith("--")):
            option, value = argument.split("=", 1)
            if option == "--override-ini" and value.split("=", 1)[0] in {
                "python_files",
                "testpaths",
                "addopts",
            }:
                raise DeclarationError("collection overrides belong in declared configuration")
            options.append(argument)
            index += 1
        elif argument.startswith("-"):
            raise DeclarationError(
                "unsupported pytest option; use documented execution/selection flags"
            )
        else:
            filename = argument.split("::", 1)[0].removeprefix("./")
            if filename not in all_tests:
                raise DeclarationError(
                    "selectors must name declared test files (optional ::node selectors)"
                )
            selectors.append((filename, argument))
            index += 1
    tests = (
        [selector for filename, selector in selectors if filename in unit.tests]
        if selectors
        else unit.tests
    )
    return [*options, *tests] if tests else None


def inventory_matches_manifest(result, manifest):
    from .result import ownership_matches

    files = set(manifest.inventory)
    if any(skip["file"] not in files for skip in result["collection_skips"]):
        return False
    for item in result["items"]:
        if item["file"] not in files or not ownership_matches(item, manifest.ownership_index):
            return False
    return True


def _counts(rows, *, collect_only=False):
    counts = {name: sum(row["outcome"] == name for row in rows) for name in OUTCOMES}
    if collect_only:
        counts["not-run"] = sum(row["outcome"] == "not-run" for row in rows)
    counts["selected"] = sum(row["selected"] for row in rows)
    return counts


def _row(item, suite, route, outcome, reason=""):
    return dict(
        name=item["case_id"],
        case_id=item["case_id"],
        suite=suite.name,
        file=item["file"],
        route=route,
        selected=outcome != "not-selected",
        outcome=outcome,
        reason=reason,
        attempts=0,
        collected=0,
        passed=0,
        failed=0,
        skipped=0,
        worker_seconds=None if route == "ordinary" else 0,
        failures=[],
        group_id=None,
        result_status=None,
        complete=False,
        reports=[],
    )


def _session_arguments(suite, options, files):
    """Arguments of one sandboxed pytest session, rooted at the frozen /project view.

    The sandbox shows the project there and nowhere else, so test files, configuration
    and the root directory never name the checkout's own location.
    """
    root = sandbox.PROJECT
    return [
        "-c",
        str(root / suite.config),
        "--rootdir=" + str(root / suite.root),
        "-o",
        "addopts=",
        "-p",
        "no:cacheprovider",
        *[part for plugin in suite.plugins for part in ("-p", plugin)],
        *options,
        *[str(root / name) for name in files],
    ]


def _ancestor_dirs(path):
    """All ancestor directories of a canonical project-relative path, from '.' downward."""
    parent = posixpath.dirname(path)
    if not parent:
        return ["."]
    parts = parent.split("/")
    return [".", *("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))]


def _initial_conftest_dirs(targets, conftest_dirs, files_set):
    """Exact conftest.py directories pytest._set_initial_conftests loads for `targets`."""
    loaded = set()
    for target in targets:
        for ancestor in _ancestor_dirs(target):
            if ancestor in conftest_dirs:
                loaded.add(ancestor)
        if target not in files_set:
            # Directory anchor: pytest loads target/conftest.py and target/test*/conftest.py.
            if target in conftest_dirs:
                loaded.add(target)
            for candidate in conftest_dirs:
                parent = posixpath.dirname(candidate) or "."
                if parent == target and posixpath.basename(candidate).startswith("test"):
                    loaded.add(candidate)
    return loaded


def _collection_targets(files, view_inputs=()):
    """Minimal directory/file targets so pytest walks each directory once instead of O(N^2).

    Preserves the exact set of initial `conftest.py` directories that pytest's
    `_set_initial_conftests` loads compared to passing every file explicitly:
    - Never uses a directory target whose immediate `test*` subdirectory holds an
      unexpected `conftest.py` in `view_inputs`.
    - Never collapses a subdirectory whose nested `conftest.py` would stop being
      loaded as an initial conftest.
    """
    if len(files) <= 1:
        return list(files)
    files_set = set(files)
    conftest_dirs = {
        posixpath.dirname(name) or "."
        for name in view_inputs
        if posixpath.basename(name) == "conftest.py"
    }
    expected_conftests = _initial_conftest_dirs(files, conftest_dirs, files_set)

    def resolve(directory, members):
        if len(members) <= 1:
            return list(members)
        loaded_here = _initial_conftest_dirs([directory], conftest_dirs, files_set)
        extra = loaded_here - expected_conftests
        # Any expected conftest strictly below `directory` not loaded by `directory` alone.
        prefix = "" if directory == "." else directory + "/"
        missing_nested = {
            c
            for c in expected_conftests - loaded_here
            if (c != "." if directory == "." else c.startswith(prefix))
        }
        if not extra and not missing_nested:
            return [directory]
        # Keep direct files explicit and recurse on immediate child subdirectories.
        out = []
        by_child = {}
        for name in members:
            rel = name if directory == "." else name[len(prefix) :]
            if "/" not in rel:
                out.append(name)
            else:
                child_seg = rel.split("/", 1)[0]
                child_dir = child_seg if directory == "." else f"{directory}/{child_seg}"
                by_child.setdefault(child_dir, []).append(name)
        for child_dir, child_members in sorted(by_child.items()):
            out.extend(resolve(child_dir, child_members))
        return out

    parents = {posixpath.dirname(name) or "." for name in files}
    if "." in parents:
        return sorted(resolve(".", files))
    ordered = sorted(parents, key=lambda path: (path.count("/"), path))
    minimal = []
    for candidate in ordered:
        if any(candidate.startswith(root + "/") for root in minimal):
            continue
        minimal.append(candidate)
    targets = []
    for directory in minimal:
        prefix = directory + "/"
        covered = [name for name in files if name.startswith(prefix)]
        targets.extend(resolve(directory, covered))
    return sorted(targets)


def _entries_digest(entries):
    return fingerprint(
        sorted(
            (
                {
                    key: entry[key]
                    for key in ("case_id", "origins", "markers", "owners", "parameters")
                }
                for entry in entries
            ),
            key=lambda entry: entry["case_id"],
        )
    )


def _file_digest(inventory, filename):
    """Containing-file inventory that every scoped execution must collect again."""
    return _entries_digest(entry for entry in inventory if entry["file"] == filename)


def _ordinary_group(suite, files, result, effective, attempt_seconds):
    """One ordinary suite session; never cache eligible and never retried."""
    complete, code = result["complete"], result["exit_code"]
    return dict(
        group_id=result["context_id"],
        suite=suite.name,
        files=sorted(files),
        route="ordinary",
        profile="ordinary-v2",
        case_ids=result["case_ids"],
        outcome="executed"
        if complete and code in (0, 5)
        else "failed"
        if complete and code in (1, 2)
        else "incomplete"
        if code in (1, 2)
        else "infrastructure_error",
        complete=complete,
        cache_eligible=False,
        stop_reason=None if complete else "pytest-stop" if code in (1, 2) else "infrastructure",
        attempts=1,
        attempt_seconds=attempt_seconds,
        timing_complete=True,
        worker_seconds=result["worker_seconds"],
        passed=result["passed"],
        failed=result["failed"],
        skipped=result["skipped"],
        not_run=sum(row["outcome"] == "not-run" for row in result["case_results"]),
        unresolved=0,
        failures=result["failures"],
        collection_skips=[{**skip, "phase": "collect"} for skip in result["collection_skips"]],
    )


def _guard_conditions(fixture_guard, condition_checks):
    """Validate transient caller predicates without rendering their values."""
    if fixture_guard not in (None, "available-v1") or (
        fixture_guard is not None and type(fixture_guard) is not str
    ):
        raise DeclarationError("invalid fixture guard")
    if type(condition_checks) not in (tuple, list) or len(condition_checks) > 4096:
        raise DeclarationError("invalid fixture guard conditions")
    if fixture_guard is None and condition_checks:
        raise DeclarationError("fixture guard conditions require the fixture guard")
    seen, total = set(), 0
    for row in condition_checks:
        if type(row) is not dict:
            raise DeclarationError("invalid fixture guard condition")
        op = row.get("op")
        keys = {"case_id", "name", "op", "value"} if op == "equals" else {"case_id", "name", "op"}
        if set(row) != keys or type(op) is not str or op not in ("absent", "present", "equals"):
            raise DeclarationError("invalid fixture guard condition")
        case, name = row["case_id"], row["name"]
        if type(case) is not str or not re.fullmatch(r"[0-9a-f]{64}", case):
            raise DeclarationError("invalid fixture guard condition")
        if type(name) is not str or environment_names([name]) != [name]:
            raise DeclarationError("invalid fixture guard condition")
        if (case, name, op) in seen:
            raise DeclarationError("duplicate fixture guard condition")
        seen.add((case, name, op))
        if op == "equals":
            value = row["value"]
            if type(value) is not str:
                raise DeclarationError("invalid fixture guard condition")
            try:
                size = len(value.encode("utf-8"))
            except UnicodeError:
                size = None
            if size is None:
                raise DeclarationError("invalid fixture guard condition")
            total += size
            if size > 4096 or total > 1_048_576:
                raise DeclarationError("fixture guard condition limit exceeded")
    return condition_checks


def run(root, **options):
    """Run the selected cases; the structured result, not yet rendered."""
    return execute(root, **options)[0]


def execute(
    root,
    *,
    force=False,
    no_cache=False,
    explain=False,
    cache_dir=None,
    dep_graph_cache_dir=None,
    timeout=60,
    arguments=(),
    workers=None,
    suites=None,
    execution_mode=None,
    structural_files=None,
    collect_only=False,
    fixture_guard=None,
    condition_checks=(),
    result_store=None,
    rootfs=None,
    rootfs_python=None,
    on_group=None,
):
    """The structured result and its output limit.

    `on_group(completed, total, outcome)` is called on the calling thread as each routed
    group finishes, reused or run. It observes the run and never changes its result.
    """
    import queue
    import threading
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    from . import ordinary
    from .batching import group_jobs, project_result
    from .execution import effective_arguments as suite_arguments
    from .execution import execution_mode as choose_mode
    from .execution import result_store_url, rootfs_settings, worker_count
    from .model import Unit, scoped_item
    from .project_metadata import (
        materialize_metadata,
        metadata_records,
        selected_editable_distributions,
    )
    from .tool_capture import Capture
    from .tool_context import validate_environment

    if type(collect_only) is not bool:
        raise DeclarationError("collect_only must be a literal boolean")
    condition_checks = _guard_conditions(fixture_guard, condition_checks)
    started = time.monotonic()
    if not math.isfinite(timeout) or not 0.1 <= timeout <= 3600:
        raise DeclarationError("timeout must be between 0.1 and 3600 seconds")
    if os.name != "posix":
        raise InfrastructureError("execution requires Linux")
    state = (
        Path(cache_dir).resolve() if cache_dir else Path(root).resolve() / ".pytest-telescope/cache"
    )
    manifest = load(
        root,
        cache_dir=state,
        dep_graph_cache_dir=dep_graph_cache_dir,
        suite_names=suites,
        structural_files=structural_files,
        use_dep_cache=not no_cache,
    )
    effective_rootfs, effective_rootfs_python = rootfs_settings(
        manifest.execution, rootfs, rootfs_python, root=manifest.root
    )
    mode = choose_mode(manifest.execution, execution_mode)
    if fixture_guard is not None:
        if mode != "batch" or any(manifest.ordinary_files[suite.name] for suite in manifest.suites):
            raise UnsupportedCapability(
                "execution:fixture-profile", "fixture guard requires scoped batch execution"
            )
        from .fixture_guard import framework_definition_ids

        if effective_rootfs is None:
            framework_definition_ids(version("pytest"))
    concurrency = worker_count(manifest.execution, workers)
    store_url = result_store_url(manifest.execution, result_store)
    remote = None
    if store_url is not None:
        from .result_store import connect

        # Execution records only; inventories stay in the local cache.
        remote = connect(store_url, f"execution-v{SCHEMA}")
    remote_groups, uploads = set(), {}
    profile = "batch-available-v1" if fixture_guard else mode + "-v2"
    configured = list(zip(manifest.suites, manifest.units))
    all_tests = set().union(*(set(suite.inventory) for suite, _ in configured))
    all_unit = Unit("all", sorted(all_tests), [], [], True)
    invocations, requested_selectors, seen_aliases, seen_files = {}, set(), set(), set()
    for suite, _ in configured:
        effective = suite_arguments(suite, arguments)
        selected_arguments(effective, all_unit, all_tests)
        # Structural membership is not an explicit request for a collected case.
        options, selectors = split_arguments(effective)
        own = [selector for selector in selectors if selector.split("::", 1)[0] in suite.inventory]
        hashed = [hashlib.sha256(selector.encode()).hexdigest() for selector in own]
        requested_selectors.update(hashed)
        invocations[suite.name] = (effective, options, hashed, bool(selectors and not own))
    declared_environment = set(manifest.env) | set(manifest.defaults.env)
    for declaration in manifest.declarations.values():
        declared_environment.update(declaration.env)
    if manifest.dep_graph is not None:
        declared_environment.update(manifest.dep_graph.all_declared_env())
    environment = {name: os.environ.get(name) for name in sorted(declared_environment)}

    def unit_environment(unit):
        validate_environment(unit.env, unit.tools)
        return {name: environment[name] for name in unit.env}

    observations = [
        dict(
            name=suite.name,
            route=route,
            files=files,
            outcome="not-started",
            collected=None,
            inventory_digest=None,
            worker_seconds=None if route == "ordinary" else 0,
            skips=[],
        )
        for suite, _ in configured
        for route, files in (
            ("scoped", manifest.scoped_files[suite.name]),
            ("ordinary", manifest.ordinary_files[suite.name]),
        )
        if files
    ]
    collection = dict(outcome="executed", collected=0, worker_seconds=0, failures=[])
    sandbox_report = dict(
        backend=sandbox.BACKEND,
        policy=sandbox.POLICY,
        required=manifest.scope_possible,
        identity=None,
    )
    results, groups, eligible_groups = [], [], set()
    scoped = []  # (suite, item, containing collection inventory), in deterministic order
    progress = dict(
        grouping_complete=False, published=False, setup=None, scoped_rows=False, parked=0
    )
    finished_groups = 0
    # Scoped groups are counted only once every case is grouped, so a run that may have
    # some does not know its total before then.
    total_groups = (
        None
        if manifest.scope_possible
        else sum(bool(manifest.ordinary_files[suite.name]) for suite, _ in configured)
    )
    guard_state = {"admitted": False, "conditions": []}

    def observation(suite, route):
        return next(
            row for row in observations if row["name"] == suite.name and row["route"] == route
        )

    def stop(outcome, reason, failures=()):
        collection.update(outcome=outcome, reason=reason, failures=list(failures))

    def group_finished(group):
        nonlocal finished_groups
        if on_group is None or total_groups is None or group["stop_reason"] == "cancelled":
            return
        finished_groups += 1
        on_group(finished_groups, total_groups, group["outcome"])

    def session_started():
        if progress["setup"] is None:
            progress["setup"] = time.monotonic() - started

    def summary():
        represented = {(row["suite"], row["case_id"]) for row in results}
        for suite, item, _ in scoped:
            if (suite.name, item["case_id"]) not in represented:
                results.append(
                    _row(item, suite, "scoped", "not-selected")
                    if not item["selected"]
                    else _row(
                        item, suite, "scoped", "infrastructure_error", "execution not started"
                    )
                )
        progress["parked"] = sum(
            row["selected"]
            and row["group_id"] is None
            and row["attempts"] == 0
            and row["outcome"] == "infrastructure_error"
            for row in results
        )
        if mode == "batch":
            for row in results:
                if row["route"] == "scoped":
                    row["worker_seconds"] = None
        counts = _counts(results, collect_only=collect_only)
        cases = {
            name: sum(row[name] for row in results)
            for name in ("collected", "passed", "failed", "skipped")
        }
        inventory_complete = all(row["outcome"] in {"reused", "executed"} for row in observations)
        if collection["outcome"] == "executed" and observations:
            if all(row["outcome"] == "reused" for row in observations):
                collection["outcome"] = "reused"
        status = "passed"
        # Parked cases share the infrastructure_error count but are not an outage: the
        # run stopped for the collection outcome that parked them.
        outages = counts["infrastructure_error"] - progress["parked"]
        if (
            outages
            or collection["outcome"] == "infrastructure_error"
            or any(group["outcome"] == "infrastructure_error" for group in groups)
        ):
            status = "infrastructure_error"
        elif counts["failed"] or collection["outcome"] == "failed":
            status = "failed"
        elif not (len(results) if collect_only else cases["collected"]):
            status = "no_tests"
        if (
            collection["outcome"] != "infrastructure_error"
            and any(
                group["outcome"] == "failed"
                or group["stop_reason"] in {"pytest-stop", "collection"}
                for group in groups
            )
            and not any(
                group["outcome"] == "infrastructure_error"
                or group["stop_reason"] in {"infrastructure", "cancelled"}
                for group in groups
            )
        ):
            status = "failed"
        if progress["published"]:
            for group in groups:
                if group["group_id"] in eligible_groups:
                    group["cache_eligible"] = True
        collection.update(
            collected=len(results),
            worker_seconds=sum(
                row["worker_seconds"] or 0 for row in observations if row["route"] == "scoped"
            ),
            suites=observations,
            skips=[
                dict(suite=row["name"], route=row["route"], **skip)
                for row in observations
                for skip in row["skips"]
            ],
        )
        report = dict(
            schema=5 if fixture_guard else RESULT_SCHEMA,
            kind="run",
            status=status,
            execution=dict(mode=mode, profile=profile, workers=concurrency),
            sandbox=sandbox_report,
            suites=[suite.name for suite, _ in configured],
            inventory_complete=inventory_complete,
            inventory_digest=fingerprint(
                sorted([row["suite"], row["case_id"], row["file"], row["route"]] for row in results)
            )
            if inventory_complete
            else None,
            grouping_complete=progress["grouping_complete"],
            counts=counts,
            route_counts={
                route: _counts(
                    [row for row in results if row["route"] == route], collect_only=collect_only
                )
                for route in ROUTES
            },
            cases=cases,
            case_outcomes={
                label: sum(row[field] for row in results if row["outcome"] == outcome)
                for label, field, outcome in (
                    ("fresh_passed", "passed", "executed"),
                    ("cached_passed", "passed", "reused"),
                    ("fresh_skipped", "skipped", "executed"),
                    ("cached_skipped", "skipped", "reused"),
                )
            },
            collection=collection,
            units=results,
            groups=groups,
            elapsed_seconds=time.monotonic() - started,
            setup_seconds=progress["setup"]
            if progress["setup"] is not None
            else time.monotonic() - started,
        )
        if fixture_guard:
            report["fixture_guard"] = {
                "profile": fixture_guard,
                "state": "admitted" if guard_state["admitted"] else "unavailable",
                "conditions": guard_state["conditions"],
            }
        if remote is not None:
            reused = sum(group["outcome"] == "reused" for group in groups)
            report["result_store"] = remote.report(
                local=reused - len(remote_groups), remote=len(remote_groups)
            )
        return report

    def retain_refusal(error):
        if progress["setup"] is not None:
            from .accounting import FIELDS, RefusalAccounting

            observed = summary()
            metadata = error_result(error, fixture_guard=fixture_guard)
            fields = FIELDS
            if fixture_guard:
                metadata["fixture_guard"] = observed["fixture_guard"]
                fields = fields | {"fixture_guard"}
            try:
                accounting = RefusalAccounting(
                    {name: observed[name] for name in fields},
                    metadata=metadata,
                    maximum=manifest.max_output_bytes,
                )
                error.attach_accounting(accounting)
            except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
                raise InfrastructureError("cannot retain valid bounded refusal accounting") from exc

    def ordinary_sessions(scoped):
        """Run each suite's ordinary session once; False when its inventory failed."""
        for suite, _ in configured:
            files = manifest.ordinary_files[suite.name]
            if not files:
                continue
            row = observation(suite, "ordinary")
            effective, options, selectors, disabled = invocations[suite.name]
            session_started()
            attempt_started = time.monotonic()
            try:
                result = ordinary.session(
                    manifest,
                    suite,
                    files,
                    options,
                    selectors,
                    disabled,
                    collect_only=collect_only,
                )
            except InfrastructureError as exc:
                if isinstance(exc, sandbox.CleanupError):
                    raise
                row["outcome"] = "infrastructure_error"
                stop("infrastructure_error", str(exc))
                return False
            row["skips"] = [{**skip, "phase": "collect"} for skip in result["collection_skips"]]
            if not result["inventory_complete"] and not result["declaration_error"]:
                # Includes pytest's own startup errors, such as a failing conftest import.
                row["outcome"] = "failed"
                stop(
                    "failed",
                    "ordinary pytest collection failed",
                    [failure for failure in result["failures"] if failure["phase"] == "collect"],
                )
                return False
            if not inventory_matches_manifest(result, manifest):
                raise InfrastructureError("ordinary inventory disagrees with literal declarations")
            seen_files.update(hashlib.sha256(name.encode()).hexdigest() for name in files)
            if len(results) + len(scoped) + len(result["items"]) > 100_000:
                raise DeclarationError("combined suite inventory exceeds 100000 cases")
            group = (
                None
                if collect_only
                else _ordinary_group(
                    suite, files, result, effective, time.monotonic() - attempt_started
                )
            )
            outcomes = {case["case_id"]: case for case in result["case_results"]}
            # Keep selected order unique within the suite across both collections.
            offset = 1 + max(
                (item["order"] for entry, item, _ in scoped if entry is suite and item["selected"]),
                default=-1,
            )
            for item in result["items"]:
                seen_aliases.update(item["aliases"])
                if scoped_item(manifest, item):
                    if item["selected"]:
                        item = {**item, "order": item["order"] + offset}
                    scoped.append((suite, item, result["items"]))
                    continue
                if not item["selected"]:
                    results.append(
                        _row(
                            item,
                            suite,
                            "ordinary",
                            "not-selected",
                            "not selected by pytest arguments" if explain else "",
                        )
                    )
                    continue
                if collect_only:
                    unit = _row(item, suite, "ordinary", "not-run")
                    unit.update(collected=1, result_status="not-run")
                    results.append(unit)
                    continue
                if item["case_id"] not in outcomes:
                    if result["declaration_error"] and not result["dispatch_started"]:
                        # Collection observed this selection, but no execution
                        # membership was established before its typed refusal.
                        results.append(_row(item, suite, "ordinary", "infrastructure_error"))
                        continue
                    raise InfrastructureError("ordinary result omitted an execution member")
                status = outcomes[item["case_id"]]["outcome"]
                unit = _row(
                    item,
                    suite,
                    "ordinary",
                    "executed"
                    if status in ("passed", "skipped")
                    else "failed"
                    if status == "failed"
                    else "infrastructure_error",
                    "ordinary: always fresh" if explain else "",
                )
                unit.update(
                    attempts=1,
                    collected=1,
                    passed=int(status == "passed"),
                    failed=int(status == "failed"),
                    skipped=int(status == "skipped"),
                    failures=[f for f in result["failures"] if f["case_id"] == item["case_id"]],
                    group_id=group["group_id"],
                    result_status=status,
                    complete=outcomes[item["case_id"]]["complete"],
                    reports=outcomes[item["case_id"]]["reports"],
                )
                results.append(unit)
            if group is not None:
                groups.append(group)
                group_finished(group)
            row.update(
                outcome="failed" if result["declaration_error"] else "executed",
                collected=len(result["items"]),
                inventory_digest=None
                if result["declaration_error"]
                else fingerprint(
                    sorted([suite.name, item["case_id"], item["file"]] for item in result["items"])
                ),
            )
            if result["declaration_error"]:
                # A strict incomplete inventory can still carry genuine member
                # reports. Retain them before raising; never plan or replay it.
                raise DeclarationError(
                    "unsupported or changed declarations during ordinary collection"
                )
        return True

    if not manifest.scope_possible:
        if fixture_guard and condition_checks:
            from .fixture_guard import evaluate_conditions

            evaluate_conditions(condition_checks, [])
        # All-ordinary: no sandbox, frozen copy, cache directory or lock.
        try:
            if ordinary_sessions(scoped):
                if requested_selectors - seen_aliases - seen_files:
                    raise DeclarationError("selector does not identify a collected case")
                progress["grouping_complete"] = not collect_only
            return summary(), manifest.max_output_bytes
        except DeclarationError as error:
            retain_refusal(error)
            raise
        finally:
            if manifest.dep_graph is not None:
                manifest.dep_graph.close_readers()

    try:
        box = (
            sandbox.prepare(manifest.root)
            if effective_rootfs is None
            else sandbox.prepare(
                manifest.root, rootfs=effective_rootfs, executable=effective_rootfs_python
            )
        )
        if fixture_guard is not None and effective_rootfs is not None:
            from .fixture_guard import framework_definition_ids

            framework_definition_ids(dict(box.description["distributions"]).get("pytest"))
        for attempt in range(2):
            try:
                sandbox.recover(manifest.root)
                break
            except InfrastructureError as exc:
                if attempt == 1 or isinstance(exc, sandbox.CleanupError):
                    raise
    except InfrastructureError as exc:
        stop("infrastructure_error", str(exc))
        return summary(), manifest.max_output_bytes
    sandbox_report["identity"] = box.identity
    common = {
        "schema": SCHEMA,
        "sandbox": box.identity,
        "runner": runner_identity(),
        "snapshot_owner": [os.getuid(), os.getgid()],
        "profile": profile,
    }
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    cancellation = threading.Event()

    def _dep_graph_run_succeeded():
        if progress["parked"]:
            return False
        cur_counts = _counts(results, collect_only=collect_only)
        if cur_counts["failed"] or cur_counts["infrastructure_error"]:
            return False
        if collection["outcome"] in {"failed", "infrastructure_error"}:
            return False
        if any(
            group["outcome"] in {"failed", "infrastructure_error"}
            or group["stop_reason"] in {"pytest-stop", "collection", "infrastructure", "cancelled"}
            for group in groups
        ):
            return False
        return bool(len(results) if collect_only else sum(row["collected"] for row in results))

    blocked = None
    published = set()
    collected_clean = False
    try:
        inventory_state = state / "inventory"
        with PendingRecords(
            state, inventory_count=max(8, len(configured)), timeout=timeout * 2 + 30
        ) as pending:
            with (
                sandbox.invocation(manifest.root) as pool_directory,
                Capture(manifest, pool_directory, timeout, cancellation, sandbox=box) as tools,
            ):
                pool = pool_directory / "project"
                records = snapshot(manifest, manifest.pool, pool)
                frozen_registry = FrozenRegistry(
                    pool, records, manifest.pool.tool_links, manifest.scans
                )
                for suite, _ in configured:
                    suite_directories(pool, suite)
                record_map = {record["path"]: record for record in records}
                tools.verify_project(record_map)
                frozen_scope_hashes, metadata_hashes = {}, {}
                environments_state = (pool_directory if no_cache else state) / "environments"
                editable_envs = {}
                editable_env_lock = threading.Lock()

                def metadata_identity(names):
                    key = tuple(names)
                    if key not in metadata_hashes:
                        metadata_hashes[key] = metadata_records(manifest.distributions, names)
                    return metadata_hashes[key]

                def editable_environment(names, *, cancelled=cancellation):
                    editable = selected_editable_distributions(manifest.distributions, names)
                    if not editable:
                        return None
                    key = tuple(distribution.name for distribution in editable)
                    with editable_env_lock:
                        cached = editable_envs.get(key)
                    if cached is not None:
                        return cached
                    built = sandbox.prepare_editable_environment(
                        box,
                        editable,
                        root=manifest.root,
                        pool=pool,
                        record_map=record_map,
                        environments_directory=environments_state,
                        invocation_directory=pool_directory,
                        timeout=timeout,
                        cancellation=cancelled,
                    )
                    with editable_env_lock:
                        editable_envs[key] = built
                    return built

                for suite, collection_unit in configured:
                    if collection_unit is None:
                        continue
                    row = observation(suite, "scoped")
                    effective, options, selectors, disabled = invocations[suite.name]
                    registry = frozen_registry.for_view(collection_unit)
                    collection_tools = tools.view(collection_unit.tools)
                    collection_environment = unit_environment(collection_unit)
                    inventory_key = fingerprint(
                        {
                            **common,
                            "suite": suite.identity(),
                            "structural_files": suite.structural_files,
                            **(
                                {"config_digest": suite.config_digest()}
                                if suite.config not in collection_unit.inputs
                                else {}
                            ),
                            "all_args": effective,
                            "kind": "collection",
                            "inputs": [record_map[name] for name in collection_unit.inputs],
                            "absent": collection_unit.absent,
                            "metadata": metadata_identity(collection_unit.distributions),
                            "files": collection_unit.tests,
                            "registry": registry,
                            **(
                                {"tools": collection_tools.identity}
                                if collection_unit.tools
                                else {}
                            ),
                            "environment": fingerprint(collection_environment),
                        }
                    )
                    inventory_path = inventory_state / (inventory_key + ".json")
                    enabled_inventory = collection_unit.cache and not no_cache
                    collected = (
                        read_record(inventory_path, inventory_key, kind="collection")
                        if enabled_inventory and not force
                        else None
                    )
                    if collected is not None and not inventory_matches_manifest(
                        collected, manifest
                    ):
                        collected = None
                    reused = collected is not None
                    session_started()
                    for attempt in range(0 if reused else 2):
                        try:
                            with sandbox.invocation(manifest.root) as directory:
                                frozen = directory / "project"
                                materialize(pool, collection_unit, frozen, record_map, suite=suite)
                                suite_directories(frozen, suite)
                                metadata = directory / "metadata"
                                materialize_metadata(
                                    manifest.distributions,
                                    collection_unit.distributions,
                                    metadata,
                                )
                                env_directory = editable_environment(collection_unit.distributions)
                                if frozen_registry.for_view(collection_unit) != registry:
                                    raise InfrastructureError("frozen collection registry changed")
                                collected = sandbox.execute(
                                    box,
                                    frozen,
                                    _session_arguments(
                                        suite,
                                        options,
                                        _collection_targets(
                                            collection_unit.tests, collection_unit.inputs
                                        ),
                                    ),
                                    collection_environment,
                                    timeout,
                                    root=manifest.root,
                                    invocation_directory=directory,
                                    suite_root=suite.root,
                                    suite_cwd=suite.cwd,
                                    suite=suite.name,
                                    metadata_directory=metadata,
                                    **(
                                        {"env_directory": env_directory}
                                        if env_directory is not None
                                        else {}
                                    ),
                                    tool_view=tools.view(collection_unit.tools),
                                    selection_disabled=disabled,
                                    allow_unknown_selectors=True,
                                    request={
                                        "mode": "collection",
                                        "registry": registry,
                                        "selectors": selectors,
                                        "context_id": inventory_key,
                                        "collection_files": list(collection_unit.tests),
                                    },
                                )
                            break
                        except InfrastructureError as exc:
                            if attempt == 1 or isinstance(exc, sandbox.CleanupError):
                                row["outcome"] = "infrastructure_error"
                                stop("infrastructure_error", str(exc))
                                return summary(), manifest.max_output_bytes
                    row["skips"] = [
                        {**skip, "phase": "collect"} for skip in collected["collection_skips"]
                    ]
                    if collected["declaration_error"]:
                        raise DeclarationError(
                            "unsupported or changed declarations during sandboxed collection"
                        )
                    if collected["exit_code"] not in (0, 5):
                        row.update(outcome="failed", worker_seconds=collected["worker_seconds"])
                        stop("failed", "sandboxed collection failed", collected["failures"])
                        return summary(), manifest.max_output_bytes
                    if not inventory_matches_manifest(collected, manifest) or not all(
                        scoped_item(manifest, item) for item in collected["items"]
                    ):
                        raise InfrastructureError(
                            "collected inventory disagrees with frozen declarations"
                        )
                    seen_files.update(
                        hashlib.sha256(name.encode()).hexdigest() for name in collection_unit.tests
                    )
                    if enabled_inventory and collected["exit_code"] == 0 and not reused:
                        pending.stage(inventory_path, inventory_key, collected, kind="collection")
                    row.update(
                        outcome="reused" if reused else "executed",
                        collected=len(collected["items"]),
                        worker_seconds=0 if reused else collected["worker_seconds"],
                        inventory_digest=fingerprint(
                            sorted(
                                [suite.name, item["case_id"], item["file"]]
                                for item in collected["items"]
                            )
                        ),
                    )
                    if len(results) + len(scoped) + len(collected["items"]) > 100_000:
                        raise DeclarationError("combined suite inventory exceeds 100000 cases")
                    for item in collected["items"]:
                        if item["file"] not in suite.inventory:
                            raise DeclarationError("collected item is outside its structural suite")
                        seen_aliases.update(item["aliases"])
                        scoped.append((suite, item, collected["items"]))
                if not ordinary_sessions(scoped):
                    return summary(), manifest.max_output_bytes
                if requested_selectors - seen_aliases - seen_files:
                    raise DeclarationError("selector does not identify a collected case")

                jobs, scopes, digests, file_markers = [], {}, {}, {}
                inventory_by_file, view_registries = {}, {}
                progress["scoped_rows"] = True

                def file_entries(inventory, filename):
                    grouped = inventory_by_file.get(id(inventory))
                    if grouped is None:
                        grouped = {}
                        for entry in inventory:
                            grouped.setdefault(entry["file"], []).append(entry)
                        inventory_by_file[id(inventory)] = grouped
                    return grouped.get(filename, ())

                for suite, item, inventory in scoped:
                    index = len(results)
                    if not item["selected"]:
                        results.append(
                            _row(
                                item,
                                suite,
                                "scoped",
                                "not-selected",
                                "not selected by pytest arguments" if explain else "",
                            )
                        )
                        continue
                    signature = (
                        suite.name,
                        item["file"],
                        tuple(item["origins"]),
                        manifest.item_scope_key(item),
                    )
                    file_key = (suite.name, item["file"])
                    if file_key not in file_markers:
                        file_markers[file_key] = {
                            name
                            for entry in file_entries(inventory, item["file"])
                            for name in entry["markers"]
                        }
                    if signature not in scopes:
                        unit = case_unit(manifest, item, suite, records=record_map)
                        tool_view = tools.view(unit.tools)
                        inputs = tuple(unit.inputs)
                        if inputs not in frozen_scope_hashes:
                            frozen_scope_hashes[inputs] = fingerprint(
                                [record_map[name] for name in unit.inputs]
                            )
                        view_key = (inputs, tuple(unit.absent), tuple(unit.tools))
                        unit_registry = view_registries.get(view_key)
                        if unit_registry is None:
                            unit_registry = frozen_registry.for_view(unit)
                            view_registries[view_key] = unit_registry
                        unit_env = unit_environment(unit)
                        scopes[signature] = (
                            unit,
                            fingerprint(
                                {
                                    "inputs": frozen_scope_hashes[inputs],
                                    **(
                                        {
                                            "config_digest": suite.config_digest(
                                                file_markers[file_key]
                                            )
                                        }
                                        if suite.config not in unit.inputs
                                        else {}
                                    ),
                                    "absent": unit.absent,
                                    "metadata": metadata_identity(unit.distributions),
                                    "cache": unit.cache,
                                    "registry": unit_registry,
                                    **({"tools": tool_view.identity} if unit.tools else {}),
                                    "environment": fingerprint(unit_env),
                                }
                            ),
                            unit_registry,
                            unit_env,
                        )
                    unit, scope_key, unit_registry, unit_env = scopes[signature]
                    if file_key not in digests:
                        digests[file_key] = _entries_digest(file_entries(inventory, item["file"]))
                    digest = digests[file_key]
                    effective, options, _, _ = invocations[suite.name]
                    results.append(
                        _row(
                            item,
                            suite,
                            "scoped",
                            "infrastructure_error",
                            "execution not started",
                        )
                    )
                    jobs.append(
                        dict(
                            index=index,
                            item=item,
                            unit=unit,
                            environment=unit_env,
                            suite=suite,
                            options=options,
                            registry=unit_registry,
                            digest=digest,
                            scope=scope_key,
                            marker_names=file_markers[file_key],
                            enabled=unit.cache and not no_cache,
                            identity={
                                **common,
                                "suite": suite.identity(),
                                "all_args": effective,
                                "kind": "execution",
                                "scope": scope_key,
                                "inventory": digest,
                            },
                        )
                    )

                candidates = group_jobs(jobs, mode, state)
                if fixture_guard:
                    from .fixture_guard import (
                        evaluate_conditions,
                        guarded_group_id,
                        require_capture_match,
                        require_conservation,
                    )

                    def inspect_candidate(candidate, inspection_mode, interrupted):
                        suite, unit = candidate["suite"], candidate["unit"]
                        for attempt in range(2):
                            try:
                                if interrupted.is_set():
                                    raise sandbox.InvocationInterrupted(
                                        "run cancelled before sandbox start"
                                    )
                                with sandbox.invocation(manifest.root) as directory:
                                    frozen = directory / "project"
                                    materialize(
                                        pool,
                                        unit,
                                        frozen,
                                        record_map,
                                        suite=suite,
                                        marker_names=candidate["marker_names"],
                                    )
                                    suite_directories(frozen, suite)
                                    metadata = directory / "metadata"
                                    materialize_metadata(
                                        manifest.distributions, unit.distributions, metadata
                                    )
                                    env_directory = editable_environment(
                                        unit.distributions, cancelled=interrupted
                                    )
                                    if frozen_registry.for_view(unit) != candidate["registry"]:
                                        raise InfrastructureError(
                                            "frozen fixture inspection registry changed"
                                        )
                                    request = {
                                        "mode": inspection_mode,
                                        "registry": candidate["registry"],
                                        "expected_digest": candidate["digest"],
                                        "group_id": candidate["key"],
                                        "case_ids": candidate["case_ids"],
                                        "context_id": candidate["key"],
                                    }
                                    if inspection_mode == "guard-inspection":
                                        request["registry_id"] = candidate["capture"]["registry_id"]
                                    return sandbox.execute(
                                        box,
                                        frozen,
                                        _session_arguments(
                                            suite,
                                            candidate["options"],
                                            [candidate["item"]["file"]],
                                        ),
                                        candidate["environment"],
                                        timeout,
                                        root=manifest.root,
                                        invocation_directory=directory,
                                        suite_root=suite.root,
                                        suite_cwd=suite.cwd,
                                        suite=suite.name,
                                        metadata_directory=metadata,
                                        **(
                                            {"env_directory": env_directory}
                                            if env_directory is not None
                                            else {}
                                        ),
                                        tool_view=tools.view(unit.tools),
                                        cancellation=interrupted,
                                        request=request,
                                    )
                            except (InfrastructureError, OSError) as exc:
                                if attempt == 1 or isinstance(exc, sandbox.CleanupError):
                                    if isinstance(exc, OSError):
                                        raise InfrastructureError(
                                            "fixture inspection storage failed"
                                        ) from exc
                                    raise

                    def inspect_group(candidate, interrupted):
                        """One worker slot: capture, then the context-bound inspection."""
                        candidate["capture"] = inspect_candidate(
                            candidate, "guard-capture", interrupted
                        )
                        candidate["key"] = guarded_group_id(
                            candidate["key"],
                            candidate["capture"]["registry_id"],
                            candidate["capture"]["content_id"],
                        )
                        candidate["path"] = state / (candidate["key"] + ".json")
                        candidate["profile"] = profile
                        candidate["inspection"] = inspect_candidate(
                            candidate, "guard-inspection", interrupted
                        )
                        require_capture_match(candidate["capture"], candidate["inspection"])

                    # Candidates are submitted in order. A failure stops submissions
                    # and interrupts only later candidates, so every earlier one still
                    # finishes and the first failure in order is the one reported,
                    # whatever the worker count. A cleanup failure interrupts them all
                    # and supersedes a refusal or ordinary outage from another candidate.
                    interrupts = [threading.Event() for _ in candidates]
                    inspecting, cursor, failures = {}, 0, {}
                    executor = ThreadPoolExecutor(max_workers=concurrency)
                    try:
                        while inspecting or (cursor < len(candidates) and not failures):
                            while (
                                not failures
                                and cursor < len(candidates)
                                and len(inspecting) < concurrency
                            ):
                                future = executor.submit(
                                    inspect_group, candidates[cursor], interrupts[cursor]
                                )
                                inspecting[future] = cursor
                                cursor += 1
                            completed, _ = wait(
                                inspecting, timeout=0.1, return_when=FIRST_COMPLETED
                            )
                            for future in completed:
                                index = inspecting.pop(future)
                                error = future.exception()
                                if error is None or (
                                    isinstance(error, sandbox.InvocationInterrupted)
                                    and interrupts[index].is_set()
                                ):
                                    continue
                                failures[index] = error
                                terminal = isinstance(error, sandbox.CleanupError)
                                for event in interrupts[0 if terminal else index + 1 :]:
                                    event.set()
                    except BaseException:
                        for event in interrupts:
                            event.set()
                        raise
                    finally:
                        with sandbox.ignore_termination_signals():
                            executor.shutdown(wait=True, cancel_futures=False)
                            for future, index in inspecting.items():
                                if future.done() and not future.cancelled():
                                    error = future.exception()
                                    if error is not None and not (
                                        isinstance(error, sandbox.InvocationInterrupted)
                                        and interrupts[index].is_set()
                                    ):
                                        failures[index] = error
                        cleanup_failures = [
                            failures[index]
                            for index in sorted(failures)
                            if _is_cleanup_failure(failures[index])
                        ]
                        if cleanup_failures:
                            raise cleanup_failures[0]
                    if failures:
                        raise failures[min(failures)]
                    inspections = [candidate["inspection"] for candidate in candidates]
                    require_conservation(inspections, candidates)
                    guard_state["conditions"] = evaluate_conditions(condition_checks, candidates)
                    guard_state["admitted"] = True
                if collect_only:
                    for job in jobs:
                        results[job["index"]].update(
                            outcome="not-run",
                            reason="",
                            collected=1,
                            result_status="not-run",
                        )
                    tools.verify(tuple(manifest.tools))
                    pending.publish_on_exit = True
                    progress["published"] = True
                    collected_clean = True
                    return summary(), manifest.max_output_bytes
                jobs = []
                ordinary_groups = list(groups)
                for candidate in candidates:
                    candidate["group_index"] = len(groups)
                    projected, group = project_result(candidate, None, mode)
                    groups.append(group)
                    for index, row in projected:
                        results[index] = row
                progress["grouping_complete"] = True
                total_groups = len(groups)
                for group in ordinary_groups:
                    group_finished(group)
                record_kind = (
                    "guarded-batch"
                    if fixture_guard
                    else "batch"
                    if mode == "batch"
                    else "execution"
                )

                def record_binding(candidate):
                    """What a local or remote record must match to be this group's result."""
                    return dict(
                        kind=record_kind,
                        case_id=candidate["case_ids"][0],
                        group_id=candidate["key"],
                        case_ids=candidate["case_ids"],
                        registry_id=candidate["inspection"]["registry_id"]
                        if fixture_guard
                        else None,
                        graph_id=candidate["inspection"]["graph_id"] if fixture_guard else None,
                    )

                for candidate in candidates:
                    tools.verify(candidate["unit"].tools)
                    previous = (
                        read_record(
                            candidate["path"], candidate["key"], **record_binding(candidate)
                        )
                        if candidate["enabled"] and not force
                        else None
                    )
                    if previous is None:
                        jobs.append(candidate)
                    else:
                        projected, group = project_result(candidate, previous, mode, reused=True)
                        groups[candidate["group_index"]] = group
                        for index, row in projected:
                            results[index] = row
                        group_finished(group)

                def execute_job(job):
                    item, unit, suite = job["item"], job["unit"], job["suite"]
                    reason = (
                        "forced"
                        if force
                        else "non-cacheable"
                        if not job["enabled"]
                        else "no valid successful group record"
                    )
                    if (
                        remote is not None
                        and job["enabled"]
                        and not force
                        and not cancellation.is_set()
                    ):
                        # Read-through in this worker slot: a local miss asks the store
                        # before it starts a sandbox. Anything but this cache's own
                        # bytes of a valid record for exactly this group is a miss.
                        binding = record_binding(job)
                        previous = remote.lookup(
                            job["key"],
                            record_limit(record_kind),
                            lambda data: parse_shared_record(data, job["key"], **binding),
                        )
                        if previous is not None:
                            projected, group = project_result(job, previous, mode, reused=True)
                            return projected, group, previous, False, None, True
                    attempt_started = time.monotonic()
                    sessions_started = 0

                    def session_started():
                        nonlocal sessions_started
                        sessions_started += 1

                    for attempt in range(2):
                        result = None
                        try:
                            if cancellation.is_set():
                                raise sandbox.InvocationInterrupted(
                                    "run cancelled before sandbox start"
                                )
                            with sandbox.invocation(manifest.root) as directory:
                                frozen = directory / "project"
                                materialize(
                                    pool,
                                    unit,
                                    frozen,
                                    record_map,
                                    suite=suite,
                                    marker_names=job["marker_names"],
                                )
                                suite_directories(frozen, suite)
                                metadata = directory / "metadata"
                                materialize_metadata(
                                    manifest.distributions, unit.distributions, metadata
                                )
                                env_directory = editable_environment(unit.distributions)
                                if frozen_registry.for_view(unit) != job["registry"]:
                                    raise InfrastructureError("frozen case registry changed")
                                request = dict(
                                    mode="guard-batch"
                                    if fixture_guard
                                    else "batch"
                                    if mode == "batch"
                                    else "execution",
                                    registry=job["registry"],
                                    expected_digest=job["digest"],
                                    context_id=job["key"],
                                )
                                if mode == "batch":
                                    request.update(group_id=job["key"], case_ids=job["case_ids"])
                                    if fixture_guard:
                                        request.update(
                                            guard_protocol="batch-guard-v1",
                                            registry_id=job["inspection"]["registry_id"],
                                            graph_id=job["inspection"]["graph_id"],
                                        )
                                else:
                                    request["case_id"] = item["case_id"]
                                result = sandbox.execute(
                                    box,
                                    frozen,
                                    _session_arguments(suite, job["options"], [item["file"]]),
                                    job["environment"],
                                    timeout,
                                    root=manifest.root,
                                    invocation_directory=directory,
                                    suite_root=suite.root,
                                    suite_cwd=suite.cwd,
                                    suite=suite.name,
                                    metadata_directory=metadata,
                                    **(
                                        {"env_directory": env_directory}
                                        if env_directory is not None
                                        else {}
                                    ),
                                    tool_view=tools.view(unit.tools),
                                    cancellation=cancellation,
                                    on_session_start=session_started,
                                    request=request,
                                )
                            if result["declaration_error"]:
                                raise DeclarationError(
                                    "case collection or declarations differ from validated inventory"
                                )
                            projected, group = project_result(
                                job,
                                result,
                                mode,
                                attempts=sessions_started,
                                reason=reason if explain else "",
                                attempt_seconds=time.monotonic() - attempt_started,
                            )
                            return projected, group, result, False, None, False
                        except DeclarationError as exc:
                            cancellation.set()
                            projected, group = project_result(
                                job,
                                result,
                                mode,
                                attempts=sessions_started,
                                reason=str(exc),
                                attempt_seconds=time.monotonic() - attempt_started,
                            )
                            if result is None:
                                group["timing_complete"] = False
                            return projected, group, None, False, exc, False
                        except (InfrastructureError, OSError) as exc:
                            terminal = isinstance(exc, (sandbox.CleanupError, _FixtureDrift)) or (
                                bool(fixture_guard) and attempt == 1
                            )
                            if terminal:
                                cancellation.set()
                            if attempt == 1 or terminal:
                                projected, group = project_result(
                                    job,
                                    None,
                                    mode,
                                    attempts=sessions_started,
                                    reason=str(exc)
                                    if isinstance(exc, InfrastructureError)
                                    else "owned storage operation failed",
                                    attempt_seconds=time.monotonic() - attempt_started,
                                )
                                group["timing_complete"] = False
                                if isinstance(exc, sandbox.InvocationInterrupted):
                                    group["stop_reason"] = "cancelled"
                                return (
                                    projected,
                                    group,
                                    None,
                                    terminal,
                                    exc if _is_cleanup_failure(exc) else None,
                                    False,
                                )

                refusal = None
                cleanup_failed = False

                def accept(job, projected, group, terminal, error, fetched):
                    nonlocal blocked, cleanup_failed, refusal
                    groups[job["group_index"]] = group
                    if fetched:
                        remote_groups.add(job["key"])
                    for index, row in projected:
                        results[index] = row
                    if _is_cleanup_failure(error):
                        cleanup_failed = True
                    elif error is not None and refusal is None:
                        refusal = error
                        cancellation.set()
                    if terminal:
                        blocked = (
                            "run stopped after infrastructure failure or cancellation"
                            if fixture_guard
                            else "run stopped after owned cleanup failure or cancellation"
                        )
                    group_finished(group)

                active, cursor = {}, 0
                executor = ThreadPoolExecutor(max_workers=concurrency)
                try:
                    while cursor < len(jobs) or active:
                        while (
                            not cancellation.is_set()
                            and cursor < len(jobs)
                            and len(active) < concurrency
                        ):
                            job = jobs[cursor]
                            cursor += 1
                            active[executor.submit(execute_job, job)] = job
                        if not active:
                            break
                        completed, _ = wait(active, timeout=0.1, return_when=FIRST_COMPLETED)
                        for future in completed:
                            job = active.pop(future)
                            projected, group, result, terminal, error, fetched = future.result()
                            accept(job, projected, group, terminal, error, fetched)
                            if (
                                result is not None
                                and result["exit_code"] == 0
                                and job["enabled"]
                                and not cancellation.is_set()
                            ):
                                # A fetched record enters the local cache like a fresh
                                # one; only a fresh one is uploaded afterwards.
                                pending.stage(
                                    job["path"], job["key"], result, guarded=bool(fixture_guard)
                                )
                                if not fetched:
                                    eligible_groups.add(job["key"])
                                    uploads[job["path"]] = (job["key"], record_binding(job))
                except (sandbox.InvocationInterrupted, KeyboardInterrupt):
                    blocked = "run cancelled; active sandboxes drained before result publication"
                    cancellation.set()
                except BaseException:
                    cancellation.set()
                    raise
                finally:
                    with sandbox.ignore_termination_signals():
                        executor.shutdown(wait=True, cancel_futures=False)
                        for future, job in active.items():
                            if future.done() and not future.cancelled():
                                projected, group, _, terminal, error, fetched = future.result()
                                accept(job, projected, group, terminal, error, fetched)
                        if cancellation.is_set():
                            blocked = blocked or "run cancelled"
                            for job in jobs[cursor:]:
                                groups[job["group_index"]]["stop_reason"] = "cancelled"
                                for index, _ in job["members"]:
                                    results[index]["reason"] = blocked
                if refusal is not None and not cleanup_failed:
                    raise refusal
                if blocked is None:
                    tools.verify(tuple(manifest.tools))
            if blocked is None:
                published = set(pending.publish())
                progress["published"] = True
                if manifest.dep_graph is not None and _dep_graph_run_succeeded():
                    manifest.dep_graph.flush_cache()
            else:
                # A completed success is not reusable until every owned copy is removed.
                stop("infrastructure_error", blocked)
    except DeclarationError as error:
        collected_clean = False
        retain_refusal(error)
        raise
    except (InfrastructureError, OSError) as exc:
        collected_clean = False
        stop(
            "infrastructure_error",
            str(exc) if isinstance(exc, InfrastructureError) else "owned storage operation failed",
        )
        for row in results:
            if row["outcome"] == "infrastructure_error":
                row["reason"] = collection["reason"]
    finally:
        if collected_clean and manifest.dep_graph is not None and _dep_graph_run_succeeded():
            manifest.dep_graph.flush_cache()
        if manifest.dep_graph is not None:
            manifest.dep_graph.close_readers()
    fresh = [(path, *uploads[path]) for path in uploads if path in published]
    if remote is not None and fresh:
        # Write-behind: only records this invocation published locally, after the cache
        # lock is released, on at most `workers` threads. A store failure is counted in
        # the report and never changes the run's outcome.
        def upload(path, key, binding):
            data = record_bytes(path, record_limit(binding["kind"]))
            if parse_shared_record(data, key, **binding) is None:
                # Evicted, replaced or changed since publication: a created object is
                # permanent, so only a record that a reader would accept is uploaded.
                remote.skip_upload()
            else:
                remote.upload(key, data)

        queued = queue.SimpleQueue()
        for item in fresh:
            queued.put(item)
        errors = queue.SimpleQueue()
        done = threading.Event()
        remaining = min(concurrency, len(fresh))
        completion_lock = threading.Lock()

        def worker():
            nonlocal remaining
            try:
                while not remote.cancelled:
                    try:
                        item = queued.get_nowait()
                    except queue.Empty:
                        break
                    upload(*item)
            except BaseException as error:
                remote.cancel()
                errors.put(error)
            finally:
                with completion_lock:
                    remaining -= 1
                    if remaining == 0:
                        done.set()

        # Register every thread before start(): a worker can interrupt its caller
        # before start() returns, after the OS thread is already running.
        threads = [threading.Thread(target=worker) for _ in range(remaining)]
        try:
            for thread in threads:
                thread.start()
            while not done.wait(timeout=0.1):
                pass
            if not errors.empty():
                raise errors.get_nowait()
        except (sandbox.InvocationInterrupted, KeyboardInterrupt):
            remote.cancel()
        finally:
            with sandbox.ignore_termination_signals():
                for thread in threads:
                    if thread.ident is not None:
                        thread.join()
                # Only drained workers can establish which records were not started.
                remote.skip_unstarted_uploads(len(fresh))
    return summary(), manifest.max_output_bytes


def split_arguments(arguments):
    """Split already-validated options from real pytest node selectors."""
    values = {"-k", "-m", "-o", "--override-ini", "-p", "--maxfail", "--tb", "--capture", "--color"}
    options, selectors = [], []
    index = 0
    while index < len(arguments):
        value = arguments[index]
        if value in values:
            options.extend(arguments[index : index + 2])
            index += 2
        elif value.startswith("-"):
            options.append(value)
            index += 1
        else:
            selectors.append(value.removeprefix("./"))
            index += 1
    return options, selectors


def error_result(error, *, fixture_guard=None):
    """Versioned typed refusal, retaining established inventory and observations."""
    if fixture_guard is not None and (
        type(fixture_guard) is not str or fixture_guard != "available-v1"
    ):
        raise DeclarationError("invalid fixture guard")
    result = {
        "schema": RESULT_SCHEMA,
        "kind": "refusal",
        "inventory_complete": False,
        "inventory_digest": None,
        "status": "unsupported"
        if isinstance(error, UnsupportedCapability)
        else "declaration_error"
        if isinstance(error, DeclarationError)
        else "infrastructure_error",
        "error": str(error),
    }
    if isinstance(error, UnsupportedCapability):
        result["capability"] = error.capability
    if fixture_guard is not None:
        result["schema"] = 5
        result["fixture_guard"] = {
            "profile": "available-v1",
            "state": "unavailable",
            "conditions": [],
        }
    if isinstance(error, DeclarationError) and error.accounting is not None:
        result["inventory_complete"] = error.accounting.inventory_complete
        result["inventory_digest"] = error.accounting.inventory_digest
        result["accounting"] = error.accounting.render()
        if fixture_guard is not None:
            if error.accounting.fixture_guard is None:
                raise InfrastructureError("guarded refusal accounting profile mismatch")
            result["fixture_guard"] = error.accounting.fixture_guard
        elif error.accounting.fixture_guard is not None:
            raise InfrastructureError("unguarded refusal accounting profile mismatch")
    return result


def refusal_text(error, *, fixture_guard=None):
    """A refusal's JSON text, bounded by the configured limit its retained accounting fits."""
    accounting = error.accounting if isinstance(error, DeclarationError) else None
    maximum = DEFAULT_OUTPUT_BYTES if accounting is None else accounting.maximum
    return render_json(error_result(error, fixture_guard=fixture_guard), maximum)


class GroupProgress:
    """One unbuffered stderr line per finished group; stdout holds only the JSON result.

    A line goes straight to the stream's descriptor. One that failed inside a buffered
    stream would stay pending there, and the interpreter's flush at exit would fail again
    and replace the exit status with 120.
    """

    def __init__(self):
        self.stream = sys.stderr  # None when the caller closed descriptor 2.

    def __call__(self, completed, total, outcome):
        if self.stream is None:
            return
        percent = completed * 100 // total
        line = f"pytest-telescope: [{completed}/{total} {percent}%] group {outcome}\n"
        try:
            try:
                descriptor = self.stream.fileno()
            except (AttributeError, io.UnsupportedOperation):
                # An in-memory replacement has no descriptor and cannot fail at exit.
                self.stream.write(line)
            else:
                os.write(descriptor, line.encode("ascii"))
        except BlockingIOError:
            pass  # A full nonblocking pipe loses this line; a later one may fit.
        except (OSError, ValueError):
            self.stream = None  # The reader is gone, the disk is full or it was closed.


def main(argv=None):
    class Parser(argparse.ArgumentParser):
        def error(self, message):
            raise DeclarationError("invalid command-line arguments; consult --help")

    parser = Parser(prog="pytest-telescope")
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan_parser = subparsers.add_parser(
        "plan", help="preview routes and literal declarations without collecting"
    )
    plan_parser.add_argument("--dep-graph-cache-dir", type=str)
    deps_parser = subparsers.add_parser(
        "deps",
        help="inspect statically discovered definition dependencies and provenance",
    )
    deps_parser.add_argument("--cache-dir", type=Path)
    deps_parser.add_argument("--dep-graph-cache-dir", type=str)
    deps_parser.add_argument("--no-cache", action="store_true")
    deps_parser.add_argument("--suite", action="append", dest="suites")
    deps_parser.add_argument("--blast-radius", action="store_true")
    deps_parser.add_argument("--top", type=int)
    deps_parser.add_argument("targets", nargs="*")
    check_parser = subparsers.add_parser(
        "check",
        help="enforce declarative [tool.pytest_telescope.hygiene] dependency-graph ratchets",
    )
    check_parser.add_argument("--cache-dir", type=Path)
    check_parser.add_argument("--dep-graph-cache-dir", type=str)
    check_parser.add_argument("--no-cache", action="store_true")
    check_parser.add_argument("--suite", action="append", dest="suites")
    check_parser.add_argument("--strict-tighten", action="store_true")
    execution = subparsers.add_parser(
        "run", help="run ordinary cases and execute or reuse each scoped case"
    )
    execution.add_argument("--force", action="store_true")
    execution.add_argument("--no-cache", action="store_true")
    execution.add_argument("--explain", action="store_true")
    execution.add_argument("--collect-only", action="store_true")
    execution.add_argument("--cache-dir", type=Path)
    execution.add_argument("--dep-graph-cache-dir", type=str)
    execution.add_argument("--timeout", type=float, default=60)
    execution.add_argument("--execution-mode", choices=("case", "batch"))
    execution.add_argument("--fixture-guard", choices=("available-v1",))
    execution.add_argument("--workers", type=int)
    execution.add_argument("--result-store")
    execution.add_argument("--rootfs")
    execution.add_argument("--rootfs-python")
    execution.add_argument("--suite", action="append", dest="suites")
    execution.add_argument("arguments", nargs=argparse.REMAINDER)
    guard_context = None
    try:
        options = parser.parse_args(argv)
        if options.command == "run":
            guard_context = options.fixture_guard
        if options.command == "plan":
            from .plan import build_plan, render_plan

            result, maximum = build_plan(
                Path.cwd(), dep_graph_cache_dir=options.dep_graph_cache_dir
            )
            text = render_plan(result, maximum)
        elif options.command == "deps":
            if options.top is not None and not options.blast_radius:
                raise DeclarationError("--top requires --blast-radius")
            if options.top is not None and options.top < 1:
                raise DeclarationError("--top must be a positive integer")
            if options.blast_radius and options.targets:
                raise DeclarationError("--blast-radius does not accept positional targets")
            root_path = Path.cwd().resolve()
            state = (
                options.cache_dir.resolve()
                if options.cache_dir
                else root_path / ".pytest-telescope/cache"
            )
            manifest = load(
                root_path,
                cache_dir=state,
                dep_graph_cache_dir=options.dep_graph_cache_dir,
                suite_names=options.suites,
                use_dep_cache=not options.no_cache,
            )
            if manifest.dep_graph is None:
                raise DeclarationError(
                    "dependency_graph is not enabled in [tool.pytest_telescope.dependency_graph]"
                )
            try:
                if options.blast_radius:
                    from .hygiene import compute_blast_radius

                    effective_top = 20 if options.top is None else options.top
                    blast = compute_blast_radius(manifest, top=effective_top)
                    if not options.no_cache:
                        manifest.dep_graph.flush_cache()
                    result = {
                        **blast,
                        "cache_hits": manifest.dep_graph.cache_hits,
                        "cache_misses": manifest.dep_graph.cache_misses,
                        "snapshot_hit": manifest.dep_graph.snapshot_hit,
                        "tree_digest": manifest.dep_graph.tree_digest,
                    }
                else:
                    selected_targets = options.targets or manifest.inventory
                    explained = [manifest.dep_graph.explain(target) for target in selected_targets]
                    if not options.no_cache:
                        manifest.dep_graph.flush_cache()
                    result = {
                        "mode": "deps",
                        "python_roots": list(manifest.dep_graph.config.python_roots),
                        "cache_hits": manifest.dep_graph.cache_hits,
                        "cache_misses": manifest.dep_graph.cache_misses,
                        "snapshot_hit": manifest.dep_graph.snapshot_hit,
                        "tree_digest": manifest.dep_graph.tree_digest,
                        "targets": explained,
                    }
            finally:
                manifest.dep_graph.close_readers()
            text = render_json(result, manifest.max_output_bytes)
        elif options.command == "check":
            from .hygiene import evaluate_hygiene

            root_path = Path.cwd().resolve()
            state = (
                options.cache_dir.resolve()
                if options.cache_dir
                else root_path / ".pytest-telescope/cache"
            )
            manifest = load(
                root_path,
                cache_dir=state,
                dep_graph_cache_dir=options.dep_graph_cache_dir,
                suite_names=options.suites,
                use_dep_cache=not options.no_cache,
            )
            if manifest.dep_graph is None:
                raise DeclarationError(
                    "dependency_graph is not enabled in [tool.pytest_telescope.dependency_graph]"
                )
            try:
                result = evaluate_hygiene(manifest, strict_tighten=options.strict_tighten)
                if not options.no_cache:
                    manifest.dep_graph.flush_cache()
            finally:
                manifest.dep_graph.close_readers()
            text = render_json(result, manifest.max_output_bytes)
        else:
            arguments = (
                options.arguments[1:] if options.arguments[:1] == ["--"] else options.arguments
            )
            result, maximum = execute(
                Path.cwd(),
                force=options.force,
                no_cache=options.no_cache,
                explain=options.explain,
                collect_only=options.collect_only,
                cache_dir=options.cache_dir,
                dep_graph_cache_dir=options.dep_graph_cache_dir,
                timeout=options.timeout,
                arguments=arguments,
                workers=options.workers,
                suites=options.suites,
                execution_mode=options.execution_mode,
                fixture_guard=options.fixture_guard,
                result_store=options.result_store,
                rootfs=options.rootfs,
                rootfs_python=options.rootfs_python,
                on_group=GroupProgress(),
            )
            text = render_json(result, maximum)
        print(text)
        if result.get("status") == "infrastructure_error":
            return 3
        return (
            5
            if result.get("status") == "no_tests"
            else 1
            if result.get("status") == "failed"
            else 0
        )
    except KeyboardInterrupt:
        print(
            refusal_text(InfrastructureError("invocation interrupted"), fixture_guard=guard_context)
        )
        return 3
    except DeclarationError as exc:
        print(refusal_text(exc, fixture_guard=guard_context))
        return 4
    except InfrastructureError as exc:
        print(refusal_text(exc, fixture_guard=guard_context))
        return 3
    except (OSError, RecursionError, MemoryError):
        print(
            refusal_text(
                InfrastructureError("bounded project storage or parsing operation failed"),
                fixture_guard=guard_context,
            )
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
