"""Snapshot and leaf-link boundary enforcement against admitted and frozen inputs."""

import os

import pytest
from frozen_tool_fixtures import ToolProject, assert_counts, cache_bytes
from test_helper_registry import no_new_records, put

from pytest_telescope import controller, model
from pytest_telescope.model import (
    DeclarationError,
    InfrastructureError,
    UnsupportedCapability,
    case_unit,
    load,
    snapshot,
)


def _write_scoped_project(
    root, *, inputs, absent=(), body, extra_files=None, test_file="test_case.py"
):
    put(
        root,
        "pyproject.toml",
        '[tool.pytest_telescope]\ntest_roots = ["."]\n'
        "[tool.pytest_telescope.dependency_graph]\nenabled = false\n",
    )
    for rel, content in (extra_files or {}).items():
        put(root, rel, content)
    absent_arg = f", absent={list(absent)!r}" if absent else ""
    put(
        root,
        test_file,
        "import os\nfrom pathlib import Path\nimport pytest\n"
        f"pytestmark = pytest.mark.telescope(inputs={list(inputs)!r}{absent_arg})\n"
        f"def test_case():\n{body}\n",
    )


def _single_item(manifest, filename):
    rows = [row for row in manifest.registry if row["file"] == filename]
    assert rows
    from pytest_telescope.result import owner_identity

    owners = sorted(
        {owner_identity(filename, []), *(owner_identity(row["file"], row["owner"]) for row in rows)}
    )
    return {
        "case_id": "0" * 64,
        "file": filename,
        "origins": sorted(row["id"] for row in rows),
        "owners": owners,
        "parameters": [],
        "aliases": sorted({"0" * 64, *owners}),
    }


@pytest.mark.parametrize(
    "swap", ["directory", "other_file", "different_text", "regular_file", "fifo"]
)
def test_pre_snapshot_leaf_link_swap_refuses_with_infrastructure_error(tmp_path, monkeypatch, swap):
    root = tmp_path / "project"
    _write_scoped_project(
        root,
        inputs=["alias.dat", "real.txt", "other.txt", "data", "data/item.txt"],
        extra_files={
            "real.txt": "original\n",
            "other.txt": "other\n",
            "data/item.txt": "inside-dir\n",
        },
        body=(
            '    assert Path("alias.dat").is_symlink()\n'
            '    assert Path("alias.dat").read_text() == "original\\n"\n'
        ),
    )
    (root / "alias.dat").symlink_to("real.txt")
    if swap == "fifo":
        os.mkfifo(root / "special.pipe")

    original_snapshot = controller.snapshot
    swapped = False

    def swap_before_snapshot(manifest, unit, destination):
        nonlocal swapped
        if not swapped:
            swapped = True
            alias = root / "alias.dat"
            alias.unlink()
            if swap == "directory":
                alias.symlink_to("data")
            elif swap == "other_file":
                alias.symlink_to("other.txt")
            elif swap == "different_text":
                alias.symlink_to("./real.txt")
            elif swap == "regular_file":
                alias.write_text("replaced\n")
            elif swap == "fifo":
                alias.symlink_to("special.pipe")
        return original_snapshot(manifest, unit, destination)

    monkeypatch.setattr(controller, "snapshot", swap_before_snapshot)

    report = controller.run(root, workers=1, timeout=20)

    assert swapped
    assert report["status"] == "infrastructure_error", report
    assert report["collection"]["outcome"] == "infrastructure_error"
    assert report["counts"]["executed"] == report["counts"]["reused"] == 0
    no_new_records(root)


def test_direct_snapshot_rejects_leaf_link_swapped_to_declared_directory(tmp_path):
    root = tmp_path / "project"
    _write_scoped_project(
        root,
        inputs=["alias.dat", "real.txt", "data", "data/item.txt"],
        extra_files={"real.txt": "original\n", "data/item.txt": "inside-dir\n"},
        body="    assert True\n",
    )
    (root / "alias.dat").symlink_to("real.txt")

    manifest = load(root)
    (root / "alias.dat").unlink()
    (root / "alias.dat").symlink_to("data")

    with pytest.raises(InfrastructureError):
        snapshot(manifest, manifest.pool, tmp_path / "frozen")


def test_direct_snapshot_rejects_multi_hop_leaf_link_swapped_to_declared_directory(tmp_path):
    root = tmp_path / "project"
    _write_scoped_project(
        root,
        inputs=["first.dat", "second.dat", "real.txt", "data", "data/item.txt"],
        extra_files={"real.txt": "original\n", "data/item.txt": "inside-dir\n"},
        body="    assert True\n",
    )
    (root / "second.dat").symlink_to("real.txt")
    (root / "first.dat").symlink_to("second.dat")

    manifest = load(root)
    (root / "second.dat").unlink()
    (root / "second.dat").symlink_to("data")

    with pytest.raises(InfrastructureError):
        snapshot(manifest, manifest.pool, tmp_path / "frozen")


def test_direct_snapshot_rejects_regular_file_replaced_by_symlink_to_directory(tmp_path):
    root = tmp_path / "project"
    _write_scoped_project(
        root,
        inputs=["real.txt", "data", "data/item.txt"],
        extra_files={"real.txt": "original\n", "data/item.txt": "inside-dir\n"},
        body="    assert True\n",
    )
    manifest = load(root)
    (root / "real.txt").unlink()
    (root / "real.txt").symlink_to("data")

    with pytest.raises(InfrastructureError):
        snapshot(manifest, manifest.pool, tmp_path / "frozen")


def test_direct_snapshot_rejects_leaf_link_whose_target_became_directory(tmp_path):
    root = tmp_path / "project"
    _write_scoped_project(
        root,
        inputs=["alias.dat", "real.dat"],
        extra_files={"real.dat": "original\n"},
        body="    assert True\n",
    )
    (root / "alias.dat").symlink_to("real.dat")

    manifest = load(root)
    (root / "real.dat").unlink()
    (root / "real.dat").mkdir()

    with pytest.raises(InfrastructureError):
        snapshot(manifest, manifest.pool, tmp_path / "frozen")


def test_direct_snapshot_rejects_leaf_link_whose_target_became_fifo(tmp_path):
    root = tmp_path / "project"
    _write_scoped_project(
        root,
        inputs=["alias.dat", "real.dat"],
        extra_files={"real.dat": "original\n"},
        body="    assert True\n",
    )
    (root / "alias.dat").symlink_to("real.dat")

    manifest = load(root)
    (root / "real.dat").unlink()
    os.mkfifo(root / "real.dat")

    with pytest.raises(InfrastructureError):
        snapshot(manifest, manifest.pool, tmp_path / "frozen")


def test_direct_snapshot_rejects_directory_symlink_without_admitted_entries(tmp_path):
    root = tmp_path / "project"
    _write_scoped_project(
        root,
        inputs=["alias.dat", "real.txt", "data", "data/item.txt"],
        extra_files={"real.txt": "original\n", "data/item.txt": "inside-dir\n"},
        body="    assert True\n",
    )
    (root / "alias.dat").symlink_to("real.txt")

    manifest = load(root)
    manifest.admitted_entries = {}
    (root / "alias.dat").unlink()
    (root / "alias.dat").symlink_to("data")

    with pytest.raises(InfrastructureError):
        snapshot(manifest, manifest.pool, tmp_path / "frozen")


def test_post_snapshot_symlink_and_conftest_mutations_do_not_leak_into_case_unit(
    tmp_path, monkeypatch
):
    root = tmp_path / "project"
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret\n")
    _write_scoped_project(
        root,
        inputs=["alias.dat", "real.txt", "conftest.py"],
        extra_files={
            "real.txt": "frozen-value\n",
            "conftest.py": 'import pytest\n@pytest.fixture\ndef token():\n    return "frozen"\n',
        },
        body=(
            f"    assert not os.path.lexists({str(root)!r})\n"
            '    assert Path("/project/alias.dat").is_symlink()\n'
            '    assert os.readlink("/project/alias.dat") == "real.txt"\n'
            '    assert Path("/project/alias.dat").read_text() == "frozen-value\\n"\n'
            '    assert Path("/project/conftest.py").is_file()\n'
            '    assert not Path("/project/sub/conftest.py").exists()\n'
        ),
        test_file="sub/test_case.py",
    )
    (root / "alias.dat").symlink_to("real.txt")

    original_snapshot = controller.snapshot
    mutated = False

    def mutate_after_snapshot(manifest, unit, destination):
        nonlocal mutated
        records = original_snapshot(manifest, unit, destination)
        mutated = True
        # Repoint the frozen leaf symlink outside the project, remove the declared
        # frozen conftest.py, and add a new live conftest.py beside the test.
        alias = root / "alias.dat"
        alias.unlink()
        alias.symlink_to(outside)
        (root / "conftest.py").unlink()
        put(root, "sub/conftest.py", "raise AssertionError('live conftest leaked')\n")
        return records

    monkeypatch.setattr(controller, "snapshot", mutate_after_snapshot)

    report = controller.run(root, workers=1, timeout=20)

    assert mutated
    assert report["status"] == "passed", report
    assert report["counts"]["executed"] == 1
    assert report["cases"]["passed"] == 1


@pytest.mark.parametrize("mutation", ["repoint_outside", "repoint_dir", "replace_file", "remove"])
def test_post_snapshot_live_link_mutation_preserves_frozen_view(tmp_path, monkeypatch, mutation):
    root = tmp_path / "project"
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n")
    _write_scoped_project(
        root,
        inputs=["alias.dat", "real.txt", "data", "data/item.txt"],
        extra_files={"real.txt": "frozen\n", "data/item.txt": "dir-item\n"},
        body=(
            f"    assert not os.path.lexists({str(root)!r})\n"
            '    assert Path("/project/alias.dat").is_symlink()\n'
            '    assert os.readlink("/project/alias.dat") == "real.txt"\n'
            '    assert Path("/project/alias.dat").read_text() == "frozen\\n"\n'
        ),
    )
    (root / "alias.dat").symlink_to("real.txt")

    original_snapshot = controller.snapshot

    def mutate_after_snapshot(manifest, unit, destination):
        records = original_snapshot(manifest, unit, destination)
        alias = root / "alias.dat"
        alias.unlink()
        if mutation == "repoint_outside":
            alias.symlink_to(outside)
        elif mutation == "repoint_dir":
            alias.symlink_to("data")
        elif mutation == "replace_file":
            alias.write_text("live replacement\n")
        return records

    monkeypatch.setattr(controller, "snapshot", mutate_after_snapshot)

    report = controller.run(root, workers=1, timeout=20)

    assert report["status"] == "passed", report
    assert report["counts"]["executed"] == 1
    assert report["cases"]["passed"] == 1


def test_direct_case_unit_validates_from_admitted_state_not_live_root(tmp_path):
    root = tmp_path / "project"
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n")
    _write_scoped_project(
        root,
        inputs=["alias.dat", "real.txt", "conftest.py"],
        extra_files={"real.txt": "frozen\n", "conftest.py": ""},
        body="    assert True\n",
        test_file="sub/test_case.py",
    )
    (root / "alias.dat").symlink_to("real.txt")

    manifest = load(root)
    item = _single_item(manifest, "sub/test_case.py")

    (root / "alias.dat").unlink()
    (root / "alias.dat").symlink_to(outside)
    (root / "conftest.py").unlink()
    put(root, "sub/conftest.py", "raise AssertionError('must not be read')\n")

    unit = case_unit(manifest, item, manifest.suites[0])
    assert set(unit.inputs) == {"alias.dat", "real.txt", "conftest.py", "sub/test_case.py"}


def test_mixed_file_post_snapshot_mutation_before_case_unit_uses_frozen_view(tmp_path, monkeypatch):
    root = tmp_path / "project"
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n")
    put(
        root,
        "pyproject.toml",
        '[tool.pytest_telescope]\ntest_roots = ["."]\n'
        "[tool.pytest_telescope.dependency_graph]\nenabled = false\n",
    )
    put(root, "real.txt", "frozen\n")
    (root / "alias.dat").symlink_to("real.txt")
    put(
        root,
        "test_mixed.py",
        "import os\nfrom pathlib import Path\nimport pytest\n"
        "def test_ordinary():\n"
        '    assert Path("alias.dat").is_symlink()\n'
        '@pytest.mark.telescope(inputs=["alias.dat", "real.txt"])\n'
        "def test_scoped():\n"
        f"    assert not os.path.lexists({str(root)!r})\n"
        '    assert os.readlink("/project/alias.dat") == "real.txt"\n'
        '    assert Path("/project/alias.dat").read_text() == "frozen\\n"\n'
        '    assert not Path("/project/conftest.py").exists()\n',
    )

    original_case_unit = controller.case_unit
    mutated = False

    def mutate_before_case_unit(manifest, item, suite, *args, **kwargs):
        nonlocal mutated
        if not mutated:
            mutated = True
            alias = root / "alias.dat"
            alias.unlink()
            alias.symlink_to(outside)
            put(root, "conftest.py", "raise AssertionError('live conftest leaked')\n")
        return original_case_unit(manifest, item, suite, *args, **kwargs)

    monkeypatch.setattr(controller, "case_unit", mutate_before_case_unit)

    report = controller.run(root, workers=1, timeout=20)

    assert mutated
    assert report["status"] == "passed", report
    assert report["counts"]["executed"] == 2
    assert report["cases"]["passed"] == 2


def test_post_snapshot_tool_link_mutation_refuses_without_publishing(tmp_path, monkeypatch):
    project = ToolProject(tmp_path / "project", tmp_path / "owned-tools")
    source = project.add_tree("frontend", preserve=True, files={"data.txt": "tool-data\n"})
    project.bind_link("frontend", path="tool_link")
    project.module(
        "test_tool.py",
        f"""from pathlib import Path
import os
import pytest
pytestmark = pytest.mark.telescope(tools=["frontend"])
def test_consumer():
    assert not os.path.lexists({str(project.root)!r})
    assert Path("/project/tool_link").is_symlink()
    assert os.readlink("/project/tool_link") == {str(source)!r}
    assert (Path("/project/tool_link") / "data.txt").read_text() == "tool-data\\n"
""",
    )
    assert_counts(project.run(), executed=1)
    previous = cache_bytes(project.root)
    assert_counts(project.run(), reused=1)

    original_snapshot = controller.snapshot
    mutated = False

    def mutate_after_snapshot(manifest, unit, destination):
        nonlocal mutated
        records = original_snapshot(manifest, unit, destination)
        mutated = True
        alias = project.root / "tool_link"
        alias.unlink()
        alias.symlink_to(str(source) + "/.")
        return records

    monkeypatch.setattr(controller, "snapshot", mutate_after_snapshot)

    report = project.run(force=True)

    assert mutated
    assert report["status"] == "infrastructure_error", report
    assert report["counts"]["executed"] == report["counts"]["reused"] == 0
    assert cache_bytes(project.root) == previous


def test_safe_relative_dotdot_leaf_links_and_absence_preserve_one_path_view(tmp_path):
    root = tmp_path / "project"
    _write_scoped_project(
        root,
        inputs=["sub/alias.dat", "shared/real.txt", "sub/dangling.dat"],
        absent=["missing.txt"],
        extra_files={"shared/real.txt": "relative-target\n"},
        test_file="sub/test_case.py",
        body=(
            f"    assert not os.path.lexists({str(root)!r})\n"
            '    assert Path("/project/sub/alias.dat").is_symlink()\n'
            '    assert os.readlink("/project/sub/alias.dat") == "../shared/real.txt"\n'
            '    assert Path("/project/sub/alias.dat").read_text() == "relative-target\\n"\n'
            '    assert Path("/project/sub/dangling.dat").is_symlink()\n'
            '    assert os.readlink("/project/sub/dangling.dat") == "../missing.txt"\n'
            '    assert not Path("/project/sub/dangling.dat").exists()\n'
            '    assert not Path("/project/missing.txt").exists()\n'
        ),
    )
    (root / "sub/alias.dat").symlink_to("../shared/real.txt")
    (root / "sub/dangling.dat").symlink_to("../missing.txt")

    cold = controller.run(root, workers=1, timeout=20)
    assert cold["status"] == "passed", cold
    assert cold["counts"]["executed"] == 1
    warm = controller.run(root, workers=1, timeout=20)
    assert warm["status"] == "passed", warm
    assert warm["counts"]["reused"] == 1


@pytest.mark.parametrize(
    "case",
    [
        "dir_link",
        "escaping_link",
        "abs_link",
        "undeclared_target",
        "undeclared_conftest",
        "mixed_undeclared_conftest",
        "mixed_undeclared_target",
    ],
)
def test_initial_invalid_declarations_keep_exact_refusal_types(tmp_path, case):
    root = tmp_path / "project"
    if case == "dir_link":
        put(root, "pyproject.toml", "[tool.pytest_telescope]\n")
        put(root, "data/item.txt", "x")
        (root / "dir_alias").symlink_to("data")
        put(
            root,
            "test_case.py",
            'import pytest\npytestmark = pytest.mark.telescope(inputs=["dir_alias", "data"])\n'
            "def test_case(): pass\n",
        )
        with pytest.raises(UnsupportedCapability) as exc:
            controller.run(root, workers=1, timeout=20)
        assert exc.value.capability == "project:links"
    elif case == "escaping_link":
        (tmp_path / "outside.txt").write_text("x")
        _write_scoped_project(root, inputs=["alias.dat"], body="    pass\n")
        (root / "alias.dat").symlink_to("../outside.txt")
        with pytest.raises(DeclarationError) as exc:
            controller.run(root, workers=1, timeout=20)
        assert type(exc.value) is DeclarationError
    elif case == "abs_link":
        _write_scoped_project(
            root, inputs=["alias.dat", "real.txt"], extra_files={"real.txt": "x"}, body="    pass\n"
        )
        (root / "alias.dat").symlink_to(root / "real.txt")
        with pytest.raises(DeclarationError) as exc:
            controller.run(root, workers=1, timeout=20)
        assert type(exc.value) is DeclarationError
    elif case == "undeclared_target":
        _write_scoped_project(
            root, inputs=["alias.dat"], extra_files={"real.txt": "x"}, body="    pass\n"
        )
        (root / "alias.dat").symlink_to("real.txt")
        with pytest.raises(DeclarationError, match="target"):
            controller.run(root, workers=1, timeout=20)
    elif case == "undeclared_conftest":
        _write_scoped_project(root, inputs=[], extra_files={"conftest.py": ""}, body="    pass\n")
        with pytest.raises(DeclarationError, match="conftest"):
            controller.run(root, workers=1, timeout=20)
    elif case == "mixed_undeclared_conftest":
        put(
            root,
            "pyproject.toml",
            '[tool.pytest_telescope]\ntest_roots = ["."]\n'
            "[tool.pytest_telescope.dependency_graph]\nenabled = false\n",
        )
        put(root, "conftest.py", "")
        put(
            root,
            "test_mixed.py",
            "import pytest\n"
            "def test_ordinary(): pass\n"
            "@pytest.mark.telescope(inputs=[])\n"
            "def test_scoped(): pass\n",
        )
        with pytest.raises(DeclarationError, match="conftest"):
            controller.run(root, workers=1, timeout=20)
    elif case == "mixed_undeclared_target":
        put(
            root,
            "pyproject.toml",
            '[tool.pytest_telescope]\ntest_roots = ["."]\n'
            "[tool.pytest_telescope.dependency_graph]\nenabled = false\n",
        )
        put(root, "real.txt", "x")
        (root / "alias.dat").symlink_to("real.txt")
        put(
            root,
            "test_mixed.py",
            "import pytest\n"
            "def test_ordinary(): pass\n"
            '@pytest.mark.telescope(inputs=["alias.dat"])\n'
            "def test_scoped(): pass\n",
        )
        with pytest.raises(DeclarationError, match="target"):
            controller.run(root, workers=1, timeout=20)


def test_tool_link_mutation_after_load_before_snapshot_keeps_declaration_error(
    tmp_path, monkeypatch
):
    # Sanity check: tool_links are kept unchanged; validate_project_link still checks them.
    project = ToolProject(tmp_path / "project", tmp_path / "owned-tools")
    source = project.add_tree("frontend", preserve=True, files={"data.txt": "tool-data\n"})
    project.bind_link("frontend", path="tool_link")
    project.module(
        "test_tool.py",
        """import pytest
pytestmark = pytest.mark.telescope(tools=["frontend"])
def test_consumer():
    pass
""",
    )
    original_snapshot = model.snapshot
    monkeypatch.setattr(
        controller,
        "snapshot",
        lambda manifest, unit, dest: (
            (project.root / "tool_link").unlink(),
            (project.root / "tool_link").symlink_to(str(source) + "/."),
            original_snapshot(manifest, unit, dest),
        )[2],
    )
    with pytest.raises(DeclarationError):
        controller.run(project.root, explain=True, timeout=20)


def test_missing_or_symlink_ancestored_tool_lock_preserves_initial_errors(tmp_path):
    project = ToolProject(tmp_path / "project", tmp_path / "owned-tools")
    project.add_tree("frontend", preserve=True, files={"data.txt": "tool-data\n"})
    project.pin_lock("frontend", path="locks/frontend.lock", content="lock\n")
    project.module(
        "test_tool.py",
        """import pytest
pytestmark = pytest.mark.telescope(tools=["frontend"])
def test_consumer():
    pass
""",
    )
    # Missing lock file must raise DeclarationError from tool_capture, not InfrastructureError in load().
    (project.root / "locks/frontend.lock").unlink()
    assert load(project.root).pool is not None
    with pytest.raises(DeclarationError, match="a declared frozen-tool lock is missing"):
        controller.run(project.root, explain=True, timeout=20)

    # Symlink-ancestored lock file must not be preempted by load()'s admission error.
    real_locks = project.root / "real_locks"
    real_locks.mkdir()
    (real_locks / "frontend.lock").write_text("lock\n")
    (project.root / "locks").rmdir()
    (project.root / "locks").symlink_to("real_locks", target_is_directory=True)
    assert load(project.root).pool is not None
    report = controller.run(project.root, explain=True, timeout=20)
    assert report["status"] == "infrastructure_error", report
    assert report["collection"]["reason"] == "cannot read a declared frozen-tool lock"


@pytest.mark.parametrize("link_state", ["missing", "directory", "file"])
def test_mixed_file_invalid_tool_link_preserves_declaration_error(tmp_path, link_state):
    project = ToolProject(tmp_path / "project", tmp_path / "owned-tools")
    project.add_tree("frontend", preserve=True, files={"data.txt": "tool-data\n"})
    project.bind_link("frontend", path="tool_link")
    project.module(
        "test_mixed.py",
        """import pytest
def test_ordinary():
    pass
@pytest.mark.telescope(tools=["frontend"])
def test_consumer():
    pass
""",
    )
    link = project.root / "tool_link"
    link.unlink()
    if link_state == "directory":
        link.mkdir()
    elif link_state == "file":
        link.write_text("not a link\n")

    manifest = load(project.root)
    item = _single_item(manifest, "tests/test_mixed.py")
    expected = (
        "cannot verify the declared frozen-tool project link"
        if link_state == "missing"
        else "frozen-tool project link differs from its declaration"
    )
    with pytest.raises(DeclarationError, match=expected):
        case_unit(manifest, item, manifest.suites[0])
    with pytest.raises(DeclarationError, match=expected):
        controller.run(project.root, explain=True, timeout=20)


@pytest.mark.parametrize("other_kind", ["mixed", "wholly_scoped"])
def test_unselected_absolute_tool_link_in_pool_raises_declaration_error(tmp_path, other_kind):
    project = ToolProject(tmp_path / "project", tmp_path / "owned-tools")
    project.add_tree("frontend", preserve=True, files={"data.txt": "tool-data\n"})
    project.bind_link("frontend", path="tool_link")
    project.module(
        "test_consumer.py",
        """import pytest
pytestmark = pytest.mark.telescope(tools=["frontend"])
def test_consumer():
    pass
""",
    )
    if other_kind == "mixed":
        project.module(
            "test_other.py",
            """import pytest
def test_ordinary():
    pass
@pytest.mark.telescope(inputs=["tool_link"])
def test_other():
    pass
""",
        )
    else:
        project.module(
            "test_other.py",
            """import pytest
pytestmark = pytest.mark.telescope(inputs=["tool_link"])
def test_other():
    pass
""",
        )
    with pytest.raises(
        DeclarationError, match="project link requires its selected frozen tool"
    ) as exc:
        controller.run(project.root, explain=True, timeout=20)
    assert exc.value.accounting is not None


def test_wholly_scoped_omitting_intermediate_symlink_hop_in_pool_raises_declaration_error(tmp_path):
    # Two separate suites sharing one pool: suite "a" omits intermediate hop2.py
    # while suite "b" includes it, so suite "a"'s collection validation must catch it.
    root = tmp_path / "project"
    put(
        root,
        "pyproject.toml",
        "[tool.pytest_telescope]\n"
        "[tool.pytest_telescope.dependency_graph]\nenabled = false\n"
        '[tool.pytest_telescope.suites.a]\nroot = "a"\ncwd = "a"\ntest_roots = ["a"]\nconfig = "a/pytest.ini"\n'
        '[tool.pytest_telescope.suites.b]\nroot = "b"\ncwd = "b"\ntest_roots = ["b"]\nconfig = "b/pytest.ini"\n',
    )
    put(root, "a/pytest.ini", "[pytest]\n")
    put(root, "b/pytest.ini", "[pytest]\n")
    put(root, "real.py", "VALUE = 1\n")
    (root / "hop2.py").symlink_to("real.py")
    (root / "hop1.py").symlink_to("hop2.py")
    put(
        root,
        "a/test_a.py",
        'import pytest\npytestmark = pytest.mark.telescope(inputs=["hop1.py", "real.py"])\n'
        "def test_a(): pass\n",
    )
    put(
        root,
        "b/test_b.py",
        'import pytest\npytestmark = pytest.mark.telescope(inputs=["hop2.py", "real.py"])\n'
        "def test_b(): pass\n",
    )
    with pytest.raises(DeclarationError, match="target"):
        load(root)


def test_single_suite_case_omitting_intermediate_symlink_hop_raises_declaration_error(tmp_path):
    root = tmp_path / "project"
    put(
        root,
        "pyproject.toml",
        '[tool.pytest_telescope]\ntest_roots = ["."]\n'
        "[tool.pytest_telescope.dependency_graph]\nenabled = false\n",
    )
    put(root, "real.py", "VALUE = 1\n")
    (root / "hop2.py").symlink_to("real.py")
    (root / "hop1.py").symlink_to("hop2.py")
    put(
        root,
        "test_a.py",
        'import pytest\npytestmark = pytest.mark.telescope(inputs=["hop1.py", "real.py"])\n'
        "def test_a(): pass\n",
    )
    put(
        root,
        "test_b.py",
        'import pytest\npytestmark = pytest.mark.telescope(inputs=["hop2.py", "real.py"])\n'
        "def test_b(): pass\n",
    )
    with pytest.raises(DeclarationError, match="target"):
        controller.run(root, explain=True, timeout=20)


@pytest.mark.parametrize("replacement", ["directory", "file"])
def test_direct_snapshot_rejects_tool_link_replaced_by_non_symlink(tmp_path, replacement):
    project = ToolProject(tmp_path / "project", tmp_path / "owned-tools")
    project.add_tree("frontend", preserve=True, files={"data.txt": "tool-data\n"})
    project.bind_link("frontend", path="tool_link")
    project.module(
        "test_tool.py",
        """import pytest
pytestmark = pytest.mark.telescope(tools=["frontend"])
def test_consumer():
    pass
""",
    )
    manifest = load(project.root)
    link = project.root / "tool_link"
    link.unlink()
    if replacement == "directory":
        link.mkdir()
    else:
        link.write_text("not a link\n")
    with pytest.raises(InfrastructureError, match="tool link"):
        snapshot(manifest, manifest.pool, tmp_path / "frozen")


@pytest.mark.parametrize("scope", ["mixed", "wholly_scoped"])
@pytest.mark.parametrize("link_state", ["missing", "file"])
def test_leaf_link_targeting_deferred_or_replaced_tool_link_raises_declaration_error(
    tmp_path, scope, link_state
):
    project = ToolProject(tmp_path / "project", tmp_path / "owned-tools")
    project.add_tree("frontend", preserve=True, files={"data.txt": "tool-data\n"})
    project.bind_link("frontend", path="tool_link")
    # "alias" sorts before "tool_link" so validation visits the leaf link first.
    (project.root / "alias").symlink_to("tool_link")
    link = project.root / "tool_link"
    link.unlink()
    if link_state == "file":
        link.write_text("not a link\n")
    if scope == "mixed":
        project.module(
            "test_tool.py",
            """import pytest
def test_ordinary():
    pass
@pytest.mark.telescope(inputs=["alias"], tools=["frontend"])
def test_consumer():
    pass
""",
        )
    else:
        project.module(
            "test_tool.py",
            """import pytest
pytestmark = pytest.mark.telescope(inputs=["alias"], tools=["frontend"])
def test_consumer():
    pass
""",
        )
    expected = (
        "cannot verify the declared frozen-tool project link"
        if link_state == "missing"
        else "cannot traverse a frozen tool link"
    )
    with pytest.raises(DeclarationError, match=expected):
        load(project.root)
    with pytest.raises(DeclarationError, match=expected):
        controller.run(project.root, explain=True, timeout=20)


@pytest.mark.parametrize("lock_name", ["frontend.lock", "frontend.py"])
@pytest.mark.parametrize("lock_state", ["missing", "symlink_ancestor"])
def test_leaf_link_targeting_deferred_tool_lock_preserves_canonical_error(
    tmp_path, lock_name, lock_state
):
    project = ToolProject(tmp_path / "project", tmp_path / "owned-tools")
    project.add_tree("frontend", preserve=True, files={"data.txt": "tool-data\n"})
    lock_rel = f"locks/{lock_name}"
    project.pin_lock("frontend", path=lock_rel, content="lock\n")
    alias_name = "alias.py" if lock_name.endswith(".py") else "alias.dat"
    (project.root / alias_name).symlink_to(lock_rel)
    project.module(
        "test_tool.py",
        f"""import pytest
pytestmark = pytest.mark.telescope(inputs=[{alias_name!r}], tools=["frontend"])
def test_consumer():
    pass
""",
    )
    (project.root / lock_rel).unlink()
    if lock_state == "symlink_ancestor":
        real_locks = project.root / "real_locks"
        real_locks.mkdir()
        (real_locks / lock_name).write_text("lock\n")
        (project.root / "locks").rmdir()
        (project.root / "locks").symlink_to("real_locks", target_is_directory=True)

    # Must not crash with KeyError or preempt tool_capture._pins() with InfrastructureError.
    assert load(project.root).pool is not None
    if lock_state == "missing":
        with pytest.raises(DeclarationError, match="a declared frozen-tool lock is missing"):
            controller.run(project.root, explain=True, timeout=20)
    else:
        report = controller.run(project.root, explain=True, timeout=20)
        assert report["status"] == "infrastructure_error", report
        assert report["collection"]["reason"] == "cannot read a declared frozen-tool lock"


def test_non_tool_suite_validates_symlink_matching_other_suites_tool_lock(tmp_path):
    project = ToolProject(tmp_path / "project", tmp_path / "owned-tools")
    project.add_tree("frontend", preserve=True, files={"data.txt": "tool-data\n"})
    project.pin_lock("frontend", path="shared.lock", content="lock\n")
    put(
        project.root,
        "pyproject.toml",
        "[tool.pytest_telescope]\n"
        "[tool.pytest_telescope.dependency_graph]\nenabled = false\n"
        "[tool.pytest_telescope.tools.frontend]\n"
        'format = "frozen-tool-v1"\nmanifest = "tool-locks/frontend.json"\n'
        '[tool.pytest_telescope.suites.a]\nroot = "a"\ncwd = "a"\ntest_roots = ["a"]\nconfig = "a/pytest.ini"\n'
        '[tool.pytest_telescope.suites.b]\nroot = "b"\ncwd = "b"\ntest_roots = ["b"]\nconfig = "b/pytest.ini"\n',
    )
    put(project.root, "a/pytest.ini", "[pytest]\n")
    put(project.root, "b/pytest.ini", "[pytest]\n")
    put(project.root, "other.txt", "x\n")
    (project.root / "shared.lock").unlink()
    (project.root / "shared.lock").symlink_to("other.txt")
    put(
        project.root,
        "a/test_a.py",
        'import pytest\npytestmark = pytest.mark.telescope(tools=["frontend"])\n'
        "def test_a(): pass\n",
    )
    put(
        project.root,
        "b/test_b.py",
        'import pytest\npytestmark = pytest.mark.telescope(inputs=["shared.lock"])\n'
        "def test_b(): pass\n",
    )
    with pytest.raises(DeclarationError, match="target"):
        load(project.root)
