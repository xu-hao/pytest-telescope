"""Behavioral and real-Bubblewrap tests for the cached definition dependency graph."""

import json
from pathlib import Path

import pytest

from pytest_telescope import controller, model
from pytest_telescope.model import DeclarationError
from pytest_telescope.plan import make_plan, resolved_inputs


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _by_case(result):
    return {row["case_id"]: row for row in result["units"]}


def test_module_rule_lazy_isolation_and_cache_reuse_in_bubblewrap(tmp_path):
    """Importing a module triggers <module> (top-level code), not uncalled def local imports."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(tmp_path, "pkg/__init__.py", "INIT_TAG = 'ok'\n")
    _write(tmp_path, "pkg/config.py", "MODE = 'fast'\n")
    _write(tmp_path, "pkg/giant.py", "GIANT = 'huge'\n")
    _write(
        tmp_path,
        "pkg/core.py",
        """\
from pkg import config

def load_defaults():
    return config.MODE

DEFAULT_MODE = load_defaults()

def helper():
    return DEFAULT_MODE

def unused_slow():
    import pkg.giant
    return pkg.giant.GIANT
""",
    )
    _write(
        tmp_path,
        "tests/test_app.py",
        """\
from pathlib import Path
from pkg.core import helper

def test_uses_helper():
    assert helper() == "fast"
    # Module-level deps exist in the Bubblewrap /project view:
    assert Path("pkg/__init__.py").exists()
    assert Path("pkg/core.py").exists()
    assert Path("pkg/config.py").exists()
    # Uncalled def's lazy import must NOT leak into this view:
    assert not Path("pkg/giant.py").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")

    first = controller.run(tmp_path, cache_dir=cache)
    assert first["status"] == "passed", first
    assert len(first["units"]) == 1
    assert first["units"][0]["route"] == "scoped"
    assert first["units"][0]["outcome"] == "executed"

    # Editing unreachable pkg/giant.py must NOT invalidate test_uses_helper.
    _write(tmp_path, "pkg/giant.py", "GIANT = 'changed'\n")
    second = controller.run(tmp_path, cache_dir=cache)
    assert second["status"] == "passed", second
    assert second["units"][0]["outcome"] == "reused"

    # Editing reachable pkg/config.py MUST invalidate and re-execute test_uses_helper.
    _write(tmp_path, "pkg/config.py", "MODE = 'fast'\n# comment change\n")
    third = controller.run(tmp_path, cache_dir=cache)
    assert third["status"] == "passed", third
    assert third["units"][0]["outcome"] == "executed"


def test_per_definition_isolation_within_file_and_class_in_bubblewrap(tmp_path):
    """Sibling test functions and class methods get independent minimal Bubblewrap views."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.execution]
mode = "batch"

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/fast.py", "VAL = 1\n")
    _write(tmp_path, "pkg/heavy.py", "VAL = 99\n")
    _write(
        tmp_path,
        "tests/test_split.py",
        """\
from pathlib import Path

def test_fast():
    from pkg.fast import VAL
    assert VAL == 1
    assert Path("pkg/fast.py").exists()
    assert not Path("pkg/heavy.py").exists()

def test_heavy():
    from pkg.heavy import VAL
    assert VAL == 99
    assert Path("pkg/heavy.py").exists()
    assert not Path("pkg/fast.py").exists()

class TestGroup:
    def _shared_helper(self):
        return 1

    def test_cls_fast(self):
        from pkg.fast import VAL
        assert VAL == self._shared_helper()
        assert Path("pkg/fast.py").exists()
        assert not Path("pkg/heavy.py").exists()

    def test_cls_heavy(self):
        from pkg.heavy import VAL
        assert VAL == 99
        assert Path("pkg/heavy.py").exists()
        assert not Path("pkg/fast.py").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")

    first = controller.run(tmp_path, cache_dir=cache)
    assert first["status"] == "passed", first
    assert len(first["units"]) == 4
    assert all(row["outcome"] == "executed" for row in first["units"])

    # Edit pkg/heavy.py: only the 2 heavy tests re-execute; the 2 fast tests stay reused!
    _write(tmp_path, "pkg/heavy.py", "VAL = 99\n# updated\n")
    second = controller.run(tmp_path, cache_dir=cache)
    assert second["status"] == "passed", second
    outcomes = sorted(row["outcome"] for row in second["units"])
    assert outcomes == ["executed", "executed", "reused", "reused"]


def test_definition_graph_breaks_file_level_scc_cycles(tmp_path):
    """Definition granularity avoids collapsing mutually lazy-importing modules into one SCC."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(
        tmp_path,
        "pkg/a.py",
        """\
def alpha():
    return "alpha"

def trigger_cycle():
    from pkg.b import beta
    return beta()
""",
    )
    _write(
        tmp_path,
        "pkg/b.py",
        """\
def beta():
    from pkg.a import alpha
    return alpha() + "+beta"

def extra():
    from pkg.c import gamma
    return gamma()
""",
    )
    _write(tmp_path, "pkg/c.py", "def gamma():\n    return 'gamma'\n")
    _write(
        tmp_path,
        "tests/test_cycles.py",
        """\
from pathlib import Path
from pkg.a import alpha, trigger_cycle

def test_only_alpha():
    assert alpha() == "alpha"
    assert Path("pkg/a.py").exists()
    assert not Path("pkg/b.py").exists()
    assert not Path("pkg/c.py").exists()

def test_cycle_path():
    assert trigger_cycle() == "alpha+beta"
    assert Path("pkg/a.py").exists()
    assert Path("pkg/b.py").exists()
    assert not Path("pkg/c.py").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    result = controller.run(tmp_path, cache_dir=cache)
    assert result["status"] == "passed", result
    assert len(result["units"]) == 2
    assert all(row["route"] == "scoped" for row in result["units"])


def test_conftest_fixtures_and_autouse_isolation(tmp_path):
    """Only requested fixtures and autouse fixtures pull their local imports into a test's view."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/auto_dep.py", "AUTO = 'on'\n")
    _write(tmp_path, "pkg/heavy_dep.py", "HEAVY = 'big'\n")
    _write(
        tmp_path,
        "tests/conftest.py",
        """\
import pytest

@pytest.fixture(autouse=True)
def auto_fx():
    from pkg.auto_dep import AUTO
    return AUTO

@pytest.fixture
def light_fx():
    return "light"

@pytest.fixture(name="heavy_alias")
def heavy_fx():
    from pkg.heavy_dep import HEAVY
    return HEAVY
""",
    )
    _write(
        tmp_path,
        "tests/test_fixtures.py",
        """\
from pathlib import Path

def test_light(light_fx):
    assert light_fx == "light"
    assert Path("pkg/auto_dep.py").exists()
    assert not Path("pkg/heavy_dep.py").exists()

def test_heavy(heavy_alias):
    assert heavy_alias == "big"
    assert Path("pkg/auto_dep.py").exists()
    assert Path("pkg/heavy_dep.py").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    result = controller.run(tmp_path, cache_dir=cache)
    assert result["status"] == "passed", result
    assert len(result["units"]) == 2


def test_direct_non_import_edges_propagate_transitively(tmp_path):
    """A single direct edge on a production def propagates transitively to every calling test."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.dependency_graph.edges]
"pkg/runner.py::spawn" = ["pkg/worker.py::run_worker", "data/template.txt"]
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "data/template.txt", "hello-template\n")
    _write(tmp_path, "pkg/worker_helper.py", "def tag():\n    return 'worker-ok'\n")
    _write(
        tmp_path,
        "pkg/worker.py",
        """\
from pkg.worker_helper import tag

def run_worker():
    return tag()
""",
    )
    _write(
        tmp_path,
        "pkg/runner.py",
        """\
from pathlib import Path
import importlib

def spawn():
    text = Path("data/template.txt").read_text().strip()
    mod = importlib.import_module("pkg." + "worker")
    return text + ":" + mod.run_worker()

def pure_calc():
    return 42
""",
    )
    _write(
        tmp_path,
        "tests/test_runner.py",
        """\
from pathlib import Path
from pkg.runner import spawn, pure_calc

def test_calls_spawn():
    assert spawn() == "hello-template:worker-ok"
    assert Path("pkg/worker.py").exists()
    assert Path("pkg/worker_helper.py").exists()
    assert Path("data/template.txt").exists()

def test_calls_pure():
    assert pure_calc() == 42
    assert not Path("pkg/worker.py").exists()
    assert not Path("data/template.txt").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    result = controller.run(tmp_path, cache_dir=cache)
    assert result["status"] == "passed", result
    assert len(result["units"]) == 2


def test_overrides_opt_out_mixed_files_and_manual_discover_false(tmp_path):
    """Config and marker overrides can opt files or single tests out, add deps, or disable discovery."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.dependency_graph.overrides."tests/test_host_only.py"]
telescoped = false

[tool.pytest_telescope.dependency_graph.overrides."tests/test_mixed.py::test_host_case"]
telescoped = false

[tool.pytest_telescope.dependency_graph.overrides."tests/test_extra.py"]
inputs = ["data/extra.txt"]
env = ["EXTRA_FLAG"]

[tool.pytest_telescope.dependency_graph.overrides."tests/test_manual.py"]
discover = false
inputs = ["pkg/allowed.py"]
""",
    )
    _write(tmp_path, "host_marker.txt", "only-on-host\n")
    _write(tmp_path, "data/extra.txt", "extra-content\n")
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/allowed.py", "ALLOWED = True\n")
    _write(tmp_path, "pkg/unlisted.py", "UNLISTED = True\n")
    _write(
        tmp_path,
        "tests/test_host_only.py",
        """\
from pathlib import Path

def test_runs_ordinary():
    assert Path("host_marker.txt").exists()
""",
    )
    _write(
        tmp_path,
        "tests/test_mixed.py",
        """\
from pathlib import Path
import pytest

def test_host_case():
    assert Path("host_marker.txt").exists()

@pytest.mark.telescope(telescoped=False)
def test_marker_opt_out():
    assert Path("host_marker.txt").exists()

def test_scoped_case():
    assert not Path("host_marker.txt").exists()
""",
    )
    _write(
        tmp_path,
        "tests/test_extra.py",
        """\
import os
from pathlib import Path

def test_has_extra_and_env():
    assert Path("data/extra.txt").read_text().strip() == "extra-content"
    assert os.environ.get("EXTRA_FLAG") == "yes"
""",
    )
    _write(
        tmp_path,
        "tests/test_manual.py",
        """\
from pathlib import Path

def test_manual_only():
    # Static discovery disabled: pkg/unlisted.py is NOT auto-added even though imported below.
    assert Path("pkg/allowed.py").exists()
    assert not Path("pkg/unlisted.py").exists()
    if False:
        import pkg.unlisted
        assert pkg.unlisted.UNLISTED
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")

    import os

    prev = os.environ.get("EXTRA_FLAG")
    os.environ["EXTRA_FLAG"] = "yes"
    try:
        result = controller.run(tmp_path, cache_dir=cache)
    finally:
        if prev is None:
            os.environ.pop("EXTRA_FLAG", None)
        else:
            os.environ["EXTRA_FLAG"] = prev

    assert result["status"] == "passed", result
    routes = {row["file"]: [] for row in result["units"]}
    for row in result["units"]:
        routes[row["file"]].append(row["route"])
    assert routes["tests/test_host_only.py"] == ["ordinary"]
    assert sorted(routes["tests/test_mixed.py"]) == ["ordinary", "ordinary", "scoped"]
    assert routes["tests/test_extra.py"] == ["scoped"]
    assert routes["tests/test_manual.py"] == ["scoped"]


def test_reexports_relative_imports_type_checking_and_main_guard(tmp_path):
    """Handles __init__.py re-exports, relative imports, dotted imports, TYPE_CHECKING, and __main__."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(tmp_path, "pkg/__init__.py", "from .impl import public_fn\n")
    _write(tmp_path, "pkg/type_only.py", "class Hint: pass\n")
    _write(tmp_path, "pkg/cli_only.py", "CLI = 1\n")
    _write(tmp_path, "pkg/dyn.py", "DYN = 'loaded'\n")
    _write(
        tmp_path,
        "pkg/impl.py",
        """\
import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pkg.type_only import Hint

def public_fn():
    mod = importlib.import_module("pkg.dyn")
    return mod.DYN

if __name__ == "__main__":
    import pkg.cli_only
    print(pkg.cli_only.CLI)
""",
    )
    _write(
        tmp_path,
        "tests/test_imports.py",
        """\
from pathlib import Path
from pkg import public_fn

def test_reexport_and_exclusions():
    assert public_fn() == "loaded"
    assert Path("pkg/__init__.py").exists()
    assert Path("pkg/impl.py").exists()
    assert Path("pkg/dyn.py").exists()
    assert not Path("pkg/type_only.py").exists()
    assert not Path("pkg/cli_only.py").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    result = controller.run(tmp_path, cache_dir=cache)
    assert result["status"] == "passed", result


def test_fail_closed_in_bubblewrap_on_undeclared_dynamic_file(tmp_path):
    """Bubblewrap still fails closed if a test reads an undeclared non-import file."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(tmp_path, "data/undeclared.txt", "secret\n")
    _write(
        tmp_path,
        "tests/test_missing.py",
        """\
from pathlib import Path

def test_reads_undeclared():
    assert Path("data/undeclared.txt").read_text() == "secret\\n"
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    result = controller.run(tmp_path, cache_dir=cache)
    assert result["status"] == "failed"
    assert result["units"][0]["outcome"] == "failed"


def test_content_addressed_summary_disk_cache(tmp_path):
    """AST summaries are cached by SHA-256, survive corruption, and respect --no-cache."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/util.py", "def add(a, b):\n    return a + b\n")
    _write(
        tmp_path,
        "tests/test_util.py",
        """\
from pkg.util import add

def test_add():
    assert add(1, 2) == 3
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")

    m1 = model.load(tmp_path, cache_dir=cache)
    assert m1.dep_graph is not None
    assert m1.dep_graph.cache_misses >= 3
    assert m1.dep_graph.cache_hits == 0
    # Unflushed load writes nothing to disk (preserving refusal/no-side-effect guarantees).
    assert not (cache / "dep_graph").exists()
    m1.dep_graph.flush_cache()

    # Second load hits the tree snapshot and cached summaries for all files.
    m2 = model.load(tmp_path, cache_dir=cache)
    assert m2.dep_graph.snapshot_hit is True
    assert m2.dep_graph.cache_hits >= 3
    assert m2.dep_graph.cache_misses == 0

    # Editing one file causes only that file to miss; unchanged files still hit SQLite summaries.
    _write(tmp_path, "pkg/util.py", "def add(a, b):\n    return a + b + 0\n")
    m3 = model.load(tmp_path, cache_dir=cache)
    assert m3.dep_graph.snapshot_hit is False
    assert m3.dep_graph.cache_misses == 1
    assert m3.dep_graph.cache_hits >= 2
    m3.dep_graph.flush_cache()

    # Corrupting cached SQLite summaries, heads, and snapshots gracefully falls back to re-parsing.
    dg_dir = cache / "dep_graph"
    assert (dg_dir / "summaries.sqlite3").is_file()
    assert list((dg_dir / "snapshots").rglob("*.snap"))
    for cf in dg_dir.rglob("*"):
        if cf.is_file():
            cf.write_bytes(b"{corrupt-binary-and-json")
    m4 = model.load(tmp_path, cache_dir=cache)
    assert m4.dep_graph.snapshot_hit is False
    assert m4.dep_graph.cache_misses >= 3

    # use_dep_cache=False bypasses disk cache completely.
    m5 = model.load(tmp_path, cache_dir=cache, use_dep_cache=False)
    assert m5.dep_graph.cache_hits == 0
    assert m5.dep_graph.cache_misses >= 3


def test_plan_deps_cli_and_validation_errors(tmp_path, monkeypatch, capsys):
    """Plan preview, `deps` CLI provenance, and config validation errors."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/a.py", "def foo():\n    return 1\n")
    _write(
        tmp_path,
        "tests/test_a.py",
        """\
from pkg.a import foo

def test_foo():
    assert foo() == 1
""",
    )
    preview = make_plan(tmp_path)
    assert preview["dependency_graph"]["enabled"] is True
    assert "pkg/a.py" in resolved_inputs(preview, "tests/test_a.py")
    assert preview["suites"][0]["scoped_files"] == ["tests/test_a.py"]

    monkeypatch.chdir(tmp_path)
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    code = controller.main(["deps", "--cache-dir", str(cache), "tests/test_a.py::test_foo"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "deps"
    assert len(payload["targets"]) == 1
    target = payload["targets"][0]
    assert target["target"] == "tests/test_a.py::test_foo"
    assert "pkg/a.py" in target["inputs"]
    assert target["provenance"]["pkg/a.py"][0].startswith("tests/test_a.py::")

    # Invalid override: telescoped=false combined with inputs must fail with DeclarationError.
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.dependency_graph.overrides."tests/test_a.py"]
telescoped = false
inputs = ["pkg/a.py"]
""",
    )
    with pytest.raises(DeclarationError, match="telescoped = false"):
        model.load(tmp_path)

    # Invalid edge path traversal must fail with DeclarationError.
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.dependency_graph.edges]
"../escape.py::fn" = ["pkg/a.py"]
""",
    )
    with pytest.raises(DeclarationError):
        model.load(tmp_path)


def test_default_scoped_false_opt_in_and_module_marker_opt_out(tmp_path):
    """default_scoped=false keeps tests ordinary unless opted in via config or marker."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
default_scoped = false

[tool.pytest_telescope.dependency_graph.overrides."tests/test_config_in.py"]
telescoped = true
""",
    )
    _write(tmp_path, "host_only.txt", "host\n")
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/math_ops.py", "def inc(x):\n    return x + 1\n")
    _write(
        tmp_path,
        "tests/test_plain.py",
        """\
from pathlib import Path

def test_stays_ordinary():
    assert Path("host_only.txt").exists()
""",
    )
    _write(
        tmp_path,
        "tests/test_config_in.py",
        """\
from pathlib import Path
from pkg.math_ops import inc

def test_scoped_via_config():
    assert inc(1) == 2
    assert not Path("host_only.txt").exists()
""",
    )
    _write(
        tmp_path,
        "tests/test_marker_in.py",
        """\
from pathlib import Path
import pytest
from pkg.math_ops import inc

def test_ordinary_sibling():
    assert Path("host_only.txt").exists()

@pytest.mark.telescope(telescoped=True)
def test_scoped_sibling():
    assert inc(2) == 3
    assert not Path("host_only.txt").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    result = controller.run(tmp_path, cache_dir=cache)
    assert result["status"] == "passed", result
    routes = {}
    for row in result["units"]:
        routes.setdefault(row["file"], []).append(row["route"])
    assert routes["tests/test_plain.py"] == ["ordinary"]
    assert routes["tests/test_config_in.py"] == ["scoped"]
    assert sorted(routes["tests/test_marker_in.py"]) == ["ordinary", "scoped"]


def test_class_methods_decorators_defaults_relative_imports_and_chained_fixtures(tmp_path):
    """Covers class method closures, import-time decorators/defaults, relative imports, and fixture chains."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.bundles.extra_bundle]
inputs = ["data/bundled.txt"]

[tool.pytest_telescope.dependency_graph.overrides."tests/test_rich.py::test_override_bundle_and_nocache"]
bundles = ["extra_bundle"]
edges = ["pkg/sub/edge_target.py::target_fn"]
cache = false
""",
    )
    _write(tmp_path, "data/bundled.txt", "bundle-ok\n")
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/sibling.py", "SIB = 'sib'\n")
    _write(tmp_path, "pkg/defaults.py", "def make_default():\n    return 'defval'\n")
    _write(tmp_path, "pkg/backend.py", "def query():\n    return 'db-ok'\n")
    _write(tmp_path, "pkg/inner_fx_dep.py", "INNER = 'fx-ok'\n")
    _write(tmp_path, "pkg/edge_leaf.py", "LEAF = 'edge-leaf'\n")
    _write(
        tmp_path,
        "pkg/sub/__init__.py",
        "from . import leaf\n",
    )
    _write(
        tmp_path,
        "pkg/sub/leaf.py",
        "from .. import sibling\nLEAF_VAL = sibling.SIB\n",
    )
    _write(
        tmp_path,
        "pkg/sub/edge_target.py",
        "from pkg.edge_leaf import LEAF\ndef target_fn():\n    return LEAF\n",
    )
    _write(
        tmp_path,
        "pkg/models.py",
        """\
from pkg.defaults import make_default

def unused_with_default(x=make_default()):
    return x

class Service:
    def run(self):
        from pkg.backend import query
        return query()
""",
    )
    _write(
        tmp_path,
        "tests/conftest.py",
        """\
import pytest

@pytest.fixture
def inner_fx():
    from pkg.inner_fx_dep import INNER
    return INNER

@pytest.fixture
def outer_fx(inner_fx):
    return inner_fx + "+outer"
""",
    )
    _write(
        tmp_path,
        "tests/test_rich.py",
        """\
from pathlib import Path
from pkg.models import Service
import pkg.sub

def test_service_and_chained_fixtures(outer_fx):
    assert Service().run() == "db-ok"
    assert pkg.sub.leaf.LEAF_VAL == "sib"
    assert outer_fx == "fx-ok+outer"
    # make_default() executes at pkg.models import time even though unused_with_default is uncalled.
    assert Path("pkg/defaults.py").exists()
    assert Path("pkg/backend.py").exists()
    assert Path("pkg/sibling.py").exists()
    assert Path("pkg/inner_fx_dep.py").exists()

def test_override_bundle_and_nocache():
    assert Path("data/bundled.txt").read_text().strip() == "bundle-ok"
    assert Path("pkg/sub/edge_target.py").exists()
    assert Path("pkg/edge_leaf.py").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    first = controller.run(tmp_path, cache_dir=cache)
    assert first["status"] == "passed", first
    assert all(row["outcome"] == "executed" for row in first["units"])

    # Second run: test_service_and_chained_fixtures is reused, test_override_bundle_and_nocache re-runs!
    second = controller.run(tmp_path, cache_dir=cache)
    assert second["status"] == "passed", second
    assert sorted(row["outcome"] for row in second["units"]) == ["executed", "reused"]


def test_telescoped_false_marker_without_dependency_graph(tmp_path):
    """@pytest.mark.telescope(telescoped=False) also opts out a single test from module pytestmark."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = false
""",
    )
    _write(tmp_path, "host_file.txt", "host\n")
    _write(tmp_path, "pkg/a.py", "A = 1\n")
    _write(
        tmp_path,
        "tests/test_optout.py",
        """\
from pathlib import Path
import pytest

pytestmark = pytest.mark.telescope(inputs=["pkg/a.py"])

def test_scoped():
    assert Path("pkg/a.py").exists()
    assert not Path("host_file.txt").exists()

@pytest.mark.telescope(telescoped=False)
def test_ordinary():
    assert Path("host_file.txt").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    result = controller.run(tmp_path, cache_dir=cache)
    assert result["status"] == "passed", result
    assert sorted(row["route"] for row in result["units"]) == ["ordinary", "scoped"]


def test_security_excluded_edges_symlinks_and_python_roots(tmp_path):
    """Excluded-namespace edges, symlinked python_roots, and ::<module> overrides are refused; multi-hop safe symlinks work."""
    _write(tmp_path, ".git/hook.py", "SECRET = 1\n")
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/real.py", "VAL = 'chained'\n")
    (tmp_path / "pkg/hop2.py").symlink_to("real.py")
    (tmp_path / "pkg/hop1.py").symlink_to("hop2.py")
    (tmp_path / "pkg/evil.py").symlink_to("../.git/hook.py")
    _write(
        tmp_path,
        "tests/test_links.py",
        """\
from pathlib import Path
from pkg.hop1 import VAL

def test_multihop_symlink_works():
    assert VAL == "chained"
    assert Path("pkg/hop1.py").exists()
    assert Path("pkg/hop2.py").exists()
    assert Path("pkg/real.py").exists()
    assert not Path("pkg/evil.py").exists()
    assert not Path(".git/hook.py").exists()
""",
    )
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    res = controller.run(tmp_path, cache_dir=cache)
    assert res["status"] == "passed", res

    # Direct .py edge targeting excluded namespace (.git) must be refused.
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.dependency_graph.edges]
"tests/test_links.py::test_multihop_symlink_works" = [".git/hook.py::SECRET"]
""",
    )
    with pytest.raises(DeclarationError, match="excluded"):
        model.load(tmp_path)

    # Symlinked python_roots must be refused.
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir(exist_ok=True)
    (tmp_path / "linked_root").symlink_to(outside)
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
python_roots = ["linked_root"]
""",
    )
    with pytest.raises(DeclarationError, match="symlink"):
        model.load(tmp_path)

    # ::<module> in overrides must be refused.
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.dependency_graph.overrides."tests/test_links.py::<module>"]
telescoped = false
""",
    )
    with pytest.raises(DeclarationError, match="invalid definition name"):
        model.load(tmp_path)


def test_pool_consistency_for_discover_false_edges_and_marker_opt_in(tmp_path):
    """discover=false with override edges and marker telescoped=True over config telescoped=false stay in pool."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.dependency_graph.overrides."tests/test_pool.py::test_manual_edge"]
discover = false
edges = ["pkg/only_edge.py::VALUE"]

[tool.pytest_telescope.dependency_graph.overrides."tests/test_pool.py::test_marker_wins"]
telescoped = false
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/only_edge.py", "VALUE = 'edge-ok'\n")
    _write(tmp_path, "pkg/re_opted.py", "REOPT = 'marker-won'\n")
    _write(
        tmp_path,
        "tests/test_pool.py",
        """\
from pathlib import Path
import pytest

def test_manual_edge():
    assert Path("pkg/only_edge.py").exists()

@pytest.mark.telescope(telescoped=True)
def test_marker_wins():
    from pkg.re_opted import REOPT
    assert REOPT == "marker-won"
    assert Path("pkg/re_opted.py").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    res = controller.run(tmp_path, cache_dir=cache)
    assert res["status"] == "passed", res
    assert [row["route"] for row in res["units"]] == ["scoped", "scoped"]

    # explain() on file target with discover=false includes override edge provenance.
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.dependency_graph.overrides."tests/test_pool.py"]
discover = false
inputs = ["pkg/only_edge.py"]
""",
    )
    manifest = model.load(tmp_path)
    explained = manifest.dep_graph.explain("tests/test_pool.py")
    assert set(explained["provenance"]) == set(explained["inputs"])


def test_routing_consistency_without_dep_graph_and_for_inherited_and_nested_classes(tmp_path):
    """Worker and controller agree on module opt-out + inner scope, telescoped=True refusal, inherited & nested classes."""
    # Case A: with dependency_graph disabled, telescoped=True without scope fields is refused.
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = false
""",
    )
    _write(
        tmp_path,
        "tests/test_bad_marker.py",
        """\
import pytest

@pytest.mark.telescope(telescoped=True)
def test_bad():
    assert True
""",
    )
    with pytest.raises(DeclarationError, match="telescoped=True"):
        model.load(tmp_path)

    # Case B: without dependency_graph, module telescoped=False + inner inputs=[...] runs mixed cleanly.
    (tmp_path / "tests/test_bad_marker.py").unlink()
    _write(tmp_path, "host_flag.txt", "host\n")
    _write(tmp_path, "pkg/a.py", "A = 1\n")
    _write(
        tmp_path,
        "tests/test_mod_optout.py",
        """\
from pathlib import Path
import pytest

pytestmark = pytest.mark.telescope(telescoped=False)

def test_ordinary():
    assert Path("host_flag.txt").exists()

@pytest.mark.telescope(inputs=["pkg/a.py"])
def test_inner_scoped():
    assert Path("pkg/a.py").exists()
    assert not Path("host_flag.txt").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    res_b = controller.run(tmp_path, cache_dir=cache)
    assert res_b["status"] == "passed", res_b
    assert sorted(row["route"] for row in res_b["units"]) == ["ordinary", "scoped"]

    # Case C: with dependency_graph, inherited test method and nested test class overrides match worker.
    (tmp_path / "tests/test_mod_optout.py").unlink()
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true

[tool.pytest_telescope.dependency_graph.overrides."tests/test_classes.py::TestSub"]
telescoped = false

[tool.pytest_telescope.dependency_graph.overrides."tests/test_classes.py::TestOuter.TestInner"]
telescoped = false
""",
    )
    _write(
        tmp_path,
        "tests/test_classes.py",
        """\
from pathlib import Path

class _Base:
    def test_inherited(self):
        assert True

class TestSub(_Base):
    pass

class TestScopedSub(_Base):
    pass

class TestOuter:
    class TestInner:
        def test_nested(self):
            assert Path("host_flag.txt").exists()

    def test_outer_scoped(self):
        assert not Path("host_flag.txt").exists()
""",
    )
    res_c = controller.run(tmp_path, cache_dir=cache)
    assert res_c["status"] == "passed", res_c
    # TestSub.test_inherited (ordinary), TestScopedSub.test_inherited (scoped),
    # TestOuter.TestInner.test_nested (ordinary), TestOuter.test_outer_scoped (scoped).
    assert sorted(row["route"] for row in res_c["units"]) == [
        "ordinary",
        "ordinary",
        "scoped",
        "scoped",
    ]


def test_plugins_super_fixture_shadowed_local_import_imported_fixture_and_alias(tmp_path):
    """Covers pytest_plugins package inits, super-fixture shadowing, local import shadowing, imported fixtures, and `import pkg.sub as pkg`."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = true
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/sub/__init__.py", "")
    _write(tmp_path, "pkg/sub/mod.py", "VAL = 'alias-ok'\n")
    _write(tmp_path, "pkg/plugin_dep.py", "PLUG = 'plug-ok'\n")
    _write(
        tmp_path,
        "pkg/sub/my_plugin.py",
        """\
import pytest

@pytest.fixture
def plugin_fx():
    from pkg.plugin_dep import PLUG
    return PLUG
""",
    )
    _write(tmp_path, "pkg/outer_dep.py", "OUTER = 'outer-ok'\n")
    _write(tmp_path, "pkg/fx_dep.py", "IMP_FX = 'imp-fx-ok'\n")
    _write(
        tmp_path,
        "pkg/shared_fixtures.py",
        """\
import pytest

@pytest.fixture
def imported_fx():
    from pkg.fx_dep import IMP_FX
    return IMP_FX
""",
    )
    _write(tmp_path, "pkg/real_helper.py", "def helper():\n    return 'real-helper'\n")
    _write(
        tmp_path,
        "tests/conftest.py",
        """\
import pytest
from pkg.shared_fixtures import imported_fx  # noqa: F401

pytest_plugins = ["pkg.sub.my_plugin"]

@pytest.fixture
def client():
    from pkg.outer_dep import OUTER
    return OUTER
""",
    )
    _write(
        tmp_path,
        "tests/test_edge_cases.py",
        """\
import pytest
import pkg.sub.mod as pkg

helper = None

@pytest.fixture
def client(client):
    return client + "+wrapped"

def test_all_edges(plugin_fx, imported_fx, client):
    from pkg.real_helper import helper
    assert plugin_fx == "plug-ok"
    assert imported_fx == "imp-fx-ok"
    assert client == "outer-ok+wrapped"
    assert helper() == "real-helper"
    assert pkg.VAL == "alias-ok"
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    res = controller.run(tmp_path, cache_dir=cache)
    assert res["status"] == "passed", res
    assert len(res["units"]) == 1
    assert res["units"][0]["route"] == "scoped"


def test_dependency_graph_enabled_by_default_without_config(tmp_path):
    """With no [tool.pytest_telescope.dependency_graph] section and no markers, tests auto-discover imports and run scoped."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/leaf.py", "VAL = 7\n")
    _write(tmp_path, "pkg/mid.py", "from pkg.leaf import VAL\ndef get():\n    return VAL\n")
    _write(tmp_path, "pkg/unused.py", "UNUSED = 99\n")
    _write(
        tmp_path,
        "tests/test_zero_config.py",
        """\
from pathlib import Path
from pkg.mid import get

def test_auto_scoped():
    assert get() == 7
    assert Path("pkg/mid.py").exists()
    assert Path("pkg/leaf.py").exists()
    assert not Path("pkg/unused.py").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    first = controller.run(tmp_path, cache_dir=cache)
    assert first["status"] == "passed", first
    assert first["units"][0]["route"] == "scoped"
    assert first["units"][0]["outcome"] == "executed"

    second = controller.run(tmp_path, cache_dir=cache)
    assert second["status"] == "passed", second
    assert second["units"][0]["outcome"] == "reused"


def test_sibling_helper_package_relative_import_in_non_package_subdir(tmp_path):
    """Sibling fallback must not pollute _file_to_module and break relative imports inside helper packages."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest_telescope]
test_roots = ["tests"]
""",
    )
    _write(tmp_path, "tests/sub/helper_pkg/__init__.py", "from .util import VALUE\n")
    _write(tmp_path, "tests/sub/helper_pkg/util.py", "VALUE = 'nested-sibling-ok'\n")
    _write(
        tmp_path,
        "tests/sub/test_sibling_pkg.py",
        """\
from pathlib import Path
import helper_pkg

def test_relative_import_inside_sibling_package():
    assert helper_pkg.VALUE == "nested-sibling-ok"
    assert Path("tests/sub/helper_pkg/__init__.py").exists()
    assert Path("tests/sub/helper_pkg/util.py").exists()
""",
    )
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    res = controller.run(tmp_path, cache_dir=cache)
    assert res["status"] == "passed", res
    assert res["units"][0]["route"] == "scoped"


def test_memoized_static_closure_matches_full_bfs_and_bounds_work(tmp_path, monkeypatch):
    """Static SCC memoization matches record_paths=True BFS across cycles, edges, and fixtures,
    avoids false fixture edges on production parameters, and resolves shared modules once."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph.edges]
"pkg/cycle_b.py::step_b" = ["data/shared.txt"]
""",
    )
    _write(tmp_path, "data/shared.txt", "shared\n")
    _write(tmp_path, "data/fixture_only.txt", "fixture-only\n")
    _write(tmp_path, "pkg/__init__.py", "")
    # Mutual cycle A <-> B, plus a production parameter named `my_fx` that must NOT bind to test fixture `my_fx`.
    _write(
        tmp_path,
        "pkg/cycle_a.py",
        """\
from pkg import cycle_b

def step_a(my_fx):
    return cycle_b.step_b(my_fx)
""",
    )
    _write(
        tmp_path,
        "pkg/cycle_b.py",
        """\
from pkg import cycle_a, leaf

def step_b(val):
    if val < 0:
        return cycle_a.step_a(0)
    return leaf.get_val()
""",
    )
    _write(tmp_path, "pkg/leaf.py", "def get_val():\n    return 42\n")
    _write(tmp_path, "pkg/fx_dep.py", "FX_VAL = 99\n")
    # Imported fixture helper referencing another fixture (`other_fx`).
    _write(
        tmp_path,
        "pkg/uses_fixture_helper.py",
        """\
import pytest
from pkg.fx_dep import FX_VAL

@pytest.fixture
def imported_fx(other_fx):
    return FX_VAL + other_fx
""",
    )
    _write(tmp_path, "pkg/other_fx_mod.py", "OTHER = 1\n")
    _write(
        tmp_path,
        "tests/conftest.py",
        """\
import pytest

@pytest.fixture
def my_fx():
    from pkg.fx_dep import FX_VAL
    return FX_VAL

@pytest.fixture
def other_fx():
    from pkg.other_fx_mod import OTHER
    return OTHER
""",
    )
    # 12 test files sharing the cyclic production graph.
    for i in range(12):
        _write(
            tmp_path,
            f"tests/test_shared_{i}.py",
            f"""\
from pkg.cycle_a import step_a

def test_case_{i}():
    assert step_a(1) == 42
""",
        )
    # A test file that explicitly requests `my_fx` and uses `imported_fx`.
    _write(
        tmp_path,
        "tests/test_with_fixture.py",
        """\
from pkg.cycle_a import step_a
from pkg.uses_fixture_helper import imported_fx  # noqa: F401

def test_uses_both(my_fx, imported_fx):
    assert step_a(my_fx) == 42
    assert imported_fx == 100
""",
    )

    from pytest_telescope import dep_graph as dep_graph_mod
    from pytest_telescope import model as model_mod

    orig_import_bindings = dep_graph_mod.DependencyGraph._import_edges_and_bindings
    import_calls: list[str] = []

    def counting_import_bindings(self, filename, imports):
        import_calls.append(filename)
        return orig_import_bindings(self, filename, imports)

    monkeypatch.setattr(
        dep_graph_mod.DependencyGraph,
        "_import_edges_and_bindings",
        counting_import_bindings,
    )

    manifest = model_mod.load(tmp_path)
    graph = manifest.dep_graph
    assert graph is not None

    # Every production module's top-level imports were resolved at most once despite 13 test files.
    assert import_calls.count("pkg/cycle_a.py") == 1
    assert import_calls.count("pkg/cycle_b.py") == 1
    assert import_calls.count("pkg/leaf.py") == 1

    # Compare memoized (record_paths=False) vs un-shortcutted BFS (record_paths=True) for every file.
    for test_file in sorted(manifest.inventory):
        fast_scope, _ = graph.resolve_file_union(test_file, record_paths=False)
        full_scope, _ = graph.resolve_file_union(test_file, record_paths=True)
        assert fast_scope.inputs == full_scope.inputs, test_file

    # `test_shared_0.py` calls `step_a(my_fx)` — `my_fx` is a production parameter name, NOT a test fixture,
    # so `pkg/fx_dep.py` (used only by conftest's `my_fx`) must NOT be pulled into `test_shared_0.py`!
    shared_inputs = set(graph.resolve_file_union("tests/test_shared_0.py")[0].inputs)
    assert "data/shared.txt" in shared_inputs
    assert "pkg/cycle_a.py" in shared_inputs
    assert "pkg/cycle_b.py" in shared_inputs
    assert "pkg/leaf.py" in shared_inputs
    assert "pkg/fx_dep.py" not in shared_inputs
    assert "pkg/other_fx_mod.py" not in shared_inputs

    # Meanwhile `test_with_fixture.py` explicitly requests `my_fx` and `imported_fx` (which chains to `other_fx`).
    fx_inputs = set(graph.resolve_file_union("tests/test_with_fixture.py")[0].inputs)
    assert "pkg/fx_dep.py" in fx_inputs
    assert "pkg/other_fx_mod.py" in fx_inputs
    assert "data/shared.txt" in fx_inputs

    # Run end-to-end in real Bubblewrap to confirm execution passes with memoized scopes.
    cache = tmp_path.parent / (tmp_path.name + "-cache")
    res = controller.run(tmp_path, cache_dir=cache)
    assert res["status"] == "passed", res
    assert res["cases"]["passed"] == 13


def test_tarjan_pure_false_propagation_symlinks_reentry_and_extra_edges(tmp_path):
    """Exercise Tarjan pure=False SCC propagation, symlinks, test_file re-entry, and extra_edges."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph.overrides."tests/test_edges.py"]
edges = ["data/override_edge.txt"]
""",
    )
    _write(tmp_path, "data/override_edge.txt", "override-edge\n")
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/real_target.py", "SYM_VAL = 'from-symlink'\n")
    (tmp_path / "pkg/link_mod.py").symlink_to("real_target.py")

    # Non-fixture cyclic helper SCC (h1 <-> h2) where h2 references a fixture-consuming node
    # (`usefix_helper` decorated with @pytest.mark.usefixtures), exercising Tarjan pure=False
    # propagation across the SCC while keeping sibling `pure_leaf` cached.
    _write(tmp_path, "pkg/pure_leaf.py", "def pure_fn():\n    return 7\n")
    _write(tmp_path, "pkg/fx_secret.py", "SECRET = 'fx-ok'\n")
    _write(
        tmp_path,
        "pkg/scc_impure_a.py",
        """\
from pkg import scc_impure_b, pure_leaf

def h1():
    return pure_leaf.pure_fn() + scc_impure_b.h2()
""",
    )
    _write(
        tmp_path,
        "pkg/scc_impure_b.py",
        """\
import pytest
from pkg import scc_impure_a

@pytest.mark.usefixtures("secret_fx")
def usefix_target():
    return 1

def h2():
    if False:
        return scc_impure_a.h1()
    return usefix_target()
""",
    )
    # Circular helper that imports back into `tests/test_reentry.py`.
    _write(
        tmp_path,
        "pkg/reentry_helper.py",
        """\
def call_back():
    import tests.test_reentry as tr
    return tr.MARKER_VAL
""",
    )
    _write(
        tmp_path,
        "tests/conftest.py",
        """\
import pytest

@pytest.fixture
def secret_fx():
    from pkg.fx_secret import SECRET
    return SECRET
""",
    )
    _write(
        tmp_path,
        "tests/test_edges.py",
        """\
from pathlib import Path
from pkg.link_mod import SYM_VAL
from pkg.scc_impure_a import h1

def test_tarjan_and_symlink(secret_fx):
    assert SYM_VAL == "from-symlink"
    assert h1() == 8
    assert secret_fx == "fx-ok"
    assert Path("data/override_edge.txt").read_text().strip() == "override-edge"
""",
    )
    _write(
        tmp_path,
        "tests/test_reentry.py",
        """\
from pkg.reentry_helper import call_back

MARKER_VAL = 123

def test_reentry(secret_fx):
    assert call_back() == 123
    assert secret_fx == "fx-ok"
""",
    )

    from pytest_telescope import model as model_mod

    manifest = model_mod.load(tmp_path)
    graph = manifest.dep_graph
    assert graph is not None

    # Directly trigger Tarjan on the impure SCC root to verify pure=False propagation & pure sibling caching.
    assert graph._compute_static_closure(("pkg/scc_impure_a.py", "h1")) is None
    assert graph._static_closure_cache[("pkg/scc_impure_a.py", "h1")] is None
    assert graph._static_closure_cache[("pkg/scc_impure_b.py", "h2")] is None
    assert graph._static_closure_cache[("pkg/pure_leaf.py", "pure_fn")] is not None

    # Verify exact parity between record_paths=False and record_paths=True across both files.
    for test_file in sorted(manifest.inventory):
        fast_scope, _ = graph.resolve_file_union(test_file, record_paths=False)
        full_scope, _ = graph.resolve_file_union(test_file, record_paths=True)
        assert fast_scope.inputs == full_scope.inputs, test_file

    edges_inputs = set(graph.resolve_file_union("tests/test_edges.py")[0].inputs)
    assert {
        "pkg/link_mod.py",
        "pkg/real_target.py",
        "pkg/fx_secret.py",
        "data/override_edge.txt",
    } <= edges_inputs

    cache = tmp_path.parent / (tmp_path.name + "-cache")
    res = controller.run(tmp_path, cache_dir=cache)
    assert res["status"] == "passed", res
    assert res["cases"]["passed"] == 2


def test_custom_python_functions_and_aliased_test_functions_resolve_fixtures(tmp_path):
    """Custom python_functions (inherited) and aliased/re-exported test functions resolve fixtures."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]
python_functions = ["test_*", "check_*"]

[tool.pytest_telescope]
test_roots = ["tests"]
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/inherited_dep.py", "INHERITED = 'ok-inherited'\n")
    _write(tmp_path, "pkg/aliased_dep.py", "ALIASED = 'ok-aliased'\n")
    _write(tmp_path, "pkg/assigned_dep.py", "ASSIGNED = 'ok-assigned'\n")
    _write(
        tmp_path,
        "tests/conftest.py",
        """\
import pytest

@pytest.fixture
def inherited_fx():
    from pkg.inherited_dep import INHERITED
    return INHERITED

@pytest.fixture
def aliased_fx():
    from pkg.aliased_dep import ALIASED
    return ALIASED

@pytest.fixture
def assigned_fx():
    from pkg.assigned_dep import ASSIGNED
    return ASSIGNED
""",
    )
    _write(
        tmp_path,
        "tests/base_helpers.py",
        """\
class BaseSuite:
    def check_inherited(self, inherited_fx):
        assert inherited_fx == "ok-inherited"

def verify_aliased(aliased_fx):
    assert aliased_fx == "ok-aliased"

def verify_assigned(assigned_fx):
    assert assigned_fx == "ok-assigned"
""",
    )
    _write(
        tmp_path,
        "tests/test_patterns.py",
        """\
from tests.base_helpers import BaseSuite, verify_aliased as test_imported_alias, verify_assigned

class TestChild(BaseSuite):
    pass

test_assigned_alias = verify_assigned
""",
    )

    from pytest_telescope import model as model_mod

    manifest = model_mod.load(tmp_path)
    graph = manifest.dep_graph
    assert graph is not None
    fast_scope, _ = graph.resolve_file_union("tests/test_patterns.py", record_paths=False)
    full_scope, _ = graph.resolve_file_union("tests/test_patterns.py", record_paths=True)
    assert fast_scope.inputs == full_scope.inputs
    assert {
        "pkg/inherited_dep.py",
        "pkg/aliased_dep.py",
        "pkg/assigned_dep.py",
    } <= set(fast_scope.inputs)

    cache = tmp_path.parent / (tmp_path.name + "-cache")
    res = controller.run(tmp_path, cache_dir=cache)
    assert res["status"] == "passed", res
    assert res["cases"]["passed"] == 3


def test_future_annotations_avoids_spurious_module_edges_while_preserving_eager_and_decorated(
    tmp_path,
):
    """PEP 563 skips undecorated function annotations at <module> load time, while eager and decorated keep them."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]
""",
    )
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/heavy.py", "HEAVY = 1\n")
    _write(
        tmp_path,
        "pkg/pep563_mod.py",
        """\
from __future__ import annotations

class LazyHolder:
    def heavy_method(self):
        from pkg.heavy import HEAVY
        return HEAVY

def unused_helper(x: LazyHolder) -> LazyHolder:
    return x

def light_fn():
    return 10
""",
    )
    _write(
        tmp_path,
        "pkg/pep563_decorated.py",
        """\
from __future__ import annotations

def passthrough(fn):
    return fn

class LazyHolder:
    def heavy_method(self):
        from pkg.heavy import HEAVY
        return HEAVY

@passthrough
def decorated_helper(x: LazyHolder) -> LazyHolder:
    return x

def light_fn():
    return 20
""",
    )
    _write(
        tmp_path,
        "pkg/eager_mod.py",
        """\
class LazyHolder:
    def heavy_method(self):
        from pkg.heavy import HEAVY
        return HEAVY

def unused_helper(x: LazyHolder) -> LazyHolder:
    return x

def light_fn():
    return 30
""",
    )
    _write(
        tmp_path,
        "tests/test_annotations.py",
        """\
def test_pep563_light():
    from pkg.pep563_mod import light_fn
    assert light_fn() == 10

def test_pep563_decorated_light():
    from pkg.pep563_decorated import light_fn
    assert light_fn() == 20

def test_eager_light():
    from pkg.eager_mod import light_fn
    assert light_fn() == 30
""",
    )

    from pytest_telescope import model as model_mod
    from pytest_telescope.result import owner_identity

    manifest = model_mod.load(tmp_path)
    graph = manifest.dep_graph
    assert graph is not None

    def item_inputs(fn_name):
        owners = [
            owner_identity("tests/test_annotations.py", []),
            owner_identity("tests/test_annotations.py", [fn_name]),
        ]
        return set(graph.resolve_item("tests/test_annotations.py", owners)[0].inputs)

    # PEP 563 undecorated annotation does NOT pull pkg/heavy.py into light_fn().
    assert "pkg/heavy.py" not in item_inputs("test_pep563_light")
    # PEP 563 decorated function conservatively keeps annotation reference at <module> time.
    assert "pkg/heavy.py" in item_inputs("test_pep563_decorated_light")
    # Without PEP 563, annotations are evaluated at def time so pkg/heavy.py is included.
    assert "pkg/heavy.py" in item_inputs("test_eager_light")

    cache = tmp_path.parent / (tmp_path.name + "-cache")
    res = controller.run(tmp_path, cache_dir=cache)
    assert res["status"] == "passed", res
    assert res["cases"]["passed"] == 3


def test_python_roots_index_skips_absent_lstats_and_enforces_confinement(tmp_path, monkeypatch):
    """Directory index avoids O(imports * roots) lstat probes and ignores escaping symlinks/venvs."""
    import json

    from pytest_telescope import dep_graph as dg_mod
    from pytest_telescope import model as model_mod

    proj = tmp_path / "proj"
    outside = tmp_path / "outside"
    _write(outside, "__init__.py", "LEAK = 1\n")

    roots = [f"roots/r{i:02d}" for i in range(32)]
    for i, r in enumerate(roots):
        (proj / r).mkdir(parents=True, exist_ok=True)
        if i == 0:
            _write(proj, f"{r}/pkg/__init__.py", "")
            _write(proj, f"{r}/pkg/mod.py", "A = 1\nB = 2\nC = 3\n")
            _write(proj, f"{r}/my_venv/pyvenv.cfg", "home = /usr/bin\n")
            _write(proj, f"{r}/my_venv/__init__.py", "BAD = 1\n")
            # Unrelated sibling dirs with symlinked or directory pyvenv.cfg must be safely
            # excluded without dropping the rest of the python_root or crashing model.load().
            _write(proj, f"{r}/sym_cfg_dir/__init__.py", "BAD = 2\n")
            (proj / f"{r}/sym_cfg_dir/pyvenv.cfg").symlink_to(outside / "__init__.py")
            (proj / f"{r}/dir_cfg_dir/pyvenv.cfg").mkdir(parents=True)
            _write(proj, f"{r}/dir_cfg_dir/__init__.py", "BAD = 3\n")
            (proj / f"{r}/escaped_pkg").symlink_to(outside)
            _write(proj, f"{r}/conftest.py", "ROOT_CF = 1\n")

    _write(
        proj,
        "pyproject.toml",
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n\n'
        '[tool.pytest_telescope]\ntest_roots = ["tests"]\n\n'
        "[tool.pytest_telescope.dependency_graph]\nenabled = true\n"
        f"python_roots = {json.dumps(roots)}\n",
    )
    _write(
        proj,
        "tests/test_probes.py",
        """\
import os, sys, json, re, math, time, uuid, copy, enum, abc, io
import pathlib, typing, collections, dataclasses, functools, itertools
import logging, contextlib, hashlib, zlib, sqlite3, tempfile, stat
import posixpath, fnmatch, ast, multiprocessing, threading, shutil
from pkg.mod import A, B, C

def test_ok():
    assert A + B + C == 6 and os.path.join("a", "b")
""",
    )

    probed_paths: list[str] = []
    orig_follow = dg_mod._follow_safe_symlink_details

    def spy_follow(root, rel, excluded, excluded_memo=None):
        probed_paths.append(rel)
        return orig_follow(root, rel, excluded, excluded_memo)

    monkeypatch.setattr(dg_mod, "_follow_safe_symlink_details", spy_follow)

    manifest = model_mod.load(proj)
    assert manifest.dep_graph is not None
    # None of the 30+ stdlib modules or pkg.mod.A/B/C symbols should trigger lstat probes!
    assert not any("json" in p or "sqlite3" in p or "pkg/mod/A" in p for p in probed_paths)
    assert len(manifest.dep_graph._absent_probes) < 15

    # Directory index excludes venvs (including symlinked/dir pyvenv.cfg) and symlink dirs,
    # while still indexing sibling packages and conftest.py cleanly.
    r0_entries = manifest.dep_graph._get_dir_entries("roots/r00")
    assert r0_entries is not None
    assert "pkg" in r0_entries
    assert "conftest.py" in r0_entries
    assert "my_venv" not in r0_entries
    assert "sym_cfg_dir" not in r0_entries
    assert "dir_cfg_dir" not in r0_entries
    assert "escaped_pkg" not in r0_entries

    # Guard also handles a python_root itself acquiring a symlinked pyvenv.cfg without raising.
    from pytest_telescope.dep_graph_store import VerifiedDiskReader

    (proj / "roots/r01/pyvenv.cfg").symlink_to(outside / "__init__.py")
    fresh_reader = VerifiedDiskReader(proj, set(), {})
    try:
        assert fresh_reader.list_dir_entries("roots/r01") is None
    finally:
        fresh_reader.close()
    manifest.dep_graph.close_readers()
