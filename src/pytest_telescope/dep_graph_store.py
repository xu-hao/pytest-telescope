"""Concurrency-safe packed AST summary store and whole-repo dependency graph snapshots.

Provides:
- ``VerifiedDiskReader``: cached ``O_NOFOLLOW`` directory-descriptor reader and link checker
  preserving path-confinement and excluded-namespace guarantees.
- ``SummaryStore``: SQLite WAL-mode content-addressed store for per-file AST summaries keyed
  by ``(content_sha256, schema_version)``, supporting lock-free concurrent readers, atomic
  writers with ``busy_timeout``, bounded capacity, and automatic corruption recovery.
- ``SnapshotStore``: lock-free content-addressed whole-graph snapshots keyed by
  ``tree_digest`` (covering all scanned Python files' ``(rel_path, content_sha256, symlink_target)``,
  probed absent paths, ``root_listings`` top-level directory indices, ``config_digest``, and schema
  version), using a compact two-section compressed envelope so mismatched candidates fail before
  decompressing the graph body.
"""

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat as stat_mod
import tempfile
import time
import zlib
from pathlib import Path
from urllib.parse import quote

try:
    import fcntl
except ModuleNotFoundError:
    fcntl = None

from .model import (
    DeclarationError,
    InfrastructureError,
    canonical_path,
    excluded_namespace,
    excluded_path,
)

SNAPSHOT_VERSION = "dep-graph-snapshot-v2"
SNAPSHOT_MAGIC = b"PTDG1\n"
DB_FILENAME = "summaries.sqlite3"
REPAIR_LOCK_FILENAME = ".repair.lock"
MAX_CACHE_BYTES = 16 * 1024 * 1024
MAX_SUMMARY_ENTRIES = 100_000
MAX_HEADS = 16
MAX_SNAPSHOTS = 64
MAX_SNAPSHOT_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_GRAPH_BYTES = 256 * 1024 * 1024

_SQLITE_BUSY = getattr(sqlite3, "SQLITE_BUSY", 5)
_SQLITE_LOCKED = getattr(sqlite3, "SQLITE_LOCKED", 6)
_SQLITE_READONLY = getattr(sqlite3, "SQLITE_READONLY", 8)
_SQLITE_PERM = getattr(sqlite3, "SQLITE_PERM", 3)
_SQLITE_CORRUPT = getattr(sqlite3, "SQLITE_CORRUPT", 11)
_SQLITE_NOTADB = getattr(sqlite3, "SQLITE_NOTADB", 26)


class _UntrustedCachePathError(Exception):
    """Raised when a cache database or sidecar path fails confinement/ownership checks."""


def _is_corrupt_sqlite_error(exc: sqlite3.DatabaseError) -> bool:
    base_code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if base_code in (_SQLITE_CORRUPT, _SQLITE_NOTADB):
        return True
    if base_code in (_SQLITE_BUSY, _SQLITE_LOCKED, _SQLITE_READONLY, _SQLITE_PERM):
        return False
    msg = str(exc).lower()
    if any(token in msg for token in ("locked", "busy", "readonly", "permission")):
        return False
    if any(token in msg for token in ("not a database", "malformed", "corrupt")):
        return True
    return not isinstance(exc, sqlite3.OperationalError)


MAX_HEADS_FILE_BYTES = 64 * 1024
MAX_CACHED_DIR_FDS = 256
BUSY_TIMEOUT_MS = 5000
STALE_TMP_SECONDS = 300

_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


def is_digest(value) -> bool:
    return type(value) is str and _DIGEST_RE.match(value) is not None


def _safe_owned_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISDIR(st.st_mode):
        return False
    if st.st_uid != os.getuid():
        return False
    if (st.st_mode & 0o002) and not (st.st_mode & stat_mod.S_ISVTX):
        return False
    return True


def _safe_owned_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
        return False
    if st.st_uid != os.getuid():
        return False
    if st.st_mode & 0o002:
        return False
    return True


def _ensure_private_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return False
    return _safe_owned_dir(path)


def _read_bounded_file(path: Path, limit: int) -> bytes | None:
    if not _safe_owned_file(path):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                return None
            data = handle.read(limit + 1)
            if len(data) > limit:
                return None
            return data
    except OSError:
        return None


def _write_atomic_bytes(target: Path, payload: bytes, *, prefix: str = ".tmp-dg-") -> bool:
    if not _ensure_private_dir(target.parent):
        return False
    try:
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=prefix, suffix=".tmp")
    except OSError:
        return False
    try:
        os.chmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
        os.replace(tmp_name, target)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        return False


def _decompress_bounded(data: bytes, limit: int) -> bytes | None:
    try:
        decompressor = zlib.decompressobj()
        out = decompressor.decompress(data, limit + 1)
        if len(out) > limit or not decompressor.eof or decompressor.unconsumed_tail:
            return None
        tail = decompressor.flush()
        if len(out) + len(tail) > limit:
            return None
        return out + tail
    except zlib.error:
        return None


@contextlib.contextmanager
def _short_lock(lock_path: Path, timeout_seconds: float = 5.0):
    if fcntl is None:
        yield True
        return
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError:
        yield False
        return
    locked = False
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            yield False
            return
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    yield False
                    return
                time.sleep(0.01)
        yield True
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


class VerifiedDiskReader:
    """Bounded no-follow file/link reader using cached directory descriptors."""

    def __init__(self, root: Path, excluded: set[str], excluded_memo: dict):
        self.root = root
        self.root_str = str(root)
        self.excluded = excluded
        self.excluded_memo = excluded_memo
        self._root_fd: int | None = None
        self._dir_fds: dict[str, int | None] = {}
        self._open_order: list[str] = []

    def _ensure_root_fd(self) -> int | None:
        if self._root_fd is None:
            try:
                self._root_fd = os.open(self.root_str, os.O_RDONLY | os.O_DIRECTORY)
            except OSError:
                return None
        return self._root_fd

    def _get_dir_fd(self, parent_rel: str) -> int | None:
        if parent_rel == "":
            return self._ensure_root_fd()
        if parent_rel in self._dir_fds:
            return self._dir_fds[parent_rel]
        if "/" in parent_rel:
            grand, base = parent_rel.rsplit("/", 1)
        else:
            grand, base = "", parent_rel
        pfd = self._get_dir_fd(grand)
        if pfd is None:
            self._dir_fds[parent_rel] = None
            return None
        try:
            cfd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)
        except OSError:
            self._dir_fds[parent_rel] = None
            return None
        if len(self._open_order) >= MAX_CACHED_DIR_FDS:
            old_key = self._open_order.pop(0)
            old_fd = self._dir_fds.pop(old_key, None)
            if old_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(old_fd)
        self._dir_fds[parent_rel] = cfd
        self._open_order.append(parent_rel)
        return cfd

    def read_regular(self, rel: str, limit: int, *, oversize_msg: str) -> tuple[bytes, str] | None:
        if not canonical_path(rel) or excluded_namespace(
            self.root, rel, self.excluded, self.excluded_memo
        ):
            return None
        parent_rel, leaf = rel.rsplit("/", 1) if "/" in rel else ("", rel)
        dfd = self._get_dir_fd(parent_rel)
        if dfd is None:
            return None
        try:
            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except OSError:
            return None
        try:
            with os.fdopen(fd, "rb") as handle:
                before = os.fstat(handle.fileno())
                if not stat_mod.S_ISREG(before.st_mode):
                    return None
                content = handle.read(limit + 1)
                after = os.fstat(handle.fileno())
                if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_ino,
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                ):
                    raise InfrastructureError("input changed while freezing its snapshot")
                if len(content) > limit:
                    raise DeclarationError(oversize_msg)
                return content, hashlib.sha256(content).hexdigest()
        except OSError:
            return None

    def read_link(self, rel: str) -> str | None:
        if not canonical_path(rel) or excluded_namespace(
            self.root, rel, self.excluded, self.excluded_memo
        ):
            return None
        parent_rel, leaf = rel.rsplit("/", 1) if "/" in rel else ("", rel)
        dfd = self._get_dir_fd(parent_rel)
        if dfd is None:
            return None
        try:
            st = os.lstat(leaf, dir_fd=dfd)
            if not stat_mod.S_ISLNK(st.st_mode):
                return None
            text = os.readlink(leaf, dir_fd=dfd)
        except OSError:
            return None
        if os.path.isabs(text) or "\x00" in text:
            return None
        return text

    def lexists(self, rel: str) -> bool:
        if not canonical_path(rel):
            return False
        parent_rel, leaf = rel.rsplit("/", 1) if "/" in rel else ("", rel)
        dfd = self._get_dir_fd(parent_rel)
        if dfd is None:
            return False
        try:
            os.lstat(leaf, dir_fd=dfd)
            return True
        except OSError:
            return False

    def list_dir_entries(self, dir_rel: str) -> list[str] | None:
        """List sorted direct Python module/package entry names without following symlinks."""
        if dir_rel != ".":
            if not canonical_path(dir_rel):
                return None
            try:
                if excluded_namespace(self.root, dir_rel, self.excluded, self.excluded_memo):
                    return None
            except (OSError, DeclarationError):
                return None
            parent_rel = dir_rel
        else:
            parent_rel = ""
        dfd = self._get_dir_fd(parent_rel)
        if dfd is None:
            return None
        entries: list[str] = []
        try:
            with os.scandir(dfd) as it:
                for entry in it:
                    name = entry.name
                    if name.endswith(".py"):
                        if not name[:-3].isidentifier():
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        child_rel = name if dir_rel == "." else f"{dir_rel}/{name}"
                        if excluded_path(child_rel, self.excluded):
                            continue
                        entries.append(name)
                    elif name.isidentifier():
                        try:
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        child_rel = name if dir_rel == "." else f"{dir_rel}/{name}"
                        try:
                            if excluded_namespace(
                                self.root, child_rel, self.excluded, self.excluded_memo
                            ):
                                continue
                        except (OSError, DeclarationError):
                            continue
                        entries.append(name)
        except OSError:
            return None
        return sorted(set(entries))

    def close(self) -> None:
        for fd in list(self._dir_fds.values()):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        self._dir_fds.clear()
        self._open_order.clear()
        if self._root_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._root_fd)
            self._root_fd = None

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()


class SummaryStore:
    """SQLite WAL-mode content-addressed AST summary store."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.db_path = cache_dir / DB_FILENAME
        self._reader_conn: sqlite3.Connection | None = None

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close_reader()

    def _db_files_safe(self, *, allow_missing: bool = False) -> bool:
        if not _safe_owned_dir(self.cache_dir):
            return False
        if self.db_path.exists() or self.db_path.is_symlink():
            if not _safe_owned_file(self.db_path):
                return False
        elif not allow_missing:
            return False
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.db_path) + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                if not _safe_owned_file(sidecar):
                    return False
        return True

    def open_reader(self) -> sqlite3.Connection | None:
        if self._reader_conn is not None:
            return self._reader_conn
        if not self._db_files_safe():
            return None
        quoted = quote(str(self.db_path))
        uris = [f"file:{quoted}?mode=ro"]
        if not os.access(self.cache_dir, os.W_OK):
            uris.append(f"file:{quoted}?mode=ro&immutable=1")
        for uri in uris:
            conn = None
            try:
                conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0)
                conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                self._reader_conn = conn
                return conn
            except sqlite3.Error:
                if conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        conn.close()
                continue
        return None

    def close_reader(self) -> None:
        if self._reader_conn is not None:
            with contextlib.suppress(sqlite3.Error):
                self._reader_conn.close()
            self._reader_conn = None

    @staticmethod
    def _decode_row(sha: str, payload: bytes, checksum: str, parser_fn):
        if type(payload) is not bytes or not is_digest(checksum):
            return None
        if hashlib.sha256(payload).hexdigest() != checksum:
            return None
        raw_bytes = _decompress_bounded(payload, MAX_CACHE_BYTES)
        if raw_bytes is None:
            return None
        try:
            raw = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            return None
        return parser_fn(raw, sha)

    def get(self, sha: str, schema_version: str, parser_fn):
        if not is_digest(sha):
            return None
        own_conn = False
        conn = self._reader_conn
        if conn is None:
            conn = self.open_reader()
            if conn is None:
                return None
            own_conn = True
        try:
            row = conn.execute(
                "SELECT payload, checksum FROM summaries WHERE sha256 = ? AND schema_version = ?",
                (sha, schema_version),
            ).fetchone()
            if row is None:
                return None
            return self._decode_row(sha, row[0], row[1], parser_fn)
        except sqlite3.Error:
            return None
        finally:
            if own_conn:
                self.close_reader()

    def load_batch(self, shas: list[str] | set[str], schema_version: str, parser_fn) -> dict:
        valid_shas = [s for s in dict.fromkeys(shas) if is_digest(s)]
        if not valid_shas:
            return {}
        conn = self.open_reader()
        if conn is None:
            return {}
        out = {}
        try:
            chunk_size = 900
            for idx in range(0, len(valid_shas), chunk_size):
                chunk = valid_shas[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT sha256, payload, checksum FROM summaries "
                    f"WHERE schema_version = ? AND sha256 IN ({placeholders})",
                    (schema_version, *chunk),
                ).fetchall()
                for sha, payload, checksum in rows:
                    parsed = self._decode_row(sha, payload, checksum, parser_fn)
                    if parsed is not None:
                        out[sha] = parsed
        except sqlite3.Error:
            return out
        return out

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")

    def _write_rows_once(self, rows: list[tuple[str, str, bytes, str, int]]) -> None:
        if not self._db_files_safe(allow_missing=True):
            raise _UntrustedCachePathError("untrusted summary database path")
        conn = sqlite3.connect(
            str(self.db_path), timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None
        )
        try:
            with contextlib.suppress(OSError):
                os.chmod(self.db_path, 0o600)
            self._init_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS summaries (
                        sha256 TEXT NOT NULL,
                        schema_version TEXT NOT NULL,
                        payload BLOB NOT NULL,
                        checksum TEXT NOT NULL,
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY (sha256, schema_version)
                    ) WITHOUT ROWID
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_summaries_updated ON summaries (updated_at)"
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO summaries "
                    "(sha256, schema_version, payload, checksum, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
                (count,) = conn.execute("SELECT COUNT(*) FROM summaries").fetchone()
                if count > MAX_SUMMARY_ENTRIES:
                    excess = count - MAX_SUMMARY_ENTRIES
                    conn.execute(
                        "DELETE FROM summaries WHERE (sha256, schema_version) IN ("
                        "SELECT sha256, schema_version FROM summaries "
                        "ORDER BY updated_at ASC LIMIT ?)",
                        (excess,),
                    )
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        finally:
            with contextlib.suppress(sqlite3.Error):
                conn.close()

    def _db_readable_ok(self) -> bool:
        if not self._db_files_safe():
            return False
        quoted = quote(str(self.db_path))
        conn = None
        try:
            conn = sqlite3.connect(
                f"file:{quoted}?mode=ro",
                uri=True,
                timeout=BUSY_TIMEOUT_MS / 1000.0,
            )
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            row = conn.execute("PRAGMA quick_check(1)").fetchone()
            return row is not None and row[0] == "ok"
        except sqlite3.Error:
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()

    def _repair_corrupt_db(self) -> None:
        with _short_lock(self.cache_dir / REPAIR_LOCK_FILENAME) as acquired:
            if not acquired:
                return
            if not self._db_files_safe(allow_missing=True):
                return
            if self.db_path.exists() and self._db_readable_ok():
                return
            for path in (
                self.db_path,
                Path(str(self.db_path) + "-wal"),
                Path(str(self.db_path) + "-shm"),
            ):
                if _safe_owned_file(path):
                    with contextlib.suppress(OSError):
                        path.unlink()

    def write_batch(self, pending: dict, schema_version: str, serializer_fn) -> None:
        if not pending or not _ensure_private_dir(self.cache_dir):
            return
        now_ns = time.time_ns()
        rows: list[tuple[str, str, bytes, str, int]] = []
        for sha, parsed in pending.items():
            if not is_digest(sha):
                continue
            raw_bytes = json.dumps(
                serializer_fn(parsed), sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            if len(raw_bytes) > MAX_CACHE_BYTES:
                continue
            payload = zlib.compress(raw_bytes, level=1)
            checksum = hashlib.sha256(payload).hexdigest()
            rows.append((sha, schema_version, payload, checksum, now_ns))
        if not rows:
            return
        self.close_reader()
        repaired = False
        for attempt in range(3):
            try:
                self._write_rows_once(rows)
                return
            except _UntrustedCachePathError:
                return
            except sqlite3.DatabaseError as exc:
                if _is_corrupt_sqlite_error(exc) and not repaired:
                    repaired = True
                    self._repair_corrupt_db()
                    continue
                if not _is_corrupt_sqlite_error(exc) and attempt < 2:
                    time.sleep(0.02 * (attempt + 1))
                    continue
                return
            except (sqlite3.Error, OSError):
                return


def compute_config_digest(config, summary_version: str) -> str:
    payload = {
        "snapshot_version": SNAPSHOT_VERSION,
        "summary_version": summary_version,
        "enabled": config.enabled,
        "default_scoped": config.default_scoped,
        "python_roots": list(config.python_roots),
        "include_conftest": config.include_conftest,
        "cache": config.cache,
        "python_functions": list(config.python_functions),
        "edges": [[f"{k[0]}::{k[1]}", list(v)] for k, v in sorted(config.edges.items())],
        "overrides": [
            [
                k[0] if k[1] is None else f"{k[0]}::{k[1]}",
                {
                    "telescoped": ov.telescoped,
                    "discover": ov.discover,
                    "inputs": list(ov.inputs),
                    "edges": list(ov.edges),
                    "bundles": list(ov.bundles),
                    "distributions": list(ov.distributions),
                    "env": list(ov.env),
                    "tools": list(ov.tools),
                    "absent": list(ov.absent),
                    "cache": ov.cache,
                },
            ]
            for k, ov in sorted(
                config.overrides.items(), key=lambda item: (item[0][0], item[0][1] or "")
            )
        ],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def compute_tree_digest(
    config_digest: str,
    scanned_files: list[list],
    absent_probes: list[str],
    root_listings: list[list] | None = None,
) -> str:
    payload = {
        "version": SNAPSHOT_VERSION,
        "config_digest": config_digest,
        "scanned_files": scanned_files,
        "absent_probes": absent_probes,
        "root_listings": [] if root_listings is None else root_listings,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class SnapshotStore:
    """Lock-free content-addressed whole-graph snapshots and recent head index."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.snapshots_dir = cache_dir / "snapshots"
        self.heads_dir = cache_dir / "heads"

    def _head_path(self, config_digest: str) -> Path:
        return self.heads_dir / f"{config_digest}.json"

    def _snap_path(self, tree_digest: str) -> Path:
        return self.snapshots_dir / tree_digest[:2] / f"{tree_digest}.snap"

    def read_heads(self, config_digest: str) -> list[str]:
        if not is_digest(config_digest) or not _safe_owned_dir(self.heads_dir):
            return []
        raw = _read_bounded_file(self._head_path(config_digest), MAX_HEADS_FILE_BYTES)
        if raw is None:
            return []
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            return []
        if (
            type(data) is not dict
            or data.get("version") != SNAPSHOT_VERSION
            or data.get("config_digest") != config_digest
            or type(data.get("heads")) is not list
        ):
            return []
        return [h for h in data["heads"][:MAX_HEADS] if is_digest(h)]

    def _record_head(self, config_digest: str, tree_digest: str) -> None:
        if not _ensure_private_dir(self.heads_dir):
            return
        lock_path = self.heads_dir / f".{config_digest[:16]}.lock"
        with _short_lock(lock_path) as acquired:
            if not acquired:
                return
            existing = self.read_heads(config_digest)
            updated = [tree_digest, *(h for h in existing if h != tree_digest)][:MAX_HEADS]
            payload = json.dumps(
                {
                    "version": SNAPSHOT_VERSION,
                    "config_digest": config_digest,
                    "heads": updated,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            _write_atomic_bytes(self._head_path(config_digest), payload, prefix=".tmp-head-")

    def read_snapshot_manifest(
        self, tree_digest: str, expected_config_digest: str
    ) -> tuple[dict, tuple[bytes, str]] | None:
        """Read and validate only the compact manifest header/section of a snapshot.

        Returns ``(manifest_dict, (graph_z_bytes, graph_sha256))`` so callers only
        decompress the full graph payload after disk verification succeeds.
        """
        if not is_digest(tree_digest) or not _safe_owned_dir(self.snapshots_dir):
            return None
        snap_path = self._snap_path(tree_digest)
        if not _safe_owned_dir(snap_path.parent) or not _safe_owned_file(snap_path):
            return None
        try:
            fd = os.open(snap_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            with os.fdopen(fd, "rb") as handle:
                st = os.fstat(handle.fileno())
                if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                    return None
                if st.st_size > MAX_SNAPSHOT_BYTES or st.st_size < len(SNAPSHOT_MAGIC) + 70:
                    return None
                magic = handle.read(len(SNAPSHOT_MAGIC))
                if magic != SNAPSHOT_MAGIC:
                    return None
                digest_line = handle.readline(128)
                meta_line = handle.readline(256)
                if not digest_line.endswith(b"\n") or not meta_line.endswith(b"\n"):
                    return None
                hdr_tree = digest_line[:-1].decode("ascii", errors="strict")
                if hdr_tree != tree_digest:
                    return None
                parts = meta_line[:-1].decode("ascii", errors="strict").split(":")
                if len(parts) != 4:
                    return None
                manifest_sha, manifest_len_s, graph_sha, graph_len_s = parts
                if not is_digest(manifest_sha) or not is_digest(graph_sha):
                    return None
                manifest_len = int(manifest_len_s)
                graph_len = int(graph_len_s)
                if (
                    manifest_len <= 0
                    or graph_len <= 0
                    or manifest_len + graph_len > MAX_SNAPSHOT_BYTES
                ):
                    return None
                manifest_z = handle.read(manifest_len)
                if len(manifest_z) != manifest_len:
                    return None
                if hashlib.sha256(manifest_z).hexdigest() != manifest_sha:
                    return None
                manifest_raw = _decompress_bounded(manifest_z, MAX_MANIFEST_BYTES)
                if manifest_raw is None:
                    return None
                manifest = json.loads(manifest_raw.decode("utf-8"))
                if not self._valid_manifest(manifest, tree_digest, expected_config_digest):
                    return None
                graph_z = handle.read(graph_len + 1)
                if len(graph_z) != graph_len:
                    return None
                if hashlib.sha256(graph_z).hexdigest() != graph_sha:
                    return None
                return manifest, (graph_z, graph_sha)
        except (OSError, UnicodeError, ValueError, RecursionError):
            return None

    @staticmethod
    def decode_graph(graph_token: tuple[bytes, str]) -> dict | None:
        graph_z, _ = graph_token
        graph_raw = _decompress_bounded(graph_z, MAX_GRAPH_BYTES)
        if graph_raw is None:
            return None
        try:
            data = json.loads(graph_raw.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            return None
        return data if type(data) is dict else None

    @staticmethod
    def _valid_manifest(manifest, tree_digest: str, config_digest: str) -> bool:
        if type(manifest) is not dict:
            return False
        if (
            manifest.get("version") != SNAPSHOT_VERSION
            or manifest.get("tree_digest") != tree_digest
            or manifest.get("config_digest") != config_digest
        ):
            return False
        scanned = manifest.get("scanned_files")
        absent = manifest.get("absent_probes")
        covered = manifest.get("covered_files")
        root_listings = manifest.get("root_listings")
        if (
            type(scanned) is not list
            or type(absent) is not list
            or type(covered) is not list
            or type(root_listings) is not list
        ):
            return False
        for item in scanned:
            if type(item) is not list or len(item) != 3:
                return False
            rel, sha, link = item
            if not canonical_path(rel):
                return False
            if link is None:
                if not is_digest(sha):
                    return False
            else:
                if sha != "" or type(link) is not str or not link or "\x00" in link:
                    return False
        for rel in absent:
            if not canonical_path(rel):
                return False
        for rel in covered:
            if not canonical_path(rel):
                return False
        prev_root: str | None = None
        for item in root_listings:
            if type(item) is not list or len(item) != 2:
                return False
            root_rel, entries = item
            if type(root_rel) is not str or (root_rel != "." and not canonical_path(root_rel)):
                return False
            if prev_root is not None and root_rel <= prev_root:
                return False
            prev_root = root_rel
            if entries is not None:
                if type(entries) is not list:
                    return False
                prev_name: str | None = None
                for name in entries:
                    if (
                        type(name) is not str
                        or not name
                        or name in (".", "..")
                        or "/" in name
                        or "\\" in name
                        or "\x00" in name
                    ):
                        return False
                    if prev_name is not None and name <= prev_name:
                        return False
                    prev_name = name
        return compute_tree_digest(config_digest, scanned, absent, root_listings) == tree_digest

    def write_snapshot(
        self,
        tree_digest: str,
        config_digest: str,
        manifest_obj: dict,
        graph_obj: dict,
    ) -> bool:
        if not is_digest(tree_digest) or not is_digest(config_digest):
            return False
        if not _ensure_private_dir(self.cache_dir) or not _ensure_private_dir(self.snapshots_dir):
            return False
        snap_path = self._snap_path(tree_digest)
        manifest_raw = json.dumps(manifest_obj, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        graph_raw = json.dumps(graph_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(manifest_raw) > MAX_MANIFEST_BYTES or len(graph_raw) > MAX_GRAPH_BYTES:
            return False
        manifest_z = zlib.compress(manifest_raw, level=1)
        graph_z = zlib.compress(graph_raw, level=1)
        if len(manifest_z) + len(graph_z) > MAX_SNAPSHOT_BYTES:
            return False
        manifest_sha = hashlib.sha256(manifest_z).hexdigest()
        graph_sha = hashlib.sha256(graph_z).hexdigest()
        header = (
            SNAPSHOT_MAGIC
            + f"{tree_digest}\n".encode("ascii")
            + f"{manifest_sha}:{len(manifest_z)}:{graph_sha}:{len(graph_z)}\n".encode("ascii")
        )
        ok = _write_atomic_bytes(snap_path, header + manifest_z + graph_z, prefix=".tmp-snap-")
        if ok:
            self._record_head(config_digest, tree_digest)
            self._prune_snapshots()
        return ok

    def _prune_snapshots(self) -> None:
        if not _safe_owned_dir(self.snapshots_dir):
            return
        now = time.time()
        entries: list[tuple[int, Path]] = []
        try:
            with os.scandir(self.snapshots_dir) as buckets:
                for bucket in buckets:
                    if not bucket.is_dir(follow_symlinks=False):
                        continue
                    with os.scandir(bucket.path) as files:
                        for entry in files:
                            if entry.name.startswith(".tmp-"):
                                with contextlib.suppress(OSError):
                                    st = entry.stat(follow_symlinks=False)
                                    if now - st.st_mtime > STALE_TMP_SECONDS:
                                        os.unlink(entry.path)
                                continue
                            if entry.name.endswith(".snap") and entry.is_file(
                                follow_symlinks=False
                            ):
                                with contextlib.suppress(OSError):
                                    st = entry.stat(follow_symlinks=False)
                                    entries.append((st.st_mtime_ns, Path(entry.path)))
        except OSError:
            return
        if len(entries) > MAX_SNAPSHOTS:
            entries.sort(key=lambda item: item[0])
            for _, path in entries[: len(entries) - MAX_SNAPSHOTS]:
                if _safe_owned_file(path):
                    with contextlib.suppress(OSError):
                        path.unlink()
        if _safe_owned_dir(self.heads_dir):
            try:
                with os.scandir(self.heads_dir) as files:
                    for entry in files:
                        if entry.name.startswith(".tmp-"):
                            with contextlib.suppress(OSError):
                                st = entry.stat(follow_symlinks=False)
                                if now - st.st_mtime > STALE_TMP_SECONDS:
                                    os.unlink(entry.path)
            except OSError:
                return
