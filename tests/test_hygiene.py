"""Behavioral and CLI tests for [tool.pytest_telescope.hygiene] and deps --blast-radius."""

import json
from pathlib import Path

import pytest

from pytest_telescope import controller, model
from pytest_telescope.hygiene import blast_radius, check_hygiene
from pytest_telescope.model import DeclarationError


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _run_cli(monkeypatch, capsys, cwd: Path, argv: list[str]) -> tuple[int, dict]:
    monkeypatch.chdir(cwd)
    code = controller.main(argv)
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    return code, payload


def test_unconfigured_hygiene_reports_baseline_and_exits_zero(tmp_path, monkeypatch, capsys):
    """Running check without [tool.pytest_telescope.hygiene] exits 0 with baseline metrics."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["src"]

[tool.pytest_telescope]
test_roots = ["tests"]
""",
    )
    _write(tmp_path, "src/pkg/__init__.py", "")
    _write(tmp_path, "src/pkg/core.py", "def add(a, b):\n    return a + b\n")
    _write(
        tmp_path,
        "tests/test_core.py",
        "from pkg.core import add\ndef test_add():\n    assert add(1, 2) == 3\n",
    )

    code, payload = _run_cli(monkeypatch, capsys, tmp_path, ["check", "--strict-tighten"])
    assert code == 0
    assert payload["mode"] == "check"
    assert payload["status"] == "passed"
    assert payload["ok"] is True
    assert payload["configured"] is False
    assert payload["summary"]["rules_checked"] == 0
    assert payload["summary"]["multi_file_scc_count"] == 0
    assert payload["summary"]["production_file_count"] == 2
    assert payload["summary"]["scoped_test_file_count"] == 1
    assert payload["violations"] == []
    assert payload["tightenable"] == []


def test_whole_repo_adp_cross_package_manual_edges_and_forbid_scc_files(
    tmp_path, monkeypatch, capsys
):
    """Whole-repo Tarjan SCC spans multiple python_roots and manual edges, ignores intra-file
    recursion and definition-level DAGs, and emits shortest boundary-crossing witness cycles."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["packages/alpha/src", "packages/beta/src"]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
python_roots = ["packages/alpha/src", "packages/beta/src"]

[tool.pytest_telescope.dependency_graph.edges]
"packages/beta/src/beta/bridge.py::dispatch" = ["packages/alpha/src/alpha/hub.py::step_one"]

[tool.pytest_telescope.hygiene]
max_scc_files = 1
max_scc_defs = 2
allow_cross_package_scc = false
forbid_scc_files = ["packages/alpha/src/alpha/hub.py"]
""",
    )
    _write(tmp_path, "packages/alpha/src/alpha/__init__.py", "")
    # Include an intra-file 2-def cycle (local_a <-> local_b) inside hub.py to verify that
    # forbid_scc_files finds the multi-file witness cycle rather than the intra-file cycle!
    _write(
        tmp_path,
        "packages/alpha/src/alpha/hub.py",
        """\
def local_a(n):
    return local_b(n - 1) if n > 0 else 0

def local_b(n):
    return local_a(n - 1) if n > 0 else 1

def step_one():
    from beta.bridge import dispatch
    return dispatch()
""",
    )
    # Intra-file recursion in pure_math.py and file-level mutual import that is a def-level DAG.
    _write(
        tmp_path,
        "packages/alpha/src/alpha/pure_math.py",
        """\
def even(n):
    return True if n == 0 else odd(n - 1)

def odd(n):
    return False if n == 0 else even(n - 1)

def dag_leaf():
    return 7
""",
    )
    _write(tmp_path, "packages/beta/src/beta/__init__.py", "")
    _write(
        tmp_path,
        "packages/beta/src/beta/dag_peer.py",
        """\
def call_alpha():
    from alpha.pure_math import dag_leaf
    return dag_leaf()
""",
    )
    _write(
        tmp_path,
        "packages/beta/src/beta/bridge.py",
        """\
def dispatch():
    return "bridged"
""",
    )
    _write(tmp_path, "tests/test_smoke.py", "def test_ok():\n    assert True\n")

    code, payload = _run_cli(monkeypatch, capsys, tmp_path, ["check"])
    assert code == 1
    assert payload["ok"] is False
    assert payload["status"] == "failed"
    # Only hub.py::step_one <-> bridge.py::dispatch is a multi-file SCC (pure_math is intra-file!).
    assert payload["summary"]["multi_file_scc_count"] == 1
    assert payload["summary"]["max_scc_files"] == 2
    assert payload["summary"]["max_scc_defs"] == 2
    assert payload["summary"]["cross_package_scc_count"] == 1

    by_rule = {v["rule"]: v for v in payload["violations"]}
    assert set(by_rule) == {
        "max_scc_files",
        "allow_cross_package_scc",
        "forbid_scc_files",
    }
    expected_cycle = [
        "packages/alpha/src/alpha/hub.py::step_one",
        "packages/beta/src/beta/bridge.py::dispatch",
        "packages/alpha/src/alpha/hub.py::step_one",
    ]
    assert by_rule["allow_cross_package_scc"]["packages"] == [
        "packages/alpha/src/alpha",
        "packages/beta/src/beta",
    ]
    assert by_rule["allow_cross_package_scc"]["witness_path"] == expected_cycle
    assert by_rule["forbid_scc_files"]["file"] == "packages/alpha/src/alpha/hub.py"
    assert by_rule["forbid_scc_files"]["scc_file_count"] == 2
    assert by_rule["forbid_scc_files"]["scc_def_count"] == 2
    assert by_rule["forbid_scc_files"]["witness_path"] == expected_cycle

    # Also test intra-package cycle allowed when allow_cross_package_scc = false and max_scc_files unset.
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["packages/alpha/src", "packages/beta/src"]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
python_roots = ["packages/alpha/src", "packages/beta/src"]

[tool.pytest_telescope.hygiene]
allow_cross_package_scc = false
""",
    )
    _write(
        tmp_path,
        "packages/alpha/src/alpha/hub.py",
        "def a_fn():\n    from alpha.peer import b_fn\n    return b_fn()\n",
    )
    _write(
        tmp_path,
        "packages/alpha/src/alpha/peer.py",
        "def b_fn():\n    from alpha.hub import a_fn\n    return a_fn()\n",
    )
    code_intra_pkg, payload_intra_pkg = _run_cli(monkeypatch, capsys, tmp_path, ["check"])
    assert code_intra_pkg == 0
    assert payload_intra_pkg["ok"] is True
    assert payload_intra_pkg["summary"]["multi_file_scc_count"] == 1
    assert payload_intra_pkg["summary"]["cross_package_scc_count"] == 0


def test_conftest_max_files_per_suite_and_fan_out_attribution(tmp_path, monkeypatch, capsys):
    """conftest_max_files enforces suite and '*' ceilings and attributes bloat to top fan-out edges."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["src"]

[tool.pytest_telescope.suites.unit]
root = "."
config = "pyproject.toml"
test_roots = ["tests/unit"]

[tool.pytest_telescope.suites.integ]
root = "."
config = "pyproject.toml"
test_roots = ["tests/integ"]

[tool.pytest_telescope.dependency_graph]
python_roots = ["src"]

[tool.pytest_telescope.hygiene.conftest_max_files]
"*" = 2
integ = 6
""",
    )
    _write(tmp_path, "src/app/__init__.py", "")
    _write(tmp_path, "src/app/light.py", "LIGHT = 1\n")
    _write(tmp_path, "src/app/db_leaf.py", "LEAF = 2\n")
    _write(tmp_path, "src/app/db_pool.py", "from app import db_leaf\nPOOL = db_leaf.LEAF\n")
    _write(tmp_path, "src/app/heavy.py", "from app import db_pool\nHEAVY = db_pool.POOL\n")

    # Unit conftest eagerly imports heavy (reaching app/__init__, heavy, db_pool, db_leaf) + light -> 6 files total.
    _write(
        tmp_path,
        "tests/unit/conftest.py",
        "import app.heavy\nimport app.light\n",
    )
    _write(tmp_path, "tests/unit/test_u.py", "def test_u():\n    assert True\n")

    # Integ conftest imports heavy too (5 files total <= integ ceiling 6).
    _write(tmp_path, "tests/integ/conftest.py", "import app.heavy\n")
    _write(tmp_path, "tests/integ/test_i.py", "def test_i():\n    assert True\n")

    code, payload = _run_cli(monkeypatch, capsys, tmp_path, ["check"])
    assert code == 1
    assert len(payload["violations"]) == 1
    v = payload["violations"][0]
    assert v["rule"] == "conftest_max_files"
    assert v["suite"] == "unit"
    assert v["ceiling"] == 2
    assert v["measured"] == 6
    assert v["top_fan_out"][0] == {
        "source": "tests/unit/conftest.py::<module>",
        "target": "src/app/heavy.py::<module>",
        "reachable_files": 4,
    }

    # Selecting only --suite integ passes!
    code_integ, payload_integ = _run_cli(
        monkeypatch, capsys, tmp_path, ["check", "--suite", "integ"]
    )
    assert code_integ == 0
    assert payload_integ["ok"] is True
    assert payload_integ["suites"] == ["integ"]


def test_layers_shortest_definition_witness_path_and_symbol_sources(tmp_path, monkeypatch, capsys):
    """layers.forbid finds the exact shortest BFS witness path and symbol sources stay narrow."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["src"]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
python_roots = ["src"]

[[tool.pytest_telescope.hygiene.layers]]
name = "contracts"
sources = ["src/pkg/contracts.py"]
max_files = 2
forbid = ["src/pkg/plugins/"]

[[tool.pytest_telescope.hygiene.layers]]
name = "narrow-symbol"
sources = ["src/pkg/mixed.py::pure_fn"]
max_files = 1
forbid = ["src/pkg/plugins"]
""",
    )
    _write(tmp_path, "src/pkg/__init__.py", "")
    # Two paths from contracts.py to plugins/sql.py::connect:
    # Longer 4-hop path: contracts::parse -> long1::s1 -> long2::s2 -> sql::connect
    # Shorter 2-hop path: contracts::parse -> mid::Bridge -> mid::Bridge.open -> sql::connect
    # Even shorter 2-hop class-body path: contracts::validate -> adapter::Loader -> sql::connect
    _write(
        tmp_path,
        "src/pkg/contracts.py",
        """\
def parse():
    from pkg.long1 import s1
    return s1()

def validate():
    from pkg.adapter import Loader
    return Loader
""",
    )
    _write(
        tmp_path,
        "src/pkg/long1.py",
        "def s1():\n    from pkg.long2 import s2\n    return s2()\n",
    )
    _write(
        tmp_path,
        "src/pkg/long2.py",
        "def s2():\n    from pkg.plugins.sql import connect\n    return connect()\n",
    )
    _write(
        tmp_path,
        "src/pkg/adapter.py",
        """\
from pkg.plugins.sql import connect

class Loader:
    HOOK = connect
""",
    )
    _write(tmp_path, "src/pkg/plugins/__init__.py", "")
    _write(tmp_path, "src/pkg/plugins/sql.py", "def connect():\n    return 'sql'\n")

    # mixed.py has pure_fn (0 external deps) AND heavy_fn (imports pkg.plugins.sql).
    # Layer "narrow-symbol" seeds ONLY mixed.py::pure_fn, so it must NOT trip forbid or max_files!
    _write(
        tmp_path,
        "src/pkg/mixed.py",
        """\
def pure_fn(x: int) -> int:
    return x + 1

def heavy_fn():
    from pkg.plugins.sql import connect
    return connect()
""",
    )
    _write(tmp_path, "tests/test_ok.py", "def test_ok():\n    assert True\n")

    code, payload = _run_cli(monkeypatch, capsys, tmp_path, ["check"])
    assert code == 1
    violations_by_layer = {}
    for v in payload["violations"]:
        violations_by_layer.setdefault(v["layer"], []).append(v)

    # "narrow-symbol" had zero violations!
    assert "narrow-symbol" not in violations_by_layer
    assert "contracts" in violations_by_layer
    forbid_v = next(v for v in violations_by_layer["contracts"] if v["rule"] == "layers.forbid")
    assert forbid_v["witness_path"] == [
        "src/pkg/contracts.py::validate",
        "src/pkg/adapter.py::Loader",
        "src/pkg/plugins/sql.py::connect",
    ]
    assert (
        forbid_v["witness"]
        == "src/pkg/contracts.py::validate -> src/pkg/adapter.py::Loader -> src/pkg/plugins/sql.py::connect"
    )
    max_v = next(v for v in violations_by_layer["contracts"] if v["rule"] == "layers.max_files")
    assert max_v["ceiling"] == 2
    assert max_v["measured"] > 2
    assert len(max_v["top_fan_out"]) >= 1


def test_blast_radius_ratchets_overrides_and_deps_cli(tmp_path, monkeypatch, capsys):
    """Blast radius excludes ordinary tests/conftest/tests/__init__, honors overrides, and powers deps --blast-radius."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["src"]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
python_roots = ["src"]

[tool.pytest_telescope.hygiene]
max_blast_radius_files = 1
max_blast_radius_fraction = 0.25

[tool.pytest_telescope.hygiene.blast_radius_overrides]
"src/pkg/__init__.py" = 4
"src/pkg/core.py" = 1.0
"src/pkg/shared_*.py" = { max_files = 3, max_fraction = 0.75 }
""",
    )
    _write(tmp_path, "src/pkg/__init__.py", "")
    _write(tmp_path, "src/pkg/core.py", "CORE = 1\n")
    _write(tmp_path, "src/pkg/shared_util.py", "from pkg.core import CORE\nUTIL = CORE\n")
    _write(tmp_path, "src/pkg/bloated.py", "from pkg.core import CORE\nBLOAT = CORE\n")
    _write(tmp_path, "src/pkg/leaf.py", "LEAF = 9\n")
    _write(tmp_path, "src/pkg/unused.py", "UNUSED = 0\n")

    # tests/__init__.py and tests/conftest.py must NOT be classified as production modules!
    _write(tmp_path, "tests/__init__.py", "")
    _write(tmp_path, "tests/conftest.py", "import pytest\n")
    _write(
        tmp_path,
        "tests/test_1.py",
        "from pkg import shared_util, bloated\ndef test_1():\n    assert shared_util.UTIL == bloated.BLOAT\n",
    )
    _write(
        tmp_path,
        "tests/test_2.py",
        "from pkg import shared_util, bloated\ndef test_2():\n    assert shared_util.UTIL == bloated.BLOAT\n",
    )
    _write(
        tmp_path,
        "tests/test_3.py",
        "from pkg import shared_util\ndef test_3():\n    assert shared_util.UTIL == 1\n",
    )
    _write(
        tmp_path,
        "tests/test_4.py",
        "from pkg import leaf\ndef test_4():\n    assert leaf.LEAF == 9\n",
    )
    # Ordinary opted-out test importing leaf.py must NOT inflate leaf.py's scoped blast radius!
    _write(
        tmp_path,
        "tests/test_ordinary.py",
        """\
import pytest
from pkg import leaf

pytestmark = pytest.mark.telescope(telescoped=False)

def test_ord():
    assert leaf.LEAF == 9
""",
    )

    cache_dir = tmp_path / ".custom-dg-cache"
    code_br, br = _run_cli(
        monkeypatch,
        capsys,
        tmp_path,
        ["deps", "--blast-radius", "--top", "3", "--dep-graph-cache-dir", str(cache_dir)],
    )
    assert code_br == 0
    assert br["mode"] == "deps-blast-radius"
    assert br["scoped_test_file_count"] == 4
    assert br["production_file_count"] == 6
    assert br["top"] == 3
    assert [m["file"] for m in br["modules"]] == [
        "src/pkg/__init__.py",
        "src/pkg/core.py",
        "src/pkg/shared_util.py",
    ]
    assert [m["test_file_count"] for m in br["modules"]] == [4, 3, 3]
    assert [m["test_file_fraction"] for m in br["modules"]] == [1.0, 0.75, 0.75]

    # Second call hits the persisted dependency-graph cache!
    code_br2, br2 = _run_cli(
        monkeypatch,
        capsys,
        tmp_path,
        ["deps", "--blast-radius", "--dep-graph-cache-dir", str(cache_dir)],
    )
    assert code_br2 == 0
    assert br2["cache_hits"] > 0
    assert len(br2["modules"]) == 6
    assert br2["modules"][-1]["file"] == "src/pkg/unused.py"
    assert br2["modules"][-1]["test_file_count"] == 0

    # check fails ONLY on src/pkg/bloated.py (2/4 = 0.5 > ceiling 1 / 0.25); overrides exempt __init__, core, shared_util!
    code_chk, chk = _run_cli(
        monkeypatch,
        capsys,
        tmp_path,
        ["check", "--dep-graph-cache-dir", str(cache_dir)],
    )
    assert code_chk == 1
    assert {v["file"] for v in chk["violations"]} == {"src/pkg/bloated.py"}
    assert {v["rule"] for v in chk["violations"]} == {
        "max_blast_radius_files",
        "max_blast_radius_fraction",
    }
    assert chk["violations"][0]["affected_suites"] == ["default"]
    assert len(chk["violations"][0]["top_incoming_edges"]) >= 2


def test_tightenable_headroom_and_strict_tighten_converges_on_repeating_decimals(
    tmp_path, monkeypatch, capsys
):
    """Tightenable headroom reports slack ceilings and converges cleanly even for 1/3 fractions."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["src"]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
python_roots = ["src"]

[tool.pytest_telescope.hygiene]
max_scc_files = 3
max_scc_defs = 5
max_blast_radius_files = 3
max_blast_radius_fraction = 0.9

[tool.pytest_telescope.hygiene.conftest_max_files]
default = 4

[tool.pytest_telescope.hygiene.blast_radius_overrides]
"src/pkg/__init__.py" = 3

[[tool.pytest_telescope.hygiene.layers]]
name = "leaf"
sources = ["src/pkg/a.py"]
max_files = 5
""",
    )
    _write(tmp_path, "src/pkg/__init__.py", "")
    _write(tmp_path, "src/pkg/a.py", "A = 1\n")
    _write(tmp_path, "src/pkg/b.py", "B = 2\n")
    _write(tmp_path, "src/pkg/c.py", "C = 3\n")
    _write(tmp_path, "tests/conftest.py", "import pytest\n")
    _write(tmp_path, "tests/test_a.py", "from pkg.a import A\ndef test_a():\n    assert A == 1\n")
    _write(tmp_path, "tests/test_b.py", "from pkg.b import B\ndef test_b():\n    assert B == 2\n")
    _write(tmp_path, "tests/test_c.py", "from pkg.c import C\ndef test_c():\n    assert C == 3\n")

    # Non-strict passes (exit 0) and reports headroom across all slack ceilings (including 1/3 fraction!).
    code_ok, res_ok = _run_cli(monkeypatch, capsys, tmp_path, ["check"])
    assert code_ok == 0
    assert res_ok["ok"] is True
    assert len(res_ok["tightenable"]) == 6

    # --strict-tighten fails (exit 1) while headroom exists.
    code_strict, res_strict = _run_cli(monkeypatch, capsys, tmp_path, ["check", "--strict-tighten"])
    assert code_strict == 1
    assert res_strict["ok"] is False

    suggested = {
        (row["rule"], row["target"]): row["suggested"] for row in res_strict["tightenable"]
    }
    assert suggested[("max_scc_files", "*")] == 0
    assert suggested[("max_scc_defs", "*")] == 0
    assert suggested[("conftest_max_files", "default")] == 1
    assert suggested[("layers.max_files", "leaf")] == 1
    assert suggested[("max_blast_radius_files", "*")] == 1
    frac_suggested = suggested[("max_blast_radius_fraction", "*")]
    assert frac_suggested == 0.333334

    # Applying the exact suggested values makes --strict-tighten exit 0 with zero remaining slack!
    _write(
        tmp_path,
        "pyproject.toml",
        f"""\
[tool.pytest.ini_options]
pythonpath = ["src"]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
python_roots = ["src"]

[tool.pytest_telescope.hygiene]
max_scc_files = 0
max_scc_defs = 0
max_blast_radius_files = 1
max_blast_radius_fraction = {frac_suggested}

[tool.pytest_telescope.hygiene.conftest_max_files]
default = 1

[tool.pytest_telescope.hygiene.blast_radius_overrides]
"src/pkg/__init__.py" = 3

[[tool.pytest_telescope.hygiene.layers]]
name = "leaf"
sources = ["src/pkg/a.py"]
max_files = 1
""",
    )
    code_tight, res_tight = _run_cli(monkeypatch, capsys, tmp_path, ["check", "--strict-tighten"])
    assert code_tight == 0
    assert res_tight["ok"] is True
    assert res_tight["tightenable"] == []


def test_zero_scoped_tests_blast_radius_has_zero_denominator_safety(tmp_path):
    """When default_scoped = false and no test opts in, blast radius is 0 / 0.0 without ZeroDivisionError."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest.ini_options]
pythonpath = ["src"]

[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
default_scoped = false
python_roots = ["src"]

[tool.pytest_telescope.hygiene]
max_blast_radius_files = 0
max_blast_radius_fraction = 0.5
""",
    )
    _write(tmp_path, "src/pkg/__init__.py", "")
    _write(tmp_path, "src/pkg/mod.py", "X = 1\n")
    _write(
        tmp_path, "tests/test_ord.py", "from pkg.mod import X\ndef test_ord():\n    assert X == 1\n"
    )

    chk = check_hygiene(tmp_path)
    assert chk["ok"] is True
    assert chk["summary"]["scoped_test_file_count"] == 0
    br = blast_radius(tmp_path)
    assert br["scoped_test_file_count"] == 0
    assert all(m["test_file_fraction"] == 0.0 for m in br["modules"])


@pytest.mark.parametrize(
    "hygiene_toml",
    [
        "hygiene = true\n",
        "[tool.pytest_telescope.hygiene]\nunknown_key = 1\n",
        "[tool.pytest_telescope.hygiene]\nmax_scc_files = -1\n",
        "[tool.pytest_telescope.hygiene]\nmax_scc_files = true\n",
        "[tool.pytest_telescope.hygiene]\nmax_scc_defs = -2\n",
        "[tool.pytest_telescope.hygiene]\nallow_cross_package_scc = 1\n",
        '[tool.pytest_telescope.hygiene]\nforbid_scc_files = ["../escape.py"]\n',
        '[tool.pytest_telescope.hygiene]\nforbid_scc_files = [".git/config"]\n',
        "[tool.pytest_telescope.hygiene.conftest_max_files]\nnonexistent_suite = 3\n",
        "[tool.pytest_telescope.hygiene.conftest_max_files]\ndefault = -1\n",
        "[tool.pytest_telescope.hygiene]\nmax_blast_radius_files = -1\n",
        "[tool.pytest_telescope.hygiene]\nmax_blast_radius_fraction = 0.0\n",
        "[tool.pytest_telescope.hygiene]\nmax_blast_radius_fraction = -0.2\n",
        "[tool.pytest_telescope.hygiene]\nmax_blast_radius_fraction = 1.01\n",
        "[tool.pytest_telescope.hygiene]\nmax_blast_radius_fraction = true\n",
        '[tool.pytest_telescope.hygiene.blast_radius_overrides]\n"src/pkg/a.py" = -1\n',
        '[tool.pytest_telescope.hygiene.blast_radius_overrides]\n"src/pkg/a.py" = 0.0\n',
        '[tool.pytest_telescope.hygiene.blast_radius_overrides]\n"src/pkg/a.py" = 1.5\n',
        '[tool.pytest_telescope.hygiene.blast_radius_overrides]\n"src/pkg/a.py" = {}\n',
        '[tool.pytest_telescope.hygiene.blast_radius_overrides]\n"src/pkg/a.py" = { bad = 1 }\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = ""\nsources = ["src/pkg/a.py"]\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "core"\nsources = []\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "dup"\nsources = ["src/pkg/a.py"]\n'
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "dup"\nsources = ["src/pkg/a.py"]\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "bad1"\nsources = ["src/pkg/a.py::"]\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "bad2"\nsources = ["::fn"]\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "bad3"\nsources = ["src/pkg/a.txt::fn"]\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "bad4"\nsources = ["src/pkg/a.py::123bad"]\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "bad5"\nsources = ["src/pkg/*.py::fn"]\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "bad6"\nsources = ["src/pkg/a.py"]\nmax_files = -1\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "bad7"\nsources = ["src/pkg/missing.py"]\n',
        '[[tool.pytest_telescope.hygiene.layers]]\nname = "bad8"\nsources = ["src/pkg/a.py::missing_sym"]\n',
    ],
)
def test_strict_config_validation_exits_four(tmp_path, monkeypatch, capsys, hygiene_toml):
    """Malformed [tool.pytest_telescope.hygiene] declarations fail strictly with exit code 4."""
    _write(
        tmp_path,
        "pyproject.toml",
        f"""\
[tool.pytest.ini_options]
pythonpath = ["src"]

[tool.pytest_telescope]
test_roots = ["tests"]

{hygiene_toml}
""",
    )
    _write(tmp_path, "src/pkg/__init__.py", "")
    _write(tmp_path, "src/pkg/a.py", "def fn():\n    return 1\n")
    _write(tmp_path, "tests/test_a.py", "def test_a():\n    assert True\n")

    code, payload = _run_cli(monkeypatch, capsys, tmp_path, ["check"])
    assert code == 4
    assert payload["kind"] == "refusal"
    assert payload["status"] == "declaration_error"


def test_cli_flag_and_disabled_dep_graph_refusals_exit_four(tmp_path, monkeypatch, capsys):
    """Invalid deps --blast-radius / --top combinations and disabled dependency_graph exit 4."""
    _write(
        tmp_path,
        "pyproject.toml",
        """\
[tool.pytest_telescope]
test_roots = ["tests"]
""",
    )
    _write(tmp_path, "tests/test_a.py", "def test_a():\n    assert True\n")

    for bad_argv in (
        ["deps", "--top", "5"],
        ["deps", "--blast-radius", "--top", "0"],
        ["deps", "--blast-radius", "tests/test_a.py"],
    ):
        code, payload = _run_cli(monkeypatch, capsys, tmp_path, bad_argv)
        assert code == 4
        assert payload["status"] == "declaration_error"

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
    for disabled_argv in (["check"], ["deps", "--blast-radius"]):
        code, payload = _run_cli(monkeypatch, capsys, tmp_path, disabled_argv)
        assert code == 4
        assert payload["status"] == "declaration_error"
    with pytest.raises(DeclarationError):
        model.load(tmp_path / "nonexistent")


def test_report_scenarios_match_published_numbers(tmp_path):
    """Verify every numeric figure, sum, headroom value, and witness path in docs/dependency-hygiene.md."""
    # 1. Smallest 2-module, 2-test derivation cases (DAG vs mutual SCC vs definition-level DAG).
    for case_name, m1_src, m2_src, expected_b, expected_sccs in (
        (
            "dag",
            "def f():\n    return 1\n",
            "def g():\n    return 2\n",
            {"m1.py": 1, "m2.py": 1},
            0,
        ),
        (
            "scc",
            "def f():\n    from m2 import g\n    return g()\n",
            "def g():\n    from m1 import f\n    return f()\n",
            {"m1.py": 2, "m2.py": 2},
            1,
        ),
        (
            "def_dag",
            "def f():\n    from m2 import leaf\n    return leaf()\n",
            "def leaf():\n    return 1\ndef extra():\n    from m1 import f\n    return f()\n",
            {"m1.py": 1, "m2.py": 2},
            0,
        ),
    ):
        sub = tmp_path / f"small_{case_name}"
        _write(
            sub,
            "pyproject.toml",
            '[tool.pytest.ini_options]\npythonpath = ["src"]\n'
            '[tool.pytest_telescope]\ntest_roots = ["tests"]\n'
            '[tool.pytest_telescope.dependency_graph]\npython_roots = ["src"]\n',
        )
        _write(sub, "src/m1.py", m1_src)
        _write(sub, "src/m2.py", m2_src)
        _write(sub, "tests/test_1.py", "from m1 import f\ndef test_1():\n    assert f()\n")
        target_sym = "leaf" if case_name == "def_dag" else "g"
        _write(
            sub,
            "tests/test_2.py",
            f"from m2 import {target_sym}\ndef test_2():\n    assert {target_sym}()\n",
        )
        chk_s = check_hygiene(sub)
        br_s = blast_radius(sub)
        assert chk_s["summary"]["multi_file_scc_count"] == expected_sccs
        actual_b = {Path(m["file"]).name: m["test_file_count"] for m in br_s["modules"]}
        assert actual_b == expected_b

    # 2. 10-module, 8-test, 3-suite reference project across all report scenarios.
    def populate_reference_repo(root: Path, hygiene_toml: str = "") -> None:
        _write(
            root,
            "pyproject.toml",
            f"""\
[tool.pytest.ini_options]
pythonpath = ["src"]

[tool.pytest_telescope.suites.billing]
root = "."
config = "pyproject.toml"
test_roots = ["tests/billing"]

[tool.pytest_telescope.suites.orders]
root = "."
config = "pyproject.toml"
test_roots = ["tests/orders"]

[tool.pytest_telescope.suites.reporting]
root = "."
config = "pyproject.toml"
test_roots = ["tests/reporting"]

[tool.pytest_telescope.dependency_graph]
python_roots = ["src"]
{hygiene_toml}
""",
        )
        _write(root, "src/core/__init__.py", "")
        _write(
            root,
            "src/core/types.py",
            "from dataclasses import dataclass\n@dataclass(frozen=True)\nclass Money:\n    cents: int\n",
        )
        _write(root, "src/billing/__init__.py", "")
        _write(
            root,
            "src/billing/tax.py",
            "from core.types import Money\ndef add_tax(m: Money) -> Money:\n    return Money(int(m.cents * 1.1))\n",
        )
        _write(
            root,
            "src/billing/invoice.py",
            "from core.types import Money\nfrom billing.tax import add_tax\ndef issue(cents: int) -> Money:\n    return add_tax(Money(cents))\n",
        )
        _write(root, "src/orders/__init__.py", "")
        _write(
            root,
            "src/orders/cart.py",
            "from core.types import Money\ndef total(items: list[int]) -> Money:\n    return Money(sum(items))\n",
        )
        _write(
            root,
            "src/orders/ledger.py",
            "from core.types import Money\ndef record(m: Money) -> int:\n    return m.cents\n",
        )
        _write(root, "src/reporting/__init__.py", "")
        _write(
            root,
            "src/reporting/summary.py",
            "from core.types import Money\ndef render(m: Money) -> str:\n    return f'${m.cents / 100:.2f}'\n",
        )
        _write(
            root,
            "tests/billing/conftest.py",
            "import pytest\nfrom core.types import Money\n@pytest.fixture\ndef zero_money():\n    return Money(0)\n",
        )
        _write(
            root,
            "tests/orders/conftest.py",
            "import pytest\n@pytest.fixture\ndef sample_items():\n    return [100, 250]\n",
        )
        _write(
            root,
            "tests/reporting/conftest.py",
            "import pytest\n@pytest.fixture\ndef currency():\n    return 'USD'\n",
        )
        _write(
            root,
            "tests/billing/test_tax.py",
            "from billing.tax import add_tax\nfrom core.types import Money\ndef test_tax():\n    assert add_tax(Money(100)).cents == 110\n",
        )
        _write(
            root,
            "tests/billing/test_invoice.py",
            "from billing.invoice import issue\ndef test_issue():\n    assert issue(100).cents == 110\n",
        )
        _write(
            root,
            "tests/billing/test_zero.py",
            "def test_zero(zero_money):\n    assert zero_money.cents == 0\n",
        )
        _write(
            root,
            "tests/orders/test_cart.py",
            "from orders.cart import total\ndef test_total(sample_items):\n    assert total(sample_items).cents == 350\n",
        )
        _write(
            root,
            "tests/orders/test_empty_cart.py",
            "from orders.cart import total\ndef test_empty():\n    assert total([]).cents == 0\n",
        )
        _write(
            root,
            "tests/orders/test_ledger.py",
            "from orders.ledger import record\nfrom core.types import Money\ndef test_record():\n    assert record(Money(50)) == 50\n",
        )
        _write(
            root,
            "tests/reporting/test_summary.py",
            "from reporting.summary import render\nfrom core.types import Money\ndef test_render(currency):\n    assert render(Money(250)) == '$2.50'\n",
        )
        _write(
            root,
            "tests/reporting/test_large.py",
            "from reporting.summary import render\nfrom core.types import Money\ndef test_large():\n    assert render(Money(10000)) == '$100.00'\n",
        )

    strict_hygiene = """\
[tool.pytest_telescope.hygiene]
max_scc_files = 0
max_scc_defs = 0
allow_cross_package_scc = false
forbid_scc_files = ["src/core/**"]
max_blast_radius_files = 3
max_blast_radius_fraction = 0.375

[tool.pytest_telescope.hygiene.conftest_max_files]
"*" = 3

[tool.pytest_telescope.hygiene.blast_radius_overrides]
"src/core/__init__.py" = 8
"src/core/types.py" = 8

[[tool.pytest_telescope.hygiene.layers]]
name = "core"
sources = ["src/core"]
max_files = 2
forbid = ["src/billing", "src/orders", "src/reporting"]
"""

    # Scenario A: Healthy baseline
    healthy = tmp_path / "ref_healthy"
    populate_reference_repo(healthy, strict_hygiene)
    chk_h = check_hygiene(healthy, strict_tighten=True)
    br_h = blast_radius(healthy, top=20)
    assert chk_h["ok"] is True
    assert chk_h["summary"]["rules_checked"] == 13
    assert chk_h["summary"]["production_file_count"] == 10
    assert chk_h["summary"]["scoped_test_file_count"] == 8
    assert sum(m["test_file_count"] for m in br_h["modules"]) == 31
    assert (
        sum(m["test_file_count"] for m in br_h["modules"] if not m["file"].startswith("src/core/"))
        == 15
    )

    # Scenario B: Sudden degradation
    degraded = tmp_path / "ref_degraded"
    populate_reference_repo(degraded, strict_hygiene)
    _write(
        degraded,
        "src/billing/invoice.py",
        "from core.types import Money\nfrom billing.tax import add_tax\nfrom orders.ledger import record\n"
        "def issue(cents: int) -> Money:\n    m = add_tax(Money(cents))\n    record(m)\n    return m\n",
    )
    _write(
        degraded,
        "src/orders/ledger.py",
        "from core.types import Money\ndef record(m: Money) -> int:\n    from billing.invoice import issue\n"
        "    if m.cents < 0:\n        return issue(0).cents\n    return m.cents\n",
    )
    _write(
        degraded,
        "src/core/types.py",
        "from dataclasses import dataclass\n@dataclass(frozen=True)\nclass Money:\n    cents: int\n"
        "    def pretty(self) -> str:\n        from reporting.summary import render\n        return render(self)\n",
    )
    chk_d = check_hygiene(degraded)
    br_d = blast_radius(degraded, top=20)
    assert chk_d["ok"] is False
    assert chk_d["summary"]["multi_file_scc_count"] == 2
    assert chk_d["summary"]["max_scc_files"] == 2
    assert chk_d["summary"]["max_scc_defs"] == 4
    assert chk_d["summary"]["cross_package_scc_count"] == 2
    assert chk_d["summary"]["violation_count"] == 16
    assert sum(m["test_file_count"] for m in br_d["modules"]) == 48

    # Scenario C: Bloated conftest.py (sum B = 43) and eager core/__init__.py barrel (sum B = 80)
    bloated_cf = tmp_path / "ref_bloated_cf"
    populate_reference_repo(bloated_cf, strict_hygiene)
    _write(
        bloated_cf,
        "tests/reporting/conftest.py",
        "import pytest\nimport billing.invoice\nimport orders.cart\nimport orders.ledger\n"
        "@pytest.fixture\ndef currency():\n    return 'USD'\n",
    )
    chk_cf = check_hygiene(bloated_cf)
    br_cf = blast_radius(bloated_cf, top=20)
    assert chk_cf["ok"] is False
    assert sum(m["test_file_count"] for m in br_cf["modules"]) == 43
    cf_viol = next(v for v in chk_cf["violations"] if v["rule"] == "conftest_max_files")
    assert cf_viol["measured"] == 9
    assert cf_viol["top_fan_out"][0] == {
        "source": "tests/reporting/conftest.py::<module>",
        "target": "src/billing/invoice.py::<module>",
        "reachable_files": 5,
    }

    barrel = tmp_path / "ref_barrel"
    populate_reference_repo(barrel)
    _write(
        barrel,
        "src/core/__init__.py",
        "from billing.invoice import issue\nfrom orders.cart import total\n"
        "from orders.ledger import record\nfrom reporting.summary import render\n",
    )
    br_barrel = blast_radius(barrel, top=20)
    assert sum(m["test_file_count"] for m in br_barrel["modules"]) == 80
    assert all(m["test_file_count"] == 8 for m in br_barrel["modules"])

    # Scenario D: Recovery slack + tightenable headroom
    slack = tmp_path / "ref_slack"
    populate_reference_repo(
        slack,
        """\
[tool.pytest_telescope.hygiene]
max_scc_files = 2
max_scc_defs = 4
max_blast_radius_files = 5
max_blast_radius_fraction = 0.625

[tool.pytest_telescope.hygiene.conftest_max_files]
"*" = 6

[tool.pytest_telescope.hygiene.blast_radius_overrides]
"src/core/__init__.py" = 8
"src/core/types.py" = 8

[[tool.pytest_telescope.hygiene.layers]]
name = "core"
sources = ["src/core"]
max_files = 4
forbid = ["src/billing", "src/orders", "src/reporting"]
""",
    )
    chk_slack = check_hygiene(slack, strict_tighten=False)
    assert chk_slack["ok"] is True
    assert len(chk_slack["tightenable"]) == 6
    assert check_hygiene(slack, strict_tighten=True)["ok"] is False

    # Scenario E: Intra-file mutual recursion ("when NOT to split")
    intra = tmp_path / "ref_intra"
    populate_reference_repo(intra, strict_hygiene)
    _write(
        intra,
        "src/orders/expr.py",
        "def parse_expr(tokens: list[str]) -> int:\n    return parse_term(tokens)\n"
        "def parse_term(tokens: list[str]) -> int:\n"
        "    return parse_expr(tokens[1:-1]) if tokens and tokens[0] == '(' else 0\n",
    )
    chk_intra = check_hygiene(intra, strict_tighten=True)
    assert chk_intra["ok"] is True
    assert chk_intra["summary"]["multi_file_scc_count"] == 0
