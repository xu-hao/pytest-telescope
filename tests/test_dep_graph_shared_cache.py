"""Tests for lock-free shared repo-level dependency-graph storage and tree snapshots."""

from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from pytest_telescope import controller, dep_graph, markers, model, plan
from pytest_telescope.dep_graph_store import SNAPSHOT_MAGIC, SummaryStore, _short_lock
from pytest_telescope.model import DeclarationError


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _mp_worker(
    proj_str: str,
    cache_str: str,
    dg_str: str,
    role: str,
    barrier,
    queue,
) -> None:
    """Child process worker exercising concurrent shared dep-graph readers and writers."""
    try:
        barrier.wait(timeout=30)
        proj = Path(proj_str)
        dg = Path(dg_str)
        cache = Path(cache_str)
        if role == "writer":
            for _ in range(3):
                manifest = model.load(proj, cache_dir=cache, dep_graph_cache_dir=dg)
                assert manifest.dep_graph is not None
                resolved, _ = manifest.dep_graph.resolve_file_union("tests/test_app.py")
                manifest.dep_graph.flush_cache()
                queue.put(("ok", sorted(resolved.inputs)))
        elif role == "collector":
            res = controller.run(
                proj,
                cache_dir=cache,
                dep_graph_cache_dir=dg,
                collect_only=True,
            )
            assert res["status"] == "passed"
            assert res["suites"] == ["default"]
            assert res["cases"]["collected"] == 1
            suite_files = sorted(res["collection"]["suites"][0]["files"])
            assert suite_files == ["tests/test_app.py"]
            queue.put(("ok", suite_files))
        else:
            for _ in range(3):
                planned = plan.make_plan(proj, dep_graph_cache_dir=dg)
                queue.put(("ok", sorted(planned["dependency_graph"]["files"]["tests/test_app.py"])))
    except BaseException as exc:
        queue.put(("err", repr(exc)))


def test_dep_graph_cache_dir_resolution_precedence_and_validation(tmp_path: Path):
    """Test resolution precedence, config relativity, in-project exclusion, and invalid values."""
    proj = tmp_path / "proj"
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
cache_dir = ".repo_dg_cache"
""",
    )
    _write(proj, "pkg/__init__.py", "")
    _write(proj, "pkg/helper.py", "VAL = 7\n")
    _write(
        proj,
        "tests/test_a.py",
        """\
from pkg.helper import VAL

def test_val():
    assert VAL == 7
""",
    )

    result_cache = tmp_path / "result_cache"
    explicit_dg = tmp_path / "explicit_dg"

    # 1. Explicit kwarg overrides pyproject config and result cache fallback.
    m_explicit = model.load(proj, cache_dir=result_cache, dep_graph_cache_dir=explicit_dg)
    assert m_explicit.dep_graph is not None
    assert m_explicit.dep_graph.cache_dir == explicit_dg.resolve()
    m_explicit.dep_graph.flush_cache()
    assert (explicit_dg / "summaries.sqlite3").is_file()
    assert not (proj / ".repo_dg_cache").exists()
    assert not (result_cache / "dep_graph").exists()

    # 2. Config relative cache_dir resolves against project root and stays excluded.
    m_cfg = model.load(proj, cache_dir=result_cache)
    assert m_cfg.dep_graph is not None
    assert m_cfg.dep_graph.cache_dir == (proj / ".repo_dg_cache").resolve()
    assert ".repo_dg_cache" in m_cfg.dep_graph.excluded
    m_cfg.dep_graph.flush_cache()
    assert (proj / ".repo_dg_cache" / "summaries.sqlite3").is_file()
    assert not (result_cache / "dep_graph").exists()

    # Subsequent load without dep_graph_cache_dir hits project config cache snapshot.
    m_cfg_warm = model.load(proj)
    assert m_cfg_warm.dep_graph is not None
    assert m_cfg_warm.dep_graph.snapshot_hit is True

    # 3. Invalid dep_graph_cache_dir inputs raise DeclarationError cleanly.
    for bad in ("", "   ", True, 123, "bad\x00dir", proj, str(proj)):
        with pytest.raises(DeclarationError):
            model.load(proj, dep_graph_cache_dir=bad)

    # 4. Fallback to <cache_dir>/dep_graph when neither explicit nor config is set.
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
cache_dir = "__ABS__"
""".replace("__ABS__", str(tmp_path / "abs_dg")),
    )
    m_abs = model.load(proj, cache_dir=result_cache)
    assert m_abs.dep_graph is not None
    assert m_abs.dep_graph.cache_dir == (tmp_path / "abs_dg").resolve()

    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    m_fallback = model.load(proj, cache_dir=result_cache)
    assert m_fallback.dep_graph is not None
    assert m_fallback.dep_graph.cache_dir == (result_cache / "dep_graph").resolve()

    # 5. Config validation rejects invalid dependency_graph.cache_dir even when enabled = false.
    for invalid_toml in ('""', "true", "42", '"."'):
        _write(
            proj,
            "pyproject.toml",
            f"""\
[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = false
cache_dir = {invalid_toml}
""",
        )
        with pytest.raises(DeclarationError):
            model.load(proj)


def test_cli_plan_deps_run_dep_graph_cache_dir(tmp_path: Path, monkeypatch, capsys):
    """CLI `deps`, `plan`, and `run` honor `--dep-graph-cache-dir` and keep result caches separate."""
    proj = tmp_path / "proj"
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(proj, "pkg/__init__.py", "")
    _write(proj, "pkg/math_ops.py", "def sq(x):\n    return x * x\n")
    _write(
        proj,
        "tests/test_cli.py",
        """\
from pkg.math_ops import sq

def test_sq():
    assert sq(4) == 16
""",
    )

    monkeypatch.chdir(proj)
    dg = tmp_path / "shared_dg"
    c1 = tmp_path / "c1"
    c2 = tmp_path / "c2"

    # Empty string --dep-graph-cache-dir is rejected cleanly (never treated as '.').
    assert controller.main(["plan", "--dep-graph-cache-dir", ""]) == 4
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["status"] == "declaration_error"

    # `plan` on empty dep_graph_cache_dir is strictly read-only.
    assert controller.main(["plan", "--dep-graph-cache-dir", str(dg)]) == 0
    plan_cold = json.loads(capsys.readouterr().out)
    assert "pkg/math_ops.py" in plan_cold["dependency_graph"]["files"]["tests/test_cli.py"]
    assert not dg.exists()

    # `deps` warms `dg` without writing into `c1`.
    assert controller.main(["deps", "--cache-dir", str(c1), "--dep-graph-cache-dir", str(dg)]) == 0
    deps_cold = json.loads(capsys.readouterr().out)
    assert deps_cold["snapshot_hit"] is False
    assert isinstance(deps_cold["tree_digest"], str) and len(deps_cold["tree_digest"]) == 64
    assert not c1.exists()
    assert (dg / "summaries.sqlite3").is_file()

    # Second `deps` with a fresh `c2` hits the tree snapshot.
    assert controller.main(["deps", "--cache-dir", str(c2), "--dep-graph-cache-dir", str(dg)]) == 0
    deps_warm = json.loads(capsys.readouterr().out)
    assert deps_warm["snapshot_hit"] is True
    assert deps_warm["tree_digest"] == deps_cold["tree_digest"]
    assert deps_warm["cache_misses"] == 0

    # `run --collect-only` works and keeps `plan` schema unchanged.
    assert (
        controller.main(
            ["run", "--collect-only", "--cache-dir", str(c1), "--dep-graph-cache-dir", str(dg)]
        )
        == 0
    )
    run_collect = json.loads(capsys.readouterr().out)
    assert run_collect["status"] == "passed"
    assert c1.exists()

    assert controller.main(["plan", "--dep-graph-cache-dir", str(dg)]) == 0
    plan_warm = json.loads(capsys.readouterr().out)
    assert plan_warm == plan_cold


def test_snapshot_hit_skips_ast_and_tarjan_and_merges_subsuites(tmp_path: Path, monkeypatch):
    """Full snapshot hit skips AST/Tarjan; shard partial hits merge into a full snapshot."""
    proj = tmp_path / "proj"
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]

[tool.pytest_telescope.suites.a]
test_roots = ["tests/test_a.py"]

[tool.pytest_telescope.suites.b]
test_roots = ["tests/test_b.py"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(proj, "pkg/__init__.py", "")
    _write(proj, "pkg/shared.py", "def val():\n    return 10\n")
    _write(proj, "pkg/only_a.py", "from pkg.shared import val\nA = val() + 1\n")
    _write(proj, "pkg/only_b.py", "from pkg.shared import val\nB = val() + 2\n")
    _write(
        proj,
        "tests/test_a.py",
        """\
from pkg.only_a import A

def test_a():
    assert A == 11
""",
    )
    _write(
        proj,
        "tests/test_b.py",
        """\
from pkg.only_b import B

def test_b():
    assert B == 12
""",
    )

    dg = tmp_path / "dg"
    c_a = tmp_path / "c_a"
    c_b = tmp_path / "c_b"
    c_all = tmp_path / "c_all"

    counts = {"extract": 0, "tarjan": 0, "markers_parse": 0}
    orig_extract = dep_graph.extract_file_summary
    orig_tarjan = dep_graph.DependencyGraph._compute_static_closure
    orig_parse = markers.parse_bounded

    def count_extract(*args, **kwargs):
        counts["extract"] += 1
        return orig_extract(*args, **kwargs)

    def count_tarjan(self, start):
        counts["tarjan"] += 1
        return orig_tarjan(self, start)

    def count_parse(content):
        counts["markers_parse"] += 1
        return orig_parse(content)

    monkeypatch.setattr(dep_graph, "extract_file_summary", count_extract)
    monkeypatch.setattr(dep_graph.DependencyGraph, "_compute_static_closure", count_tarjan)
    monkeypatch.setattr(markers, "parse_bounded", count_parse)

    # Shard A warms suite a.
    m_a = model.load(proj, cache_dir=c_a, dep_graph_cache_dir=dg, suite_names=["a"])
    assert m_a.dep_graph is not None
    assert m_a.dep_graph.snapshot_hit is False
    m_a.dep_graph.flush_cache()
    assert counts["extract"] >= 3
    assert counts["tarjan"] >= 1

    # Shard B reuses shared pkg/shared.py and parses only B's files, then merges snapshot.
    counts = {"extract": 0, "tarjan": 0, "markers_parse": 0}
    m_b = model.load(proj, cache_dir=c_b, dep_graph_cache_dir=dg, suite_names=["b"])
    assert m_b.dep_graph is not None
    assert m_b.dep_graph.snapshot_hit is False
    assert m_b.dep_graph.cache_hits >= 1
    m_b.dep_graph.flush_cache()

    # Shard A again STILL hits cleanly (heads keep recent covered snapshots AND merged snapshot).
    counts = {"extract": 0, "tarjan": 0, "markers_parse": 0}
    m_all = model.load(proj, cache_dir=c_all, dep_graph_cache_dir=dg)
    assert m_all.dep_graph is not None
    assert m_all.dep_graph.snapshot_hit is True
    assert counts == {"extract": 0, "tarjan": 0, "markers_parse": 0}

    # First controller.run after snapshot warmup skips AST parsing completely;
    # second controller.run with a fresh result cache_dir ALSO skips Tarjan item recomputation!
    counts = {"extract": 0, "tarjan": 0, "markers_parse": 0}
    res_cold = controller.run(proj, cache_dir=c_all, dep_graph_cache_dir=dg, collect_only=True)
    assert res_cold["status"] == "passed"
    assert counts["extract"] == 0 and counts["markers_parse"] == 0

    counts = {"extract": 0, "tarjan": 0, "markers_parse": 0}
    res_warm = controller.run(
        proj, cache_dir=tmp_path / "c_other", dep_graph_cache_dir=dg, collect_only=True
    )
    assert res_warm["status"] == "passed"
    assert counts == {"extract": 0, "tarjan": 0, "markers_parse": 0}


def test_tree_digest_invalidation_and_worktree_sharing(tmp_path: Path):
    """Test invalidation across edits, added conftest/shadow files, deletions, symlinks, config, and worktrees."""
    proj = tmp_path / "proj"
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
python_roots = ["alt", "pkg"]
""",
    )
    _write(proj, "alt/.keep", "")
    _write(proj, "pkg/helper.py", "def num():\n    return 1\n")
    _write(proj, "pkg/extra_v1.py", "X = 1\n")
    _write(proj, "pkg/extra_v2.py", "X = 2\n")
    (proj / "pkg/active.py").symlink_to("extra_v1.py")
    _write(
        proj,
        "tests/sub/test_one.py",
        """\
from helper import num
import active

def test_x():
    assert num() == 1 and active.X >= 1
""",
    )

    dg = tmp_path / "dg"
    m0 = model.load(proj, dep_graph_cache_dir=dg)
    assert m0.dep_graph is not None
    assert m0.dep_graph.snapshot_hit is False
    assert "pkg/helper.py" in m0.dep_graph.resolve_file_union("tests/sub/test_one.py")[0].inputs
    assert "pkg/extra_v1.py" in m0.dep_graph.resolve_file_union("tests/sub/test_one.py")[0].inputs
    m0.dep_graph.flush_cache()
    td0 = m0.dep_graph.tree_digest
    assert td0 is not None

    # Identical second tree at another path (simulating second git worktree) shares the snapshot!
    proj2 = tmp_path / "worktree2"
    _write(proj2, "pyproject.toml", (proj / "pyproject.toml").read_text(encoding="utf-8"))
    _write(proj2, "alt/.keep", "")
    _write(proj2, "pkg/helper.py", "def num():\n    return 1\n")
    _write(proj2, "pkg/extra_v1.py", "X = 1\n")
    _write(proj2, "pkg/extra_v2.py", "X = 2\n")
    (proj2 / "pkg/active.py").symlink_to("extra_v1.py")
    _write(
        proj2,
        "tests/sub/test_one.py",
        (proj / "tests/sub/test_one.py").read_text(encoding="utf-8"),
    )
    m_wt = model.load(proj2, dep_graph_cache_dir=dg)
    assert m_wt.dep_graph is not None
    assert m_wt.dep_graph.snapshot_hit is True
    assert m_wt.dep_graph.tree_digest == td0

    # 1. File edit: only edited file misses SQLite summary; snapshot misses & updates digest.
    _write(proj, "pkg/helper.py", "def num():\n    return 2\n")
    m1 = model.load(proj, dep_graph_cache_dir=dg)
    assert m1.dep_graph is not None
    assert m1.dep_graph.snapshot_hit is False
    assert m1.dep_graph.cache_misses == 1
    assert m1.dep_graph.cache_hits >= 2
    m1.dep_graph.flush_cache()
    assert m1.dep_graph.tree_digest != td0

    # 2. Symlink target change: pkg/active.py -> extra_v2.py invalidates snapshot.
    (proj / "pkg/active.py").unlink()
    (proj / "pkg/active.py").symlink_to("extra_v2.py")
    m2 = model.load(proj, dep_graph_cache_dir=dg)
    assert m2.dep_graph is not None
    assert m2.dep_graph.snapshot_hit is False
    inputs2 = m2.dep_graph.resolve_file_union("tests/sub/test_one.py")[0].inputs
    assert "pkg/extra_v2.py" in inputs2
    assert "pkg/extra_v1.py" not in inputs2
    m2.dep_graph.flush_cache()

    # 3. Added shadowing module in higher-precedence python_roots (`alt/helper.py`) invalidates!
    _write(proj, "alt/helper.py", "def num():\n    return 99\n")
    m3 = model.load(proj, dep_graph_cache_dir=dg)
    assert m3.dep_graph is not None
    assert m3.dep_graph.snapshot_hit is False
    inputs3 = m3.dep_graph.resolve_file_union("tests/sub/test_one.py")[0].inputs
    assert "alt/helper.py" in inputs3
    assert "pkg/helper.py" not in inputs3
    m3.dep_graph.flush_cache()

    # 4. Reverting to earlier tree state (deleting alt/helper.py) hits historical snapshot T2!
    td2 = m2.dep_graph.tree_digest
    (proj / "alt/helper.py").unlink()
    m4 = model.load(proj, dep_graph_cache_dir=dg)
    assert m4.dep_graph is not None
    assert m4.dep_graph.snapshot_hit is True
    assert m4.dep_graph.tree_digest == td2
    assert "pkg/helper.py" in m4.dep_graph.resolve_file_union("tests/sub/test_one.py")[0].inputs
    m4.dep_graph.flush_cache()

    # 5. Adding conftest.py along parent chain (covered by absent_probes) invalidates snapshot;
    # adding a brand-new module and then deleting it invalidates into a fresh digest cleanly.
    _write(proj, "tests/sub/conftest.py", "def helper_fixture():\n    return 5\n")
    m5 = model.load(proj, dep_graph_cache_dir=dg)
    assert m5.dep_graph is not None
    assert m5.dep_graph.snapshot_hit is False
    assert (
        "tests/sub/conftest.py"
        in m5.dep_graph.resolve_file_union("tests/sub/test_one.py")[0].inputs
    )
    m5.dep_graph.flush_cache()

    (proj / "tests/sub/conftest.py").unlink()
    _write(proj, "pkg/temp_dep.py", "T = 7\n")
    _write(
        proj,
        "tests/sub/test_one.py",
        """\
from helper import num
import active
from temp_dep import T

def test_x():
    assert num() == 1 and active.X >= 1 and T == 7
""",
    )
    m_with_new = model.load(proj, dep_graph_cache_dir=dg)
    assert m_with_new.dep_graph is not None
    assert (
        "pkg/temp_dep.py"
        in m_with_new.dep_graph.resolve_file_union("tests/sub/test_one.py")[0].inputs
    )
    m_with_new.dep_graph.flush_cache()

    # Delete a newly created file cleanly: note we also remove its import after testing delete/edit.
    (proj / "pkg/temp_dep.py").unlink()
    _write(
        proj,
        "tests/sub/test_one.py",
        """\
from helper import num
import active

def test_x():
    assert num() == 1 and active.X >= 1
""",
    )

    # 6. Config changes invalidate snapshot cleanly across every dependency_graph setting.
    _write(proj, "pkg/extra_data.txt", "abc")
    base_toml = (
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
        '[tool.pytest_telescope.dependency_graph]\nenabled = true\npython_roots = ["alt", "pkg"]\n'
    )
    _write(proj, "pyproject.toml", base_toml)
    mb = model.load(proj, dep_graph_cache_dir=dg)
    assert mb.dep_graph is not None
    mb.dep_graph.flush_cache()
    assert model.load(proj, dep_graph_cache_dir=dg).dep_graph.snapshot_hit is True

    for cfg_snippet in (
        'edges = { "tests/sub/test_one.py" = ["pkg/extra_data.txt"] }',
        '[tool.pytest_telescope.dependency_graph.overrides."tests/sub/test_one.py"]\n'
        'inputs = ["pkg/extra_data.txt"]',
        'python_roots = ["pkg", "alt"]',
        "default_scoped = false",
        "include_conftest = false",
    ):
        if cfg_snippet == "default_scoped = false":
            toml = (
                '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
                "[tool.pytest_telescope.dependency_graph]\nenabled = true\n"
                "default_scoped = false\n"
                '[tool.pytest_telescope.dependency_graph.overrides."tests/sub/test_one.py"]\n'
                "telescoped = true\n"
            )
        elif cfg_snippet.startswith("["):
            toml = base_toml + f"{cfg_snippet}\n"
        else:
            toml = (
                '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
                "[tool.pytest_telescope.dependency_graph]\nenabled = true\n"
                f"{cfg_snippet}\n"
            )
        _write(proj, "pyproject.toml", toml)
        mc = model.load(proj, dep_graph_cache_dir=dg)
        assert mc.dep_graph is not None
        assert mc.dep_graph.snapshot_hit is False
        assert mc.dep_graph.config_digest != mb.dep_graph.config_digest
        mc.dep_graph.flush_cache()
        mc_warm = model.load(proj, dep_graph_cache_dir=dg)
        assert mc_warm.dep_graph is not None
        assert mc_warm.dep_graph.snapshot_hit is True

    _write(
        proj,
        "pyproject.toml",
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
        "[tool.pytest_telescope.dependency_graph]\nenabled = false\n",
    )
    assert model.load(proj, dep_graph_cache_dir=dg).dep_graph is None


def test_concurrent_readers_and_writers_lock_free(tmp_path: Path):
    """Multi-process & multi-thread readers/writers share dep_graph_cache_dir without deadlocking."""
    proj = tmp_path / "proj"
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(proj, "pkg/__init__.py", "")
    for i in range(12):
        _write(proj, f"pkg/m_{i}.py", f"def f_{i}():\n    return {i}\n")
    _write(
        proj,
        "tests/test_app.py",
        "\n".join(f"from pkg.m_{i} import f_{i}" for i in range(12))
        + "\n\ndef test_sum():\n    assert sum(["
        + ", ".join(f"f_{i}()" for i in range(12))
        + "]) == 66\n",
    )

    dg = tmp_path / "shared_dg"

    # Multi-thread concurrent readers and writers.
    def thread_task(idx: int) -> list[str]:
        cache_i = tmp_path / f"tc_{idx}"
        m = model.load(proj, cache_dir=cache_i, dep_graph_cache_dir=dg)
        assert m.dep_graph is not None
        res, _ = m.dep_graph.resolve_file_union("tests/test_app.py")
        if idx % 2 == 0:
            m.dep_graph.flush_cache()
        return sorted(res.inputs)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(thread_task, range(16)))
    expected_inputs = results[0]
    assert all(r == expected_inputs for r in results)

    # Multi-process spawn writers, collect_only runner, and read-only plan readers simultaneously.
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(6)
    queue = ctx.Queue()
    roles = ["writer", "writer", "collector", "collector", "reader", "reader"]
    procs = [
        ctx.Process(
            target=_mp_worker,
            args=(str(proj), str(tmp_path / f"pc_{i}"), str(dg), role, barrier, queue),
        )
        for i, role in enumerate(roles)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0

    outcomes = [queue.get(timeout=5) for _ in range(14)]
    errors = [item for item in outcomes if item[0] != "ok"]
    assert not errors, errors

    # Exclusive lock on result cache c_locked does NOT block runs using c_other + shared dg!
    import fcntl

    c_locked = tmp_path / "c_locked"
    c_locked.mkdir(parents=True, exist_ok=True)
    with open(c_locked / "lock", "w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            other_res = controller.run(
                proj,
                cache_dir=tmp_path / "c_unlocked",
                dep_graph_cache_dir=dg,
                collect_only=True,
            )
            assert other_res["status"] == "passed"
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    # Read-only dep_graph_cache_dir (chmod 0555) still serves lock-free snapshot readers AND
    # falls back to immutable=1 SQLite reads on a snapshot miss when a file changes on disk.
    for p in dg.rglob("*"):
        if p.is_dir():
            p.chmod(0o555)
        elif p.is_file():
            p.chmod(0o444)
    dg.chmod(0o555)
    try:
        m_ro = model.load(proj, dep_graph_cache_dir=dg)
        assert m_ro.dep_graph is not None
        assert m_ro.dep_graph.snapshot_hit is True
        # Flush on a read-only cache dir never crashes.
        m_ro.dep_graph._snapshot_dirty = True
        m_ro.dep_graph.flush_cache()

        # Snapshot miss in 0555 dir still hits SQLite summaries for unchanged files via immutable=1!
        _write(proj, "pkg/m_0.py", "def f_0():\n    return 100\n")
        m_ro_edit = model.load(proj, dep_graph_cache_dir=dg)
        assert m_ro_edit.dep_graph is not None
        assert m_ro_edit.dep_graph.snapshot_hit is False
        assert m_ro_edit.dep_graph.cache_misses == 1
        assert m_ro_edit.dep_graph.cache_hits >= 10
        _write(proj, "pkg/m_0.py", "def f_0():\n    return 0\n")
    finally:
        dg.chmod(0o700)
        for p in dg.rglob("*"):
            if p.is_dir():
                p.chmod(0o700)
            elif p.is_file():
                p.chmod(0o600)


def test_corrupt_cache_and_untrusted_symlink_recovery(tmp_path: Path):
    """Corrupt SQLite/snapshots/heads and untrusted symlinks inside cache never crash runs."""
    proj = tmp_path / "proj"
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(proj, "pkg/__init__.py", "")
    _write(proj, "pkg/lib.py", "VAL = 3\n")
    _write(
        proj,
        "tests/test_r.py",
        """\
from pkg.lib import VAL

def test_r():
    assert VAL == 3
""",
    )

    dg = tmp_path / "dg"
    m0 = model.load(proj, dep_graph_cache_dir=dg)
    assert m0.dep_graph is not None
    m0.dep_graph.flush_cache()
    snap_paths = list((dg / "snapshots").rglob("*.snap"))
    head_paths = list((dg / "heads").glob("*.json"))
    db_path = dg / "summaries.sqlite3"
    assert snap_paths and head_paths and db_path.is_file()

    # 1. Forged snapshot with bad checksum / path traversal gets ignored cleanly.
    raw_blob = snap_paths[0].read_bytes()
    header_end = raw_blob.index(b"\n", len(SNAPSHOT_MAGIC))
    body_start = header_end + 1
    bad_graph = zlib.compress(json.dumps({"file_meta": {"../escape.py": []}}).encode("utf-8"))
    snap_paths[0].write_bytes(raw_blob[:body_start] + bad_graph)
    m_bad_snap = model.load(proj, dep_graph_cache_dir=dg)
    assert m_bad_snap.dep_graph is not None
    assert m_bad_snap.dep_graph.snapshot_hit is False

    # 2. Truncated snapshot & corrupt head JSON recover cleanly.
    snap_paths[0].write_bytes(raw_blob[: len(SNAPSHOT_MAGIC) + 4])
    head_paths[0].write_text("{truncated", encoding="utf-8")
    m_trunc = model.load(proj, dep_graph_cache_dir=dg)
    assert m_trunc.dep_graph is not None
    assert m_trunc.dep_graph.snapshot_hit is False
    m_trunc.dep_graph.flush_cache()

    # 3. Corrupt SQLite DB + garbage WAL recover and rebuild clean DB when snapshots are also invalidated.
    for sp in (dg / "snapshots").rglob("*.snap"):
        sp.unlink()
    db_path.write_bytes(b"not a sqlite file" * 100)
    Path(str(db_path) + "-wal").write_bytes(b"corrupt wal")
    m_db_corrupt = model.load(proj, dep_graph_cache_dir=dg)
    assert m_db_corrupt.dep_graph is not None
    m_db_corrupt.dep_graph.flush_cache()
    with sqlite3.connect(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM summaries").fetchone()[0]
    assert count >= 2

    # Also corrupt only the WAL sidecar on a valid DB and verify recovery on edit.
    Path(str(db_path) + "-wal").write_bytes(b"corrupt sidecar wal")
    _write(proj, "pkg/lib.py", "VAL = 4\n")
    m_wal_corrupt = model.load(proj, dep_graph_cache_dir=dg)
    assert m_wal_corrupt.dep_graph is not None
    m_wal_corrupt.dep_graph.flush_cache()
    with sqlite3.connect(db_path) as conn:
        count2 = conn.execute("SELECT COUNT(*) FROM summaries").fetchone()[0]
    assert count2 >= 2

    # 4. Untrusted symlink inside dep_graph_cache_dir (pointing outside) is never followed/written,
    # including pre-planted -wal/-shm sidecar symlinks when summaries.sqlite3 does not yet exist.
    outside_secret = tmp_path / "outside_target.txt"
    outside_secret.write_text("KEEP", encoding="utf-8")
    for p in dg.rglob("*"):
        if p.is_file() or p.is_symlink():
            p.unlink()
    db_path.symlink_to(outside_secret)
    m_sym = model.load(proj, dep_graph_cache_dir=dg)
    assert m_sym.dep_graph is not None
    m_sym.dep_graph.flush_cache()
    assert outside_secret.read_text(encoding="utf-8") == "KEEP"

    db_path.unlink()
    wal_path = Path(str(db_path) + "-wal")
    wal_path.symlink_to(outside_secret)
    m_wal_sym = model.load(proj, dep_graph_cache_dir=dg)
    assert m_wal_sym.dep_graph is not None
    m_wal_sym.dep_graph.flush_cache()
    assert not db_path.exists()
    assert outside_secret.read_text(encoding="utf-8") == "KEEP"
    wal_path.unlink()


def test_short_lock_and_transient_sqlite_busy_do_not_destroy_live_db(tmp_path: Path, monkeypatch):
    """_short_lock yields False cleanly on contention/symlinks; transient busy never unlinks DB."""
    import fcntl

    lock_file = tmp_path / "test.lock"
    with open(lock_file, "w", encoding="utf-8") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with _short_lock(lock_file, timeout_seconds=0.05) as acquired:
                assert acquired is False
        finally:
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)

    sym_target = tmp_path / "real_target.txt"
    sym_target.write_text("UNMODIFIED", encoding="utf-8")
    sym_lock = tmp_path / "sym.lock"
    sym_lock.symlink_to(sym_target)
    with _short_lock(sym_lock, timeout_seconds=0.05) as acquired:
        assert acquired is False
    assert sym_target.read_text(encoding="utf-8") == "UNMODIFIED"

    # Transient OperationalError (database is locked) must never trigger _repair_corrupt_db().
    dg = tmp_path / "dg_busy"
    dg.mkdir()
    store = SummaryStore(dg)
    sentinel_sha = "a" * 64
    from pytest_telescope.dep_graph import CACHE_VERSION, extract_file_summary

    dummy_summary, _ = extract_file_summary(b"x = 1\n", sentinel_sha)
    store.write_batch({sentinel_sha: dummy_summary}, CACHE_VERSION, lambda s: {"sha256": s.sha256})
    assert store.db_path.is_file()
    orig_inode = store.db_path.stat().st_ino

    repair_calls = []
    monkeypatch.setattr(store, "_repair_corrupt_db", lambda: repair_calls.append(1))
    monkeypatch.setattr(
        store,
        "_write_rows_once",
        lambda rows: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
    )
    store.write_batch({"b" * 64: dummy_summary}, CACHE_VERSION, lambda s: {"sha256": s.sha256})
    assert not repair_calls
    assert store.db_path.is_file()
    assert store.db_path.stat().st_ino == orig_inode


def test_mixed_ordinary_and_probed_unsummarized_snapshots(tmp_path: Path):
    """Mixed ordinary+scoped suites and probed-but-unsummarized edge/init targets hit snapshots."""
    proj = tmp_path / "proj"
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.dependency_graph.overrides."tests/test_discovered_false.py"]
discover = false
edges = ["pkg/edge_target.py::target_fn"]
""",
    )
    _write(proj, "pkg/__init__.py", "")
    _write(proj, "pkg/sub/__init__.py", "")
    _write(proj, "pkg/sub/helper.py", "VAL = 11\n")
    _write(proj, "pkg/edge_target.py", "def target_fn():\n    return 22\n")
    _write(proj, "pkg/deleted_later.py", "DEL = 33\n")
    _write(
        proj,
        "tests/test_scoped.py",
        """\
from pkg.sub.helper import VAL
from pkg.deleted_later import DEL

def test_scoped():
    assert VAL + DEL == 44
""",
    )
    _write(
        proj,
        "tests/test_discovered_false.py",
        """\
def test_df():
    from pkg.edge_target import target_fn
    assert target_fn() == 22
""",
    )
    _write(
        proj,
        "tests/test_ordinary.py",
        """\
import pytest
from pkg.sub.helper import VAL

pytestmark = pytest.mark.telescope(telescoped=False)

def test_ord():
    assert VAL == 11
""",
    )

    dg = tmp_path / "dg"
    m1 = model.load(proj, dep_graph_cache_dir=dg)
    assert m1.dep_graph is not None
    assert m1.ordinary_files["default"] == ["tests/test_ordinary.py"]
    assert "pkg/sub/__init__.py" in m1.pool.inputs
    assert "pkg/edge_target.py" in m1.pool.inputs
    m1.dep_graph.flush_cache()

    # Repeat load hits snapshot despite ordinary test file, sub/__init__.py, and discover=False edge!
    m2 = model.load(proj, dep_graph_cache_dir=dg)
    assert m2.dep_graph is not None
    assert m2.dep_graph.snapshot_hit is True
    assert m2.dep_graph.cache_misses == 0

    # Opting ordinary test back into scoping invalidates snapshot and resolves its dependencies.
    _write(
        proj,
        "tests/test_ordinary.py",
        """\
from pkg.sub.helper import VAL

def test_ord():
    assert VAL == 11
""",
    )
    m3 = model.load(proj, dep_graph_cache_dir=dg)
    assert m3.dep_graph is not None
    assert m3.dep_graph.snapshot_hit is False
    assert "tests/test_ordinary.py" in m3.scoped_files["default"]
    assert (
        "pkg/sub/helper.py" in m3.dep_graph.resolve_file_union("tests/test_ordinary.py")[0].inputs
    )
    m3.dep_graph.flush_cache()

    # Deleting a scanned Python file to a brand-new tree state invalidates snapshot cleanly.
    (proj / "pkg/deleted_later.py").unlink()
    _write(
        proj,
        "tests/test_scoped.py",
        """\
from pkg.sub.helper import VAL

def test_scoped():
    assert VAL == 11
""",
    )
    m4 = model.load(proj, dep_graph_cache_dir=dg)
    assert m4.dep_graph is not None
    assert m4.dep_graph.snapshot_hit is False
    assert "pkg/deleted_later.py" not in m4.pool.inputs


def test_failed_and_no_cache_runs_never_write_dep_graph_cache(tmp_path: Path):
    """Failed runs, --no-cache, and dependency_graph.cache=false never write dep_graph_cache_dir."""
    proj = tmp_path / "proj"
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(proj, "pkg/__init__.py", "")
    _write(proj, "pkg/mod.py", "X = 5\n")
    _write(
        proj,
        "tests/test_f.py",
        """\
from pkg.mod import X

def test_fail():
    assert X == 999
""",
    )

    dg_fail = tmp_path / "dg_fail"
    res_fail = controller.run(proj, cache_dir=tmp_path / "c_fail", dep_graph_cache_dir=dg_fail)
    assert res_fail["status"] == "failed"
    assert not dg_fail.exists()

    # Passing test with no_cache=True writes nothing to dep_graph_cache_dir.
    _write(
        proj,
        "tests/test_f.py",
        """\
from pkg.mod import X

def test_pass():
    assert X == 5
""",
    )
    dg_nocache = tmp_path / "dg_nocache"
    res_nc = controller.run(
        proj, cache_dir=tmp_path / "c_nc", dep_graph_cache_dir=dg_nocache, no_cache=True
    )
    assert res_nc["status"] == "passed"
    assert not dg_nocache.exists()

    # Passing test with dependency_graph.cache=false writes nothing to dep_graph_cache_dir.
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
cache = false
""",
    )
    dg_cfg_false = tmp_path / "dg_cfg_false"
    res_cf = controller.run(proj, cache_dir=tmp_path / "c_cf", dep_graph_cache_dir=dg_cfg_false)
    assert res_cf["status"] == "passed"
    assert not dg_cfg_false.exists()

    # Result cache reuse on a passing run STILL populates a fresh shared dep_graph_cache_dir.
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
cache = true
""",
    )
    warm_res_cache = tmp_path / "c_reused"
    assert (
        controller.run(proj, cache_dir=warm_res_cache, dep_graph_cache_dir=tmp_path / "dg_prime")[
            "status"
        ]
        == "passed"
    )
    dg_fresh = tmp_path / "dg_fresh_after_reuse"
    reused_run = controller.run(proj, cache_dir=warm_res_cache, dep_graph_cache_dir=dg_fresh)
    assert reused_run["status"] == "passed"
    assert reused_run["counts"]["reused"] == 1
    assert model.load(proj, dep_graph_cache_dir=dg_fresh).dep_graph.snapshot_hit is True


def test_corrupt_snapshot_budget_falls_back_and_fds_close_cleanly(tmp_path: Path, monkeypatch):
    """Out-of-bounds snapshot budget falls back without crashing, and FDs are never leaked."""
    proj = tmp_path / "proj"
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(proj, "pkg/__init__.py", "")
    _write(proj, "pkg/item.py", "K = 1\n")
    _write(
        proj,
        "tests/test_fd.py",
        """\
from pkg.item import K

def test_ok():
    assert K == 1
""",
    )
    dg = tmp_path / "dg"
    m0 = model.load(proj, dep_graph_cache_dir=dg)
    m0.dep_graph.flush_cache()

    # Corrupt budget metadata inside snapshot JSON -> must rebuild cleanly instead of raising.
    from pytest_telescope.dep_graph_store import SnapshotStore

    orig_decode = SnapshotStore.decode_graph
    monkeypatch.setattr(
        SnapshotStore,
        "decode_graph",
        staticmethod(
            lambda token: {
                **(orig_decode(token) or {}),
                "file_meta": {
                    k: [v[0], v[1], markers.MAX_NODES + 50, v[3], v[4]]
                    for k, v in (orig_decode(token) or {})["file_meta"].items()
                },
            }
        ),
    )
    m_bad_budget = model.load(proj, dep_graph_cache_dir=dg)
    assert m_bad_budget.dep_graph is not None
    assert m_bad_budget.dep_graph.snapshot_hit is False
    monkeypatch.undo()

    # Verify plan, deps CLI, and run close all directory & SQLite descriptors cleanly.
    def open_target_fds() -> set[str]:
        targets = set()
        for name in os.listdir("/proc/self/fd"):
            try:
                target = os.readlink(f"/proc/self/fd/{name}")
            except OSError:
                continue
            if str(proj) in target or str(dg) in target:
                targets.add(target)
        return targets

    before = open_target_fds()
    plan.make_plan(proj, dep_graph_cache_dir=dg)
    assert open_target_fds() == before
    monkeypatch.chdir(proj)
    assert controller.main(["deps", "--dep-graph-cache-dir", str(dg)]) == 0
    assert open_target_fds() == before
    assert (
        controller.run(
            proj, cache_dir=tmp_path / "c_fd", dep_graph_cache_dir=dg, collect_only=True
        )["status"]
        == "passed"
    )
    assert open_target_fds() == before


def test_real_bubblewrap_execution_with_shared_dep_graph_cache(tmp_path: Path):
    """Real Bubblewrap execution shares dep_graph_cache_dir cleanly across suites, edits, and globs."""
    proj = tmp_path / "proj"
    _write(
        proj,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]
testpaths = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
cache_dir = ".shared_dg"

[tool.pytest_telescope.dependency_graph.edges]
"tests/test_bwrap.py::test_data_glob" = ["data/items/*.txt", "data/expect.json"]
""",
    )
    _write(proj, "pkg/__init__.py", "")
    _write(proj, "pkg/value.py", "V = 41\n")
    _write(proj, "pkg/unrelated.py", "SECRET = 999\n")
    _write(proj, "data/items/one.txt", "1\n")
    _write(proj, "data/expect.json", json.dumps(["one.txt"]))
    _write(
        proj,
        "tests/test_bwrap.py",
        """\
import json
from pathlib import Path
from pkg.value import V

def test_value_and_sandbox():
    assert V == 41
    assert not Path("pkg/unrelated.py").exists()
    assert not Path(".shared_dg").exists()

def test_data_glob():
    expected = json.loads(Path("data/expect.json").read_text(encoding="utf-8"))
    files = sorted(p.name for p in Path("data/items").glob("*.txt"))
    assert files == expected
""",
    )

    c1 = tmp_path / "cache1"
    c2 = tmp_path / "cache2"
    c3 = tmp_path / "cache3"

    # 1. Cold Bubblewrap run warms shared in-project .shared_dg and executes in sandbox.
    r1 = controller.run(proj, cache_dir=c1)
    assert r1["status"] == "passed"
    assert (proj / ".shared_dg" / "summaries.sqlite3").is_file()
    assert not (c1 / "dep_graph").exists()

    # 2. Second suite/cache_dir hits snapshot on disk without re-parsing ASTs, passes Bubblewrap.
    r2 = controller.run(proj, cache_dir=c2)
    assert r2["status"] == "passed"
    assert r2["cases"] == {"collected": 2, "failed": 0, "passed": 2, "skipped": 0}
    assert r2["counts"]["executed"] == 2

    # 3. Non-Python glob edge picks up new data/items/two.txt inside Bubblewrap while .py snapshot STILL hits!
    _write(proj, "data/items/two.txt", "2\n")
    _write(proj, "data/expect.json", json.dumps(["one.txt", "two.txt"]))
    m3 = model.load(proj, cache_dir=c3)
    assert m3.dep_graph is not None
    assert m3.dep_graph.snapshot_hit is True
    assert "data/items/two.txt" in m3.pool.inputs
    r3 = controller.run(proj, cache_dir=c3)
    assert r3["status"] == "passed"

    # 4. External --dep-graph-cache-dir overrides config cache_dir and invalidates on .py edit.
    ext_dg = tmp_path / "ext_dg"
    _write(proj, "pkg/value.py", "V = 42\n")
    _write(
        proj,
        "tests/test_bwrap.py",
        """\
import json
from pathlib import Path
from pkg.value import V

def test_value_and_sandbox():
    assert V == 42
    assert not Path("pkg/unrelated.py").exists()
    assert not Path(".shared_dg").exists()

def test_data_glob():
    expected = json.loads(Path("data/expect.json").read_text(encoding="utf-8"))
    files = sorted(p.name for p in Path("data/items").glob("*.txt"))
    assert files == expected
""",
    )
    r4 = controller.run(proj, cache_dir=tmp_path / "c4", dep_graph_cache_dir=ext_dg)
    assert r4["status"] == "passed"
    assert (ext_dg / "summaries.sqlite3").is_file()

    # Verify the external cache snapshots exist cleanly after Bubblewrap runs.
    assert list((ext_dg / "snapshots").rglob("*.snap"))
    m_after = model.load(proj, cache_dir=tmp_path / "c5", dep_graph_cache_dir=ext_dg)
    assert m_after.dep_graph is not None
    assert m_after.dep_graph.snapshot_hit is True
    assert os.fspath(ext_dg.resolve()) == os.fspath(m_after.dep_graph.cache_dir)


def test_multi_root_index_keeps_absent_probes_tiny_and_invalidates_soundly(tmp_path: Path):
    """32-root repos keep absent_probes tiny, hit snapshots, and invalidate on shadowing/missing/symlink changes."""
    from pytest_telescope.dep_graph_store import MAX_MANIFEST_BYTES, SNAPSHOT_VERSION

    proj = tmp_path / "proj"
    roots = [f"roots/r{i:02d}" for i in range(32)]
    for i, r in enumerate(roots):
        (proj / r).mkdir(parents=True, exist_ok=True)
        if i < 3:
            _write(proj, f"{r}/mod_{i}.py", f"VAL_{i} = {i + 1}\n")
    _write(
        proj,
        "pyproject.toml",
        "[tool.pytest.ini_options]\n"
        f"pythonpath = {json.dumps(roots)}\n"
        'testpaths = ["tests"]\n\n'
        "[tool.pytest_telescope.dependency_graph]\nenabled = true\n"
        f"python_roots = {json.dumps(roots)}\n",
    )
    imports = "\n".join(
        [
            "import os, sys, json, re, math, time, uuid, copy, enum, abc, io",
            "import pathlib, typing, collections, dataclasses, functools, itertools",
            "import logging, contextlib, hashlib, zlib, sqlite3, tempfile, stat",
            "import posixpath, fnmatch, ast, multiprocessing, threading, shutil",
            "import subprocess, inspect, traceback, warnings, weakref",
            "from typing import Any, Optional",
            "import pytest",
        ]
    )
    for ti in range(3):
        _write(
            proj,
            f"tests/sub_{ti}/test_{ti}.py",
            f"{imports}\nfrom mod_{ti} import VAL_{ti}\n\n"
            f"def test_ok_{ti}():\n    assert VAL_{ti} == {ti + 1} and os.sep and Any is not None\n",
        )

    dg = tmp_path / "dg"
    m1 = model.load(proj, cache_dir=tmp_path / "c1", dep_graph_cache_dir=dg)
    assert m1.dep_graph is not None
    assert m1.dep_graph.snapshot_hit is False
    try:
        assert len(m1.dep_graph._absent_probes) < 25
        built = m1.dep_graph._build_snapshot_payload()
        assert built is not None
        _, manifest_obj, _ = built
        assert manifest_obj["version"] == SNAPSHOT_VERSION
        manifest_bytes = len(
            json.dumps(manifest_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        assert manifest_bytes < 16 * 1024
        assert manifest_bytes < MAX_MANIFEST_BYTES
        recorded_roots = {item[0] for item in manifest_obj["root_listings"]}
        assert set(roots) <= recorded_roots
        m1.dep_graph.flush_cache()
    finally:
        m1.dep_graph.close_readers()

    # Separate result cache_dir hits snapshot cleanly with zero misses.
    m2 = model.load(proj, cache_dir=tmp_path / "c2", dep_graph_cache_dir=dg)
    assert m2.dep_graph is not None
    assert m2.dep_graph.snapshot_hit is True
    assert m2.dep_graph.cache_misses == 0

    # Adding an unrelated non-.py file under a python_root preserves snapshot hit.
    _write(proj, "roots/r25/notes.txt", "unrelated\n")
    m_txt = model.load(proj, cache_dir=tmp_path / "c2b", dep_graph_cache_dir=dg)
    assert m_txt.dep_graph is not None
    assert m_txt.dep_graph.snapshot_hit is True

    # Adding a shadowing .py module in a previously empty root immediately invalidates.
    _write(proj, "roots/r20/json.py", "SHADOW = 'py'\n")
    m3 = model.load(proj, cache_dir=tmp_path / "c3", dep_graph_cache_dir=dg)
    assert m3.dep_graph is not None
    assert m3.dep_graph.snapshot_hit is False
    assert "roots/r20/json.py" in m3.dep_graph.resolve_file_union("tests/sub_0/test_0.py")[0].inputs
    m3.dep_graph.flush_cache()
    m3.dep_graph.close_readers()

    assert (
        model.load(proj, cache_dir=tmp_path / "c3b", dep_graph_cache_dir=dg).dep_graph.snapshot_hit
        is True
    )

    # Deleting the shadowing .py file removes it from closure cleanly.
    (proj / "roots/r20/json.py").unlink()
    m4 = model.load(proj, cache_dir=tmp_path / "c4", dep_graph_cache_dir=dg)
    assert m4.dep_graph is not None
    assert (
        "roots/r20/json.py"
        not in m4.dep_graph.resolve_file_union("tests/sub_0/test_0.py")[0].inputs
    )

    # Adding a shadowing package directory in another previously empty root invalidates immediately.
    _write(proj, "roots/r15/typing/__init__.py", "Any = object()\nOptional = object()\n")
    m5 = model.load(proj, cache_dir=tmp_path / "c5", dep_graph_cache_dir=dg)
    assert m5.dep_graph is not None
    assert m5.dep_graph.snapshot_hit is False
    assert (
        "roots/r15/typing/__init__.py"
        in m5.dep_graph.resolve_file_union("tests/sub_1/test_1.py")[0].inputs
    )
    m5.dep_graph.flush_cache()
    m5.dep_graph.close_readers()

    # Renaming the top-level package directory invalidates and updates the closure.
    (proj / "roots/r15/typing").rename(proj / "roots/r15/typing_alt")
    m6 = model.load(proj, cache_dir=tmp_path / "c6", dep_graph_cache_dir=dg)
    assert m6.dep_graph is not None
    assert m6.dep_graph.snapshot_hit is False
    assert (
        "roots/r15/typing/__init__.py"
        not in m6.dep_graph.resolve_file_union("tests/sub_1/test_1.py")[0].inputs
    )

    # Adding a valid in-root symlinked .py module invalidates snapshot cleanly.
    _write(proj, "roots/r20/_real_alias.py", "ALIAS_V = 42\n")
    (proj / "roots/r19/alias_mod.py").symlink_to("../r20/_real_alias.py")
    _write(
        proj,
        "tests/sub_0/test_0.py",
        f"{imports}\nimport alias_mod\nfrom mod_0 import VAL_0\n\n"
        "def test_ok_0():\n    assert VAL_0 == 1 and alias_mod.ALIAS_V == 42\n",
    )
    m_sym = model.load(proj, cache_dir=tmp_path / "c6a", dep_graph_cache_dir=dg)
    assert m_sym.dep_graph is not None
    assert m_sym.dep_graph.snapshot_hit is False
    sym_inputs = m_sym.dep_graph.resolve_file_union("tests/sub_0/test_0.py")[0].inputs
    assert "roots/r19/alias_mod.py" in sym_inputs
    assert "roots/r20/_real_alias.py" in sym_inputs
    m_sym.dep_graph.flush_cache()
    m_sym.dep_graph.close_readers()
    assert (
        model.load(proj, cache_dir=tmp_path / "c6b", dep_graph_cache_dir=dg).dep_graph.snapshot_hit
        is True
    )

    # Adding a PEP 420 namespace package dir (no __init__.py) invalidates and resolves submodule.
    _write(proj, "roots/r18/ns_pkg/sub.py", "NS = 88\n")
    _write(
        proj,
        "tests/sub_0/test_0.py",
        f"{imports}\nimport alias_mod\nfrom ns_pkg import sub\nfrom mod_0 import VAL_0\n\n"
        "def test_ok_0():\n    assert VAL_0 == 1 and alias_mod.ALIAS_V == 42 and sub.NS == 88\n",
    )
    m_ns = model.load(proj, cache_dir=tmp_path / "c6c", dep_graph_cache_dir=dg)
    assert m_ns.dep_graph is not None
    assert m_ns.dep_graph.snapshot_hit is False
    assert (
        "roots/r18/ns_pkg/sub.py"
        in m_ns.dep_graph.resolve_file_union("tests/sub_0/test_0.py")[0].inputs
    )
    m_ns.dep_graph.flush_cache()
    m_ns.dep_graph.close_readers()
    assert (
        model.load(proj, cache_dir=tmp_path / "c6d", dep_graph_cache_dir=dg).dep_graph.snapshot_hit
        is True
    )

    # Adding conftest.py in an indexed sibling import dir invalidates immediately.
    _write(proj, "tests/sub_0/conftest.py", "import pytest\n")
    m_cf = model.load(proj, cache_dir=tmp_path / "c6e", dep_graph_cache_dir=dg)
    assert m_cf.dep_graph is not None
    assert m_cf.dep_graph.snapshot_hit is False
    assert (
        "tests/sub_0/conftest.py"
        in m_cf.dep_graph.resolve_file_union("tests/sub_0/test_0.py")[0].inputs
    )
    m_cf.dep_graph.close_readers()

    # Direct DependencyGraph tests for missing python_root creation, symlink replacement, and v1 ignore.
    direct_proj = tmp_path / "direct_proj"
    _write(direct_proj, "roots/live/mod_live.py", "Z = 1\n")
    _write(
        direct_proj,
        "tests/test_d.py",
        "import json\nfrom mod_live import Z\n\ndef test_d():\n    assert Z == 1\n",
    )
    direct_dg = tmp_path / "direct_dg"
    direct_cfg = dep_graph.DepGraphConfig(
        enabled=True,
        default_scoped=True,
        python_roots=("roots/missing", "roots/live"),
        include_conftest=True,
        cache=True,
        edges={},
        overrides={},
    )

    def _run_direct() -> dep_graph.DependencyGraph:
        g = dep_graph.DependencyGraph(
            direct_proj,
            direct_cfg,
            dep_graph_cache_dir=direct_dg,
            excluded=set(),
            budget=[100_000],
            max_visits=100_000,
            expanded_fn=lambda items, label, missing=False: [],
            bundles={},
            distributions={},
        )
        g.preload_cache(["tests/test_d.py"])
        g.resolve_file_union("tests/test_d.py")
        g.flush_cache()
        g.close_readers()
        return g

    gd1 = _run_direct()
    assert gd1.snapshot_hit is False
    assert _run_direct().snapshot_hit is True

    # Adding conftest.py directly inside an indexed root (".") invalidates cleanly.
    root_dot_proj = tmp_path / "root_dot_proj"
    _write(root_dot_proj, "pkg/helper.py", "H = 1\n")
    _write(
        root_dot_proj,
        "tests/test_dot.py",
        "from pkg.helper import H\n\ndef test_dot():\n    assert H == 1\n",
    )
    root_dot_dg = tmp_path / "root_dot_dg"
    root_dot_cfg = dep_graph.DepGraphConfig(
        enabled=True,
        default_scoped=True,
        python_roots=(".",),
        include_conftest=True,
        cache=True,
        edges={},
        overrides={},
    )

    def _run_dot() -> dep_graph.DependencyGraph:
        g = dep_graph.DependencyGraph(
            root_dot_proj,
            root_dot_cfg,
            dep_graph_cache_dir=root_dot_dg,
            excluded=set(),
            budget=[100_000],
            max_visits=100_000,
            expanded_fn=lambda items, label, missing=False: [],
            bundles={},
            distributions={},
        )
        g.preload_cache(["tests/test_dot.py"])
        g.resolve_file_union("tests/test_dot.py")
        g.flush_cache()
        g.close_readers()
        return g

    assert _run_dot().snapshot_hit is False
    assert _run_dot().snapshot_hit is True
    _write(root_dot_proj, "conftest.py", "VAL = 2\n")
    gd_cf = _run_dot()
    assert gd_cf.snapshot_hit is False
    assert "conftest.py" in gd_cf.resolve_file_union("tests/test_dot.py")[0].inputs
    gd_cf.close_readers()

    # Creating the previously missing python_root invalidates cleanly.
    _write(direct_proj, "roots/missing/json.py", "X = 9\n")
    gd2 = _run_direct()
    assert gd2.snapshot_hit is False
    assert "roots/missing/json.py" in gd2.resolve_file_union("tests/test_d.py")[0].inputs
    gd2.close_readers()

    # Replacing a live python_root with a symlink invalidates cleanly without following the symlink.
    outside_dir = tmp_path / "outside_root"
    _write(outside_dir, "evil.py", "EVIL = 1\n")
    import shutil

    shutil.rmtree(direct_proj / "roots/live")
    (direct_proj / "roots/live").symlink_to(outside_dir)
    gd3 = _run_direct()
    assert gd3.snapshot_hit is False
    assert gd3._get_dir_entries("roots/live") is None
    assert "roots/live/mod_live.py" not in gd3.resolve_file_union("tests/test_d.py")[0].inputs
    gd3.close_readers()

    # SnapshotStore._valid_manifest rejects unsorted, duplicate, and malformed root_listings.
    from pytest_telescope.dep_graph_store import SnapshotStore, compute_tree_digest

    base_manifest = {
        "version": SNAPSHOT_VERSION,
        "config_digest": gd3.config_digest,
        "scanned_files": [],
        "absent_probes": [],
        "covered_files": [],
    }
    for bad_rl in (
        [["b", []], ["a", []]],
        [["a", []], ["a", []]],
        [["a", ["z.py", "a.py"]]],
        [["a", ["dup.py", "dup.py"]]],
        [["../escape", []]],
        [["a", ["sub/escape.py"]]],
        [["a", ["."]]],
        [["a", "not-a-list"]],
    ):
        td = compute_tree_digest(gd3.config_digest, [], [], bad_rl)
        assert not SnapshotStore._valid_manifest(
            {**base_manifest, "tree_digest": td, "root_listings": bad_rl},
            td,
            gd3.config_digest,
        )

    # Legacy v1 head metadata is ignored without raising.
    legacy_dg = tmp_path / "legacy_dg"
    (legacy_dg / "heads").mkdir(parents=True, exist_ok=True)
    (legacy_dg / "heads" / f"{gd3.config_digest}.json").write_text(
        json.dumps(
            {
                "version": "dep-graph-snapshot-v1",
                "config_digest": gd3.config_digest,
                "heads": ["a" * 64],
            }
        ),
        encoding="utf-8",
    )
    g_legacy = dep_graph.DependencyGraph(
        direct_proj,
        direct_cfg,
        dep_graph_cache_dir=legacy_dg,
        excluded=set(),
        budget=[100_000],
        max_visits=100_000,
        expanded_fn=lambda items, label, missing=False: [],
        bundles={},
        distributions={},
    )
    g_legacy.preload_cache(["tests/test_d.py"])
    assert g_legacy.snapshot_hit is False
    g_legacy.close_readers()


def test_real_bubblewrap_multi_root_snapshot_and_shadow_invalidation(tmp_path: Path):
    """Real Bubblewrap run across 32 python_roots hits snapshot and invalidates when a root shadows."""
    proj = tmp_path / "proj"
    roots = [f"roots/r{i:02d}" for i in range(32)]
    for i, r in enumerate(roots):
        (proj / r).mkdir(parents=True, exist_ok=True)
        if i == 0:
            _write(proj, f"{r}/app_helper.py", "VAL = 7\n")
    _write(
        proj,
        "pyproject.toml",
        "[tool.pytest.ini_options]\n"
        f"pythonpath = {json.dumps(roots)}\n"
        'testpaths = ["tests"]\n\n'
        "[tool.pytest_telescope.dependency_graph]\nenabled = true\n"
        f"python_roots = {json.dumps(roots)}\n",
    )
    _write(
        proj,
        "tests/test_bwrap_roots.py",
        """\
import colorsys
import os
from pathlib import Path
from app_helper import VAL

def test_multi_root_bwrap():
    assert VAL == 7 and os.sep
    shadow_path = Path("roots/r31/colorsys.py")
    if shadow_path.exists():
        assert colorsys.SHADOW_MARKER == 123
    else:
        assert colorsys.rgb_to_hls(1.0, 0.0, 0.0)[0] == 0.0
""",
    )

    dg = tmp_path / "dg"
    r1 = controller.run(proj, cache_dir=tmp_path / "c1", dep_graph_cache_dir=dg)
    assert r1["status"] == "passed", r1

    m_warm = model.load(proj, cache_dir=tmp_path / "c2", dep_graph_cache_dir=dg)
    assert m_warm.dep_graph is not None
    assert m_warm.dep_graph.snapshot_hit is True
    assert len(m_warm.dep_graph._absent_probes) < 25

    r2 = controller.run(proj, cache_dir=tmp_path / "c2", dep_graph_cache_dir=dg)
    assert r2["status"] == "passed", r2

    # Add shadowing module into root 31 -> snapshot misses and Bubblewrap mounts the new module.
    _write(proj, "roots/r31/colorsys.py", "SHADOW_MARKER = 123\n")
    m_shadow = model.load(proj, cache_dir=tmp_path / "c3", dep_graph_cache_dir=dg)
    assert m_shadow.dep_graph is not None
    assert m_shadow.dep_graph.snapshot_hit is False
    assert "roots/r31/colorsys.py" in m_shadow.pool.inputs

    r3 = controller.run(proj, cache_dir=tmp_path / "c3", dep_graph_cache_dir=dg)
    assert r3["status"] == "passed", r3
