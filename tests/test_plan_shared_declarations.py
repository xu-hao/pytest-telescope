"""The static plan stores each set of declared inputs that several declarations share once."""

import hashlib
import json
import os
import random
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from pytest_telescope import controller, model, plan
from pytest_telescope.markers import discover
from pytest_telescope.model import InfrastructureError, fingerprint
from pytest_telescope.plan import (
    make_plan,
    resolved_declaration_inputs,
    resolved_inputs,
    share_declaration_inputs,
)
from pytest_telescope.result import owner_identity

CONFIG_GRAPH_OFF = """\
[tool.pytest_telescope]
test_roots = ["tests"]

[tool.pytest_telescope.dependency_graph]
enabled = false
"""

CONFIG_GRAPH_ON = """\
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


def _bundle_project(
    root: Path,
    *,
    groups: int,
    declarations_per_group: int,
    shared_files: int,
    with_private: bool = False,
    dep_graph: bool = False,
    include_extra_rows: bool = False,
) -> None:
    """Test declarations grouped around shared data bundles, with optional private inputs."""
    lines = [CONFIG_GRAPH_ON if dep_graph else CONFIG_GRAPH_OFF]
    for group in range(groups):
        for number in range(shared_files):
            _write(root, f"data/group_{group}/item_{number:03d}.json", f"{number}\n")
        lines.append(f"[tool.pytest_telescope.bundles.group_{group}]")
        lines.append(f'inputs = ["data/group_{group}"]')
    if include_extra_rows:
        _write(root, "data/solo.json", "solo\n")
    _write(root, "pyproject.toml", "\n".join(lines) + "\n")

    for group in range(groups):
        body = ["import pytest\n\n"]
        for index in range(declarations_per_group):
            if with_private:
                priv = f"data/private/g{group}_{index:03d}.json"
                _write(root, priv, f"{group}:{index}\n")
                marker = f'@pytest.mark.telescope(bundles=["group_{group}"], inputs=["{priv}"])'
            else:
                marker = f'@pytest.mark.telescope(bundles=["group_{group}"])'
            body.append(f"{marker}\ndef test_{group}_{index:03d}():\n    assert True\n\n")
        _write(root, f"tests/test_group_{group}.py", "".join(body))

    if include_extra_rows:
        _write(
            root,
            "tests/test_extra.py",
            "import pytest\n\n"
            '@pytest.mark.telescope(inputs=["data/solo.json"])\n'
            "def test_solo():\n    assert True\n\n"
            "@pytest.mark.telescope(inputs=[])\n"
            "def test_empty():\n    assert True\n\n"
            "@pytest.mark.telescope(telescoped=False)\n"
            "def test_ordinary():\n    assert True\n",
        )


def _private_declarations_project(root: Path, *, count: int) -> None:
    """Declarations that each name one private file of their own and share nothing."""
    _write(root, "pyproject.toml", CONFIG_GRAPH_OFF)
    body = ["import pytest\n\n"]
    for number in range(count):
        _write(root, f"data/private_{number:03d}.json", f"{number}\n")
        body.append(
            f'@pytest.mark.telescope(inputs=["data/private_{number:03d}.json"])\n'
            f"def test_{number:03d}():\n    assert True\n\n"
        )
    _write(root, "tests/test_private.py", "".join(body))


def _previous_declaration_inputs(root: Path, cache: Path) -> list[list[str]]:
    """Each declaration's complete sorted input list, as the plan repeated it before."""
    manifest = model.load(root, cache_dir=cache)
    try:
        return [list(manifest.declarations[row["id"]].inputs) for row in manifest.registry]
    finally:
        if manifest.dep_graph is not None:
            manifest.dep_graph.close_readers()


def _resolved(preview: dict) -> list[list[str]]:
    return [resolved_declaration_inputs(preview, row) for row in preview["declarations"]]


def _rendered_bytes(payload: dict) -> int:
    return len(json.dumps(payload, sort_keys=True, indent=2).encode())


def test_every_declaration_resolves_to_the_inputs_the_plan_listed_before(tmp_path):
    root = tmp_path / "project"
    _bundle_project(
        root,
        groups=2,
        declarations_per_group=2,
        shared_files=3,
        with_private=True,
        include_extra_rows=True,
    )
    preview = make_plan(root, cache_dir=tmp_path / "plan-cache")
    expected = _previous_declaration_inputs(root, tmp_path / "load-cache")
    assert len(preview["declarations"]) == len(expected) == 7
    assert _resolved(preview) == expected
    assert all("inputs" not in row for row in preview["declarations"])
    assert all("shared" not in row for row in preview["declarations"])
    assert "declaration_shared_inputs" not in preview


@pytest.mark.parametrize("dep_graph", [False, True])
def test_shared_declaration_sets_resolve_to_the_inputs_the_plan_listed_before(tmp_path, dep_graph):
    root = tmp_path / "project"
    _bundle_project(
        root,
        groups=3,
        declarations_per_group=6,
        shared_files=40,
        with_private=True,
        dep_graph=dep_graph,
        include_extra_rows=True,
    )
    preview = make_plan(root, cache_dir=tmp_path / "plan-cache")
    expected = _previous_declaration_inputs(root, tmp_path / "load-cache")
    assert len(preview["declaration_shared_inputs"]) == 3
    assert _resolved(preview) == expected
    # Extra rows (solo, empty, ordinary) share nothing and omit `shared`.
    extra_rows = [row for row in preview["declarations"] if row["file"] == "tests/test_extra.py"]
    assert len(extra_rows) == 3
    assert all("shared" not in row for row in extra_rows)
    # Grouped rows keep only their own private input and reference one shared set.
    grouped_rows = [row for row in preview["declarations"] if row["file"] != "tests/test_extra.py"]
    assert len(grouped_rows) == 18
    assert all(len(row["own_inputs"]) == 1 for row in grouped_rows)
    assert all(len(row["shared"]) == 1 for row in grouped_rows)


def test_a_plan_that_shares_no_declarations_renders_as_before_with_the_field_renamed(tmp_path):
    root = tmp_path / "project"
    _private_declarations_project(root, count=30)
    preview = make_plan(root, cache_dir=tmp_path / "plan-cache")
    previous = _previous_declaration_inputs(root, tmp_path / "load-cache")
    assert len(previous) == 30
    assert "declaration_shared_inputs" not in preview
    assert all("shared" not in row for row in preview["declarations"])
    assert [row["own_inputs"] for row in preview["declarations"]] == previous

    old_rows = []
    for row in preview["declarations"]:
        old = {key: value for key, value in row.items() if key != "own_inputs"}
        old["inputs"] = row["own_inputs"]
        old_rows.append(old)
    printed_new = json.dumps({"declarations": preview["declarations"]}, sort_keys=True, indent=2)
    printed_old = json.dumps({"declarations": old_rows}, sort_keys=True, indent=2)
    assert len(printed_new) - len(printed_old) == 30 * (len("own_inputs") - len("inputs"))


@pytest.mark.parametrize("with_private", [False, True])
def test_plan_grows_by_a_reference_per_declaration_not_by_the_input_list(tmp_path, with_private):
    sizes = {}
    for count in (10, 60):
        root = tmp_path / f"project-{count}"
        _bundle_project(
            root,
            groups=1,
            declarations_per_group=count,
            shared_files=400,
            with_private=with_private,
        )
        preview = make_plan(root, cache_dir=tmp_path / f"cache-{count}")
        sizes[count] = _rendered_bytes(preview)
    resolved = resolved_declaration_inputs(preview, preview["declarations"][0])
    assert len(resolved) >= 400
    list_bytes = len(json.dumps(resolved, indent=2).encode())
    per_declaration = (sizes[60] - sizes[10]) / 50
    # Repeating the declared list would add list_bytes for every declaration.
    assert per_declaration < list_bytes / 10


def test_each_shared_declaration_set_is_stored_once_under_a_content_derived_id(tmp_path):
    root = tmp_path / "project"
    _bundle_project(root, groups=2, declarations_per_group=3, shared_files=60)
    first = make_plan(root, cache_dir=tmp_path / "cache-first")
    assert len(first["declaration_shared_inputs"]) == 2
    assert json.dumps(first["declaration_shared_inputs"]).count('"data/group_0/item_007.json"') == 1
    assert json.dumps(first["declarations"]).count('"data/group_0/item_007.json"') == 0
    assert all(row["own_inputs"] == [] for row in first["declarations"])

    # The same checkout at another location produces the exact same declarations and shared sets.
    copy = tmp_path / "copy"
    _bundle_project(copy, groups=2, declarations_per_group=3, shared_files=60)
    copied = make_plan(copy, cache_dir=tmp_path / "cache-copy")
    assert copied["declarations"] == first["declarations"]
    assert copied["declaration_shared_inputs"] == first["declaration_shared_inputs"]

    # Adding another declaration using group_0 reuses the existing shared set id.
    with (root / "tests/test_group_0.py").open("a", encoding="utf-8") as stream:
        stream.write(
            '@pytest.mark.telescope(bundles=["group_0"])\ndef test_0_extra():\n    assert True\n'
        )
    second = make_plan(root, cache_dir=tmp_path / "cache-second")
    assert set(second["declaration_shared_inputs"]) == set(first["declaration_shared_inputs"])
    added = [row for row in second["declarations"] if row["scope"] == ["test_0_extra"]]
    assert len(added) == 1
    assert added[0]["shared"] == first["declarations"][0]["shared"]


def test_shared_declaration_inputs_resolve_exactly_for_arbitrary_overlaps():
    rng = random.Random(198)
    bundles = [
        [f"data/bundle_{b}/file_{n:03d}.json" for n in range(rng.randint(20, 60))] for b in range(6)
    ]
    bundles[1] += bundles[0][:10]
    singles = [f"data/single/item_{n:03d}.json" for n in range(40)]
    stored = 0
    for _ in range(40):
        inputs = []
        row_count = rng.randint(2, 20)
        for _row in range(row_count):
            kind = rng.random()
            if kind < 0.1:
                inputs.append([])
            else:
                chosen = [
                    path for b in rng.sample(range(6), rng.randint(1, 3)) for path in bundles[b]
                ]
                extras = rng.sample(singles, rng.randint(0, 4))
                inputs.append(sorted({*chosen, *extras}))
        # Duplicate a few rows to exercise identical-list grouping alongside overlaps.
        if len(inputs) >= 4:
            inputs.append(list(inputs[0]))
            inputs.append(list(inputs[1]))

        shared = share_declaration_inputs(inputs)
        assert [
            resolved_declaration_inputs(shared, row) for row in shared["declarations"]
        ] == inputs

        # Reversing row order produces the exact same shared sets and per-row assignments.
        reversed_shared = share_declaration_inputs(list(reversed(inputs)))
        assert reversed_shared.get("declaration_shared_inputs") == shared.get(
            "declaration_shared_inputs"
        )
        assert list(reversed(reversed_shared["declarations"])) == shared["declarations"]

        sets = shared.get("declaration_shared_inputs", {})
        assert all("shared" not in row or row["shared"] for row in shared["declarations"])
        references = Counter(key for row in shared["declarations"] for key in row.get("shared", ()))
        stored += len(sets)
        assert set(references) == set(sets)
        assert all(count >= 2 for count in references.values())
        for row, expected in zip(shared["declarations"], inputs, strict=True):
            listed = [
                *row["own_inputs"],
                *(path for key in row.get("shared", ()) for path in sets[key]),
            ]
            assert len(listed) == len(set(listed)) == len(expected)

        unshared = {"declarations": [{"own_inputs": row} for row in inputs]}
        assert _rendered_bytes(shared) <= _rendered_bytes(unshared), (
            "sharing never makes the plan longer"
        )
    assert stored > 40, "the overlaps are large enough for sets to be shared"


@pytest.mark.parametrize(
    ("readers", "files", "has_own"),
    [
        (3, 40, True),
        (20, 30, True),
        (400, 8, True),
        (3, 40, False),
        (20, 30, False),
    ],
)
def test_the_saving_the_declaration_plan_counts_is_the_saving_it_prints(readers, files, has_own):
    common = [f"data/shared/fixture_{number:03d}.json" for number in range(files)]
    inputs = [
        sorted([f"data/own/case_{index:04d}.json", *common]) if has_own else list(common)
        for index in range(readers)
    ]
    shared = share_declaration_inputs(inputs)
    assert list(shared["declaration_shared_inputs"].values()) == [common]
    counted = plan.saving(common, readers, readers * (len("shared") + plan.LIST_OVERHEAD), depth=1)
    unshared = {"declarations": [{"own_inputs": row} for row in inputs]}
    printed = _rendered_bytes(unshared) - _rendered_bytes(shared)
    # Counted saving omits the 35-byte top-level `declaration_shared_inputs` wrapper,
    # trailing-comma differences, and (when `own_inputs` empties to `[]`) 6 extra bytes per reader.
    upper_slack = 10 + readers * (7 if not has_own else 1)
    assert counted - 50 <= printed <= counted + upper_slack


def test_a_declaration_set_that_would_make_the_plan_longer_is_not_shared():
    # Every declaration shares one short path. Adding `shared` to every row costs more than
    # repeating the short path in `own_inputs`.
    common = "data/shared/common.json"
    inputs = [sorted([common, f"data/own/case_{number:04d}.json"]) for number in range(400)]
    shared = share_declaration_inputs(inputs)
    assert "declaration_shared_inputs" not in shared
    assert shared["declarations"] == [{"own_inputs": row} for row in inputs]

    key = "0123456789abcdef"
    forced = {
        "declarations": [
            {"own_inputs": [f"data/own/case_{number:04d}.json"], "shared": [key]}
            for number in range(400)
        ],
        "declaration_shared_inputs": {key: [common]},
    }
    unshared = {"declarations": [{"own_inputs": row} for row in inputs]}
    assert _rendered_bytes(forced) > _rendered_bytes(unshared)


def test_two_shared_declaration_sets_with_one_id_are_refused(tmp_path, monkeypatch):
    root = tmp_path / "project"
    _bundle_project(root, groups=2, declarations_per_group=3, shared_files=60, dep_graph=False)
    monkeypatch.setattr(plan, "fingerprint", lambda value: "0" * 64)
    with pytest.raises(InfrastructureError, match="same id"):
        make_plan(root, cache_dir=tmp_path / "cache")


def test_two_shared_declaration_sets_with_one_id_fail_the_cli_plan_as_an_infrastructure_error(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "project"
    _bundle_project(root, groups=2, declarations_per_group=3, shared_files=60, dep_graph=False)
    monkeypatch.setattr(plan, "fingerprint", lambda value: "0" * 64)
    monkeypatch.chdir(root)
    assert controller.main(["plan"]) == 3
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "infrastructure_error"
    assert "same id" in output["error"]


def test_two_shared_declaration_sets_with_one_id_fail_the_plugin_plan_as_an_infrastructure_error(
    tmp_path,
):
    root = tmp_path / "project"
    _bundle_project(root, groups=2, declarations_per_group=3, shared_files=60, dep_graph=False)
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


def test_resolving_missing_declaration_inputs_or_missing_set_is_an_error(tmp_path):
    root = tmp_path / "project"
    _bundle_project(root, groups=1, declarations_per_group=3, shared_files=60)
    preview = make_plan(root, cache_dir=tmp_path / "cache")
    row = preview["declarations"][0]
    assert "shared" in row

    # Old-format declaration row without `own_inputs` fails loudly with KeyError.
    with pytest.raises(KeyError):
        resolved_declaration_inputs(preview, {"inputs": ["data/group_0/item_000.json"]})

    # Missing set id in `declaration_shared_inputs` fails with KeyError.
    broken = json.loads(json.dumps(preview))
    broken["declaration_shared_inputs"].clear()
    with pytest.raises(KeyError):
        resolved_declaration_inputs(broken, broken["declarations"][0])

    # Missing `declaration_shared_inputs` table when row names a shared set fails with KeyError.
    missing_table = {
        key: value for key, value in preview.items() if key != "declaration_shared_inputs"
    }
    with pytest.raises(KeyError):
        resolved_declaration_inputs(missing_table, row)


def _records(root: Path) -> set[str]:
    return {path.name for path in (root / ".pytest-telescope/cache").glob("*.json")}


def test_cache_identity_follows_resolved_declared_inputs_not_plan_form(tmp_path, sandbox_double):
    root = tmp_path / "project"
    _write(
        root,
        "pyproject.toml",
        CONFIG_GRAPH_OFF + '\n[tool.pytest_telescope.bundles.shared]\ninputs = ["data/shared"]\n',
    )
    for number in range(60):
        _write(root, f"data/shared/item_{number:03d}.json", f"{number}\n")
    _write(root, "data/unrelated.json", "initial\n")

    sources = {
        "tests/test_a.py": (
            'import pytest\npytestmark = pytest.mark.telescope(bundles=["shared"])\n'
            "def test_a(): pass\n"
        ),
        "tests/test_b.py": (
            'import pytest\npytestmark = pytest.mark.telescope(bundles=["shared"])\n'
            "def test_b(): pass\n"
        ),
        "tests/test_c.py": (
            "import pytest\npytestmark = pytest.mark.telescope(inputs=[])\ndef test_c(): pass\n"
        ),
    }
    rows = []
    for order, (filename, source) in enumerate(sorted(sources.items())):
        _write(root, filename, source)
        fn = filename.rsplit("/", 1)[1].removesuffix(".py")
        registry, _ = discover(source.encode(), filename)
        origins = sorted(row["id"] for row in registry)
        case = fingerprint(["default", f"{filename}::{fn}"])
        rows.append(
            dict(
                case_id=case,
                file=filename,
                origins=origins,
                markers=["telescope"],
                owners=sorted([owner_identity(filename, []), owner_identity(filename, [fn])]),
                parameters=[],
                selected=True,
                order=order,
                aliases=sorted([case, hashlib.sha256(filename.encode()).hexdigest()]),
            )
        )

    executed = []

    def execute(*args, request, **kwargs):
        if request["mode"] == "collection":
            return dict(
                protocol=11,
                declaration_error=False,
                context_id=request["context_id"],
                collection_skips=[],
                kind="collection",
                nonce="a" * 32,
                exit_code=0,
                complete=True,
                leaked_descendants=False,
                items=rows,
                worker_seconds=0.1,
                failures=[],
            )
        kwargs["on_session_start"]()
        executed.append(request["case_id"])
        return dict(
            protocol=9,
            declaration_error=False,
            context_id=request["context_id"],
            collection_skips=[],
            nonce="a" * 32,
            exit_code=0,
            complete=True,
            leaked_descendants=False,
            collected=1,
            passed=1,
            failed=0,
            skipped=0,
            case_ids=[request["case_id"]],
            case_results=[
                dict(
                    case_id=request["case_id"],
                    outcome="passed",
                    complete=True,
                    reports=[
                        dict(phase=phase, outcome="passed", skip_reason=None)
                        for phase in ("setup", "call", "teardown")
                    ],
                )
            ],
            worker_seconds=0.1,
            failures=[],
        )

    sandbox_double(execute)

    preview = make_plan(root)
    assert len(preview["declaration_shared_inputs"]) == 1
    assert controller.run(root)["counts"]["executed"] == 3
    records = _records(root)

    make_plan(root)
    assert _records(root) == records, "planning adds and changes no record"
    warm = controller.run(root)["counts"]
    assert (warm["executed"], warm["reused"]) == (0, 3)

    _write(root, "data/unrelated.json", "changed\n")
    assert controller.run(root)["counts"]["reused"] == 3
    assert _records(root) == records

    executed.clear()
    _write(root, "data/shared/item_017.json", "updated\n")
    changed = controller.run(root)["counts"]
    assert (changed["executed"], changed["reused"]) == (2, 1)
    assert set(executed) == {
        fingerprint(["default", "tests/test_a.py::test_a"]),
        fingerprint(["default", "tests/test_b.py::test_b"]),
    }


def test_untargeted_deps_keeps_expanded_inputs_and_per_target_provenance(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "project"
    _write(root, "pyproject.toml", CONFIG_GRAPH_ON)
    _write(root, "lib/__init__.py", "")
    for number in range(40):
        _write(root, f"lib/mod_{number:03d}.py", f"VALUE = {number}\n")
    imports = "".join(f"import lib.mod_{number:03d}\n" for number in range(40))
    _write(root, "lib/core.py", imports + "\ndef run():\n    return 1\n")
    for number in range(3):
        _write(
            root,
            f"tests/test_{number}.py",
            "from lib.core import run\n\ndef test_run():\n    assert run() == 1\n",
        )

    monkeypatch.chdir(root)
    assert controller.main(["deps", "--cache-dir", str(tmp_path / "cache")]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "deps"
    assert "shared_inputs" not in payload
    assert len(payload["targets"]) == 3
    for target in payload["targets"]:
        assert set(target["provenance"]) == set(target["inputs"])
        assert "lib/mod_000.py" in target["inputs"]
        # Provenance chains are target-rooted (each target starts at its own module node).
        assert target["provenance"]["lib/mod_000.py"][0] == f"{target['target']}::<module>"


def test_dependency_graph_and_declarations_share_independently_in_one_plan(tmp_path):
    root = tmp_path / "project"
    _write(
        root,
        "pyproject.toml",
        CONFIG_GRAPH_ON + '\n[tool.pytest_telescope.bundles.assets]\ninputs = ["data/assets"]\n',
    )
    _write(root, "lib/__init__.py", "")
    for number in range(50):
        _write(root, f"lib/mod_{number:03d}.py", f"VALUE = {number}\n")
        _write(root, f"data/assets/item_{number:03d}.json", f"{number}\n")
    imports = "".join(f"import lib.mod_{number:03d}\n" for number in range(50))
    _write(root, "lib/core.py", imports + "\ndef run():\n    return 1\n")
    for index in range(4):
        _write(root, f"data/own_{index}.json", f"{index}\n")
        _write(
            root,
            f"tests/test_both_{index}.py",
            "import pytest\n"
            "from lib.core import run\n\n"
            f'@pytest.mark.telescope(bundles=["assets"], inputs=["data/own_{index}.json"])\n'
            "def test_run():\n"
            "    assert run() == 1\n",
        )

    preview = make_plan(root, cache_dir=tmp_path / "plan-cache")
    manifest = model.load(root, cache_dir=tmp_path / "load-cache")
    try:
        expected_graph = {
            name: list(manifest.dep_graph.resolve_file_union(name)[0].inputs)
            for name in manifest.inventory
        }
        expected_decls = [
            list(manifest.declarations[row["id"]].inputs) for row in manifest.registry
        ]
    finally:
        manifest.dep_graph.close_readers()

    assert len(preview["dependency_graph"]["shared_inputs"]) == 1
    assert len(preview["declaration_shared_inputs"]) == 1
    assert {name: resolved_inputs(preview, name) for name in preview["inventory"]} == expected_graph
    assert _resolved(preview) == expected_decls
