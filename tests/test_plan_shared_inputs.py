"""The static plan stores each set of inputs that several test files share once."""

import json
import os
import random
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from pytest_telescope import controller, model, plan
from pytest_telescope.model import InfrastructureError
from pytest_telescope.plan import make_plan, resolved_inputs, share_inputs

CONFIG = """\
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]
"""


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _layered_project(root: Path) -> None:
    """Conftest chains, packages, a helper test module, a glob edge and an override input."""
    _write(
        root,
        "pyproject.toml",
        CONFIG
        + """
[tool.pytest_telescope.dependency_graph.edges]
"pkg/render.py::<module>" = ["data/templates/*.html"]

[tool.pytest_telescope.dependency_graph.overrides."tests/integration/test_flow.py"]
inputs = ["data/flow.json"]
""",
    )
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/util.py", "def double(x):\n    return x * 2\n")
    _write(
        root, "pkg/core.py", "from pkg.util import double\n\n\ndef run():\n    return double(2)\n"
    )
    _write(root, "pkg/render.py", "def render():\n    return 'ok'\n")
    _write(root, "conftest.py", "")
    _write(
        root,
        "tests/conftest.py",
        "import pytest\n\n\n@pytest.fixture\ndef shared():\n    return 1\n",
    )
    _write(
        root,
        "tests/unit/conftest.py",
        "import pytest\nfrom pkg.util import double\n\n\n@pytest.fixture\n"
        "def unit_value():\n    return double(1)\n",
    )
    _write(
        root,
        "tests/unit/test_core.py",
        "from pkg.core import run\n\n\ndef test_run(shared):\n    assert run() == 4\n",
    )
    _write(
        root,
        "tests/unit/test_util.py",
        "from pkg.util import double\n\n\ndef test_double(unit_value):\n"
        "    assert double(1) == unit_value\n",
    )
    _write(root, "tests/helpers.py", "HELP = 1\n")
    _write(
        root,
        "tests/integration/test_flow.py",
        "from pkg.core import run\nfrom pkg.render import render\nfrom tests.helpers import HELP\n\n\n"
        "def test_flow():\n    assert run() and render() and HELP\n",
    )
    _write(root, "data/templates/a.html", "<p>a</p>\n")
    _write(root, "data/templates/b.html", "<p>b</p>\n")
    _write(root, "data/flow.json", "{}\n")


# What the plan listed for each test file of the layered project before shared sets existed.
LAYERED_INPUTS = {
    "tests/integration/test_flow.py": [
        "conftest.py",
        "data/flow.json",
        "data/templates/a.html",
        "data/templates/b.html",
        "pkg/__init__.py",
        "pkg/core.py",
        "pkg/render.py",
        "pkg/util.py",
        "tests/conftest.py",
        "tests/helpers.py",
        "tests/integration/test_flow.py",
    ],
    "tests/unit/test_core.py": [
        "conftest.py",
        "pkg/__init__.py",
        "pkg/core.py",
        "pkg/util.py",
        "tests/conftest.py",
        "tests/unit/conftest.py",
        "tests/unit/test_core.py",
    ],
    "tests/unit/test_util.py": [
        "conftest.py",
        "pkg/__init__.py",
        "pkg/util.py",
        "tests/conftest.py",
        "tests/unit/conftest.py",
        "tests/unit/test_util.py",
    ],
}


def _grouped_project(root: Path, *, groups: int, tests: int, shared: int) -> None:
    """Test modules in groups; the modules of a group all import the same `shared` modules."""
    _write(root, "pyproject.toml", CONFIG)
    for group in range(groups):
        package = f"lib_{group}"
        _write(root, f"{package}/__init__.py", "")
        for number in range(shared):
            _write(root, f"{package}/module_{number:03d}.py", f"VALUE = {number}\n")
        imports = "".join(f"import {package}.module_{number:03d}\n" for number in range(shared))
        _write(root, f"{package}/core.py", imports + "\n\ndef run():\n    return 1\n")
        for test in range(tests):
            _write(
                root,
                f"tests/test_{group}_{test:03d}.py",
                f"from {package}.core import run\n\n\ndef test_run():\n    assert run() == 1\n",
            )


def _private_project(root: Path, *, tests: int) -> None:
    """Test modules that each import one module of their own and share nothing else."""
    _write(root, "pyproject.toml", CONFIG)
    _write(root, "pkg/__init__.py", "")
    for number in range(tests):
        _write(root, f"pkg/private_{number:03d}.py", f"VALUE = {number}\n")
        _write(
            root,
            f"tests/test_{number:03d}.py",
            f"from pkg.private_{number:03d} import VALUE\n\n\ndef test_value():\n"
            f"    assert VALUE == {number}\n",
        )


def _previous_representation(root: Path, cache: Path) -> dict[str, list[str]]:
    """Each test file's complete sorted input list, as the plan repeated it for every file."""
    manifest = model.load(root, cache_dir=cache)
    try:
        return {
            name: list(manifest.dep_graph.resolve_file_union(name)[0].inputs)
            for name in manifest.inventory
        }
    finally:
        manifest.dep_graph.close_readers()


def _resolved(preview: dict) -> dict[str, list[str]]:
    return {name: resolved_inputs(preview, name) for name in preview["inventory"]}


def _rendered_bytes(preview: dict) -> int:
    return len(json.dumps(preview, sort_keys=True, indent=2).encode())


def _graph_bytes(form: dict) -> int:
    """The size of a dependency graph's input fields as the plan prints them."""
    return _rendered_bytes({"dependency_graph": form})


def test_every_file_resolves_to_the_inputs_the_plan_listed_before(tmp_path):
    root = tmp_path / "project"
    _layered_project(root)
    preview = make_plan(root, cache_dir=tmp_path / "plan-cache")
    assert _resolved(preview) == LAYERED_INPUTS
    assert _resolved(preview) == _previous_representation(root, tmp_path / "load-cache")
    assert "files" not in preview["dependency_graph"]


def test_shared_sets_resolve_to_the_inputs_the_plan_listed_before(tmp_path):
    root = tmp_path / "project"
    _grouped_project(root, groups=3, tests=8, shared=40)
    preview = make_plan(root, cache_dir=tmp_path / "plan-cache")
    graph = preview["dependency_graph"]
    assert len(graph["shared_inputs"]) == 3
    assert all(graph["file_inputs"][name] for name in preview["inventory"])
    assert set(graph["file_shared"]) == set(preview["inventory"])
    assert _resolved(preview) == _previous_representation(root, tmp_path / "load-cache")


def test_a_small_plan_lists_each_files_inputs_directly(tmp_path):
    root = tmp_path / "project"
    _layered_project(root)
    graph = make_plan(root, cache_dir=tmp_path / "cache")["dependency_graph"]
    assert graph["file_inputs"] == LAYERED_INPUTS
    assert "file_shared" not in graph
    assert "shared_inputs" not in graph


def test_a_plan_that_shares_nothing_renders_as_before_with_the_field_renamed(tmp_path):
    root = tmp_path / "project"
    _private_project(root, tests=30)
    graph = make_plan(root, cache_dir=tmp_path / "plan-cache")["dependency_graph"]
    previous = _previous_representation(root, tmp_path / "load-cache")
    assert len(previous) == 30
    assert set(graph) == {
        "enabled",
        "default_scoped",
        "python_roots",
        "include_conftest",
        "cache",
        "file_inputs",
    }
    assert graph["file_inputs"] == previous
    before = {key: value for key, value in graph.items() if key != "file_inputs"}
    before["files"] = previous
    printed = json.dumps(graph, sort_keys=True, indent=2)
    assert printed == json.dumps(before, sort_keys=True, indent=2).replace(
        '"files": {', '"file_inputs": {', 1
    )
    assert len(printed) - len(json.dumps(before, sort_keys=True, indent=2)) == len(
        "file_inputs"
    ) - len("files")


def test_plan_grows_by_a_reference_per_file_not_by_the_closure(tmp_path):
    sizes = {}
    for count in (10, 40):
        root = tmp_path / f"project-{count}"
        _grouped_project(root, groups=1, tests=count, shared=400)
        preview = make_plan(root, cache_dir=tmp_path / f"cache-{count}")
        sizes[count] = _rendered_bytes(preview)
    closure = resolved_inputs(preview, "tests/test_0_000.py")
    assert len(closure) > 400
    closure_bytes = len(json.dumps(closure, indent=2).encode())
    per_file = (sizes[40] - sizes[10]) / 30
    # Repeating the closure would add closure_bytes for every file.
    assert per_file < closure_bytes / 10


def test_each_shared_set_is_stored_once_under_an_id_derived_from_its_contents(tmp_path):
    root = tmp_path / "project"
    _grouped_project(root, groups=2, tests=3, shared=60)
    first = make_plan(root, cache_dir=tmp_path / "cache-first")["dependency_graph"]
    assert len(first["shared_inputs"]) == 2
    assert json.dumps(first).count('"lib_0/module_007.py"') == 1

    # The same checkout at another location has the same plan.
    copy = tmp_path / "copy"
    _grouped_project(copy, groups=2, tests=3, shared=60)
    assert make_plan(copy, cache_dir=tmp_path / "cache-copy")["dependency_graph"] == first

    # Another test file that reads a group's modules names the set that group already has.
    _write(
        root,
        "tests/test_0_003.py",
        "from lib_0.core import run\n\n\ndef test_run():\n    assert run() == 1\n",
    )
    second = make_plan(root, cache_dir=tmp_path / "cache-second")["dependency_graph"]
    assert set(second["shared_inputs"]) == set(first["shared_inputs"])
    assert (
        second["file_shared"]["tests/test_0_003.py"] == first["file_shared"]["tests/test_0_000.py"]
    )


def test_shared_inputs_resolve_exactly_for_arbitrary_overlaps():
    rng = random.Random(195)
    # Closures overlap as import closures do: shared packages, partly shared packages and
    # a few single modules, with every file also reading itself.
    packages = [
        [f"lib_{p}/module_{n:03d}.py" for n in range(rng.randint(20, 60))] for p in range(6)
    ]
    packages[1] += packages[0][:10]
    singles = [f"extra/helper_{n:03d}.py" for n in range(40)]
    stored = 0
    for _ in range(40):
        inputs = {}
        for number in range(rng.randint(2, 14)):
            name = f"tests/test_{number:02d}.py"
            chosen = [path for p in rng.sample(range(6), rng.randint(1, 3)) for path in packages[p]]
            extras = rng.sample(singles, rng.randint(0, 5))
            inputs[name] = sorted({name, *chosen, *extras})
        shared = share_inputs(inputs)
        planned = {"dependency_graph": shared}
        assert {name: resolved_inputs(planned, name) for name in inputs} == inputs
        assert share_inputs(dict(reversed(inputs.items()))) == shared
        sets = shared.get("shared_inputs", {})
        named = shared.get("file_shared", {})
        assert all(named.values()), "a file that names no set has no entry"
        references = Counter(key for keys in named.values() for key in keys)
        stored += len(sets)
        assert set(references) == set(sets)
        assert all(count >= 2 for count in references.values())
        for name in inputs:
            listed = [
                *shared["file_inputs"][name],
                *(path for key in named.get(name, ()) for path in sets[key]),
            ]
            assert len(listed) == len(set(listed)) == len(inputs[name])
        assert _graph_bytes(shared) <= _graph_bytes({"file_inputs": inputs}), (
            "sharing never makes the plan longer"
        )
    assert stored > 40, "the overlaps are large enough for sets to be shared"


def _records(root: Path) -> set[str]:
    return {path.name for path in (root / ".pytest-telescope/cache").glob("*.json")}


def test_cache_identity_follows_the_inputs_the_plan_lists(machines):
    root = machines("project", count=2)
    _write(root, "helper.py", "VALUE = 1\n")
    _write(root, "unused.py", "VALUE = 2\n")
    with (root / "test_0.py").open("a", encoding="utf-8") as stream:
        stream.write("import helper\n")
    helper_case = model.fingerprint(["default", "test_0.py::test_case"])

    preview = make_plan(root)
    assert resolved_inputs(preview, "test_0.py") == ["helper.py", "test_0.py"]
    assert resolved_inputs(preview, "test_1.py") == ["test_1.py"]

    assert controller.run(root)["counts"]["executed"] == 2
    records = _records(root)
    make_plan(root)
    assert _records(root) == records, "planning adds and changes no record"
    counts = controller.run(root)["counts"]
    assert (counts["executed"], counts["reused"]) == (0, 2)

    _write(root, "unused.py", "VALUE = 3\n")
    assert controller.run(root)["counts"]["reused"] == 2, (
        "a file the plan omits changes no identity"
    )
    assert _records(root) == records

    machines.executed.clear()
    _write(root, "helper.py", "VALUE = 4\n")
    changed = controller.run(root)["counts"]
    assert (changed["executed"], changed["reused"]) == (1, 1)
    assert machines.executed == [helper_case], "only the file that reads the changed input reruns"


def test_two_shared_sets_with_one_id_are_refused(tmp_path, monkeypatch):
    root = tmp_path / "project"
    _grouped_project(root, groups=2, tests=3, shared=60)
    monkeypatch.setattr(plan, "fingerprint", lambda value: "0" * 64)
    with pytest.raises(InfrastructureError, match="same id"):
        make_plan(root, cache_dir=tmp_path / "cache")


def test_two_shared_sets_with_one_id_fail_the_cli_plan_as_an_infrastructure_error(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "project"
    _grouped_project(root, groups=2, tests=3, shared=60)
    monkeypatch.setattr(plan, "fingerprint", lambda value: "0" * 64)
    monkeypatch.chdir(root)
    assert controller.main(["plan"]) == 3
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "infrastructure_error"
    assert "same id" in output["error"]


def test_two_shared_sets_with_one_id_fail_the_plugin_plan_as_an_infrastructure_error(tmp_path):
    root = tmp_path / "project"
    _grouped_project(root, groups=2, tests=3, shared=60)
    # A fresh interpreter that gives every shared set one id, then runs `pytest --telescope-plan`.
    code = (
        "import sys\n"
        "import pytest\n"
        "from pytest_telescope import plan\n"
        "plan.fingerprint = lambda value: '0' * 64\n"
        "sys.exit(pytest.main(['-q', '--telescope-plan']))\n"
    )
    environment = {
        "PATH": os.defpath,
        "HOME": str(root),
        "TMPDIR": str(root),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code],
        cwd=root,
        env=environment,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "same id" in result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(("readers", "modules"), [(3, 40), (20, 30), (400, 8)])
def test_the_saving_the_plan_counts_is_the_saving_it_prints(readers, modules):
    names = [f"tests/test_{number:04d}.py" for number in range(readers)]
    common = [f"lib/module_{number:03d}.py" for number in range(modules)]
    inputs = {name: sorted([name, *common]) for name in names}
    shared = share_inputs(inputs)
    assert list(shared["shared_inputs"].values()) == [common]
    counted = plan.saving(common, readers, sum(len(name) + plan.LIST_OVERHEAD for name in names))
    printed = _graph_bytes({"file_inputs": inputs}) - _graph_bytes(shared)
    # The counted saving omits only the two mappings the plan adds (58 characters) and the
    # comma that each list does not print after its last item.
    assert counted - 60 <= printed <= counted + readers + 10


def test_a_set_that_would_make_the_plan_longer_is_not_shared():
    # Every test file reads one short helper. Naming it in each file adds an entry per file to
    # `file_shared` that costs more than the helper's path costs to repeat.
    helper = "tests/helpers/common_utils.py"
    inputs = {
        f"tests/test_{number:04d}.py": [helper, f"tests/test_{number:04d}.py"]
        for number in range(400)
    }
    inputs = {name: sorted(paths) for name, paths in inputs.items()}
    assert share_inputs(inputs) == {"file_inputs": inputs}

    key = "0123456789abcdef"
    forced = {
        "file_inputs": {name: [name] for name in inputs},
        "file_shared": {name: [key] for name in inputs},
        "shared_inputs": {key: [helper]},
    }
    assert _graph_bytes(forced) > _graph_bytes({"file_inputs": inputs})


def test_resolving_an_unlisted_file_or_a_missing_set_is_an_error(tmp_path):
    root = tmp_path / "project"
    _grouped_project(root, groups=1, tests=3, shared=60)
    preview = make_plan(root, cache_dir=tmp_path / "cache")
    with pytest.raises(KeyError):
        resolved_inputs(preview, "tests/test_absent.py")
    graph = preview["dependency_graph"]
    graph["shared_inputs"].clear()
    with pytest.raises(KeyError):
        resolved_inputs(preview, "tests/test_0_000.py")
    graph_off = tmp_path / "off"
    _write(
        graph_off, "pyproject.toml", "[tool.pytest_telescope.dependency_graph]\nenabled = false\n"
    )
    _write(graph_off, "test_a.py", "def test_a(): pass\n")
    with pytest.raises(KeyError):
        resolved_inputs(make_plan(graph_off), "test_a.py")
