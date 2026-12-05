"""Scaling and boundary controls for sandboxed collection and FrozenRegistry views."""

from pytest_telescope import controller, frozen_registry, sandbox


def _write_project(root, files, *, extra_ini="", extra_pyproject=""):
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["."]\n'
        + extra_ini
        + '[tool.pytest_telescope]\ntest_roots = ["tests"]\n'
        + extra_pyproject
    )
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def test_scoped_planning_reuses_frozen_registry_view_per_scope_not_per_case(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    _write_project(
        root,
        {
            "helper.py": "VALUE = 7\n",
            "tests/test_many.py": (
                "import pytest\n"
                "from helper import VALUE\n"
                'pytestmark = pytest.mark.telescope(inputs=["helper.py"])\n'
                '@pytest.mark.parametrize("n", list(range(30)))\n'
                "def test_param(n):\n"
                "    assert VALUE == 7 and n >= 0\n"
            ),
        },
    )

    calls = []
    original_for_view = frozen_registry.FrozenRegistry.for_view

    def counted_for_view(self, unit):
        calls.append(tuple(unit.inputs))
        return original_for_view(self, unit)

    monkeypatch.setattr(frozen_registry.FrozenRegistry, "for_view", counted_for_view)

    result = controller.run(
        root,
        execution_mode="batch",
        cache_dir=tmp_path / "cache",
    )

    assert result["status"] == "passed"
    assert result["counts"]["selected"] == 30
    assert result["counts"]["executed"] == 30
    # Collection (2: key + pre-exec), scope planning (1), batch pre-exec (1) = 4, not 30+.
    assert len(calls) <= 6, f"expected O(scopes) for_view calls, got {len(calls)}"


def test_collection_passes_directory_root_and_prunes_undeclared_siblings(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    files = {
        "tests/__init__.py": "",
        "tests/conftest.py": (
            'import pytest\n@pytest.fixture\ndef shared_token():\n    return "ok"\n'
        ),
        "tests/test_helper_only.py": (
            "HELPER_VALUE = 42\n"
            "def test_must_not_be_collected_as_scoped():\n"
            '    raise AssertionError("undeclared sibling test file was collected")\n'
        ),
        "tests/sub/test_nested.py": (
            "import pytest\n"
            'pytestmark = pytest.mark.telescope(inputs=["tests/__init__.py", "tests/conftest.py"])\n'
            "def test_nested(shared_token):\n"
            '    assert shared_token == "ok"\n'
        ),
    }
    scoped_files = ["tests/sub/test_nested.py"]
    for idx in range(6):
        rel = f"tests/test_mod_{idx}.py"
        scoped_files.append(rel)
        extra_input = ', "tests/test_helper_only.py"' if idx == 0 else ""
        extra_import = "from tests.test_helper_only import HELPER_VALUE\n" if idx == 0 else ""
        extra_assert = " and HELPER_VALUE == 42" if idx == 0 else ""
        files[rel] = (
            "import pytest\n"
            f"{extra_import}"
            f'pytestmark = pytest.mark.telescope(inputs=["tests/__init__.py", "tests/conftest.py"{extra_input}])\n'
            f"def test_case_{idx}(shared_token):\n"
            f'    assert shared_token == "ok"{extra_assert}\n'
        )
    _write_project(root, files)

    seen_collection = []
    original_execute = sandbox.execute

    def spy_execute(box, frozen, arguments, *args, request, **kwargs):
        if request["mode"] == "collection":
            seen_collection.append((list(arguments), dict(request)))
        return original_execute(box, frozen, arguments, *args, request=request, **kwargs)

    monkeypatch.setattr(sandbox, "execute", spy_execute)

    result = controller.run(
        root,
        structural_files={"default": sorted(scoped_files)},
        execution_mode="batch",
        cache_dir=tmp_path / "cache",
    )

    assert result["status"] == "passed"
    assert result["counts"]["selected"] == 7
    assert result["counts"]["executed"] == 7
    assert len(seen_collection) == 1
    args, req = seen_collection[0]
    path_args = [a for a in args if a.startswith("/project/tests")]
    # Directory target instead of 7 explicit file paths.
    assert path_args == ["/project/tests"], f"expected minimal directory target, got {path_args}"
    assert req["collection_files"] == sorted(scoped_files)


def test_collection_preserves_non_pattern_structural_files_and_norecursedirs(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    files = {
        "tests/test_a.py": (
            "import pytest\n"
            "pytestmark = pytest.mark.telescope(inputs=[])\n"
            "def test_a(): assert True\n"
        ),
        "tests/test_b.py": (
            "import pytest\n"
            "pytestmark = pytest.mark.telescope(inputs=[])\n"
            "def test_b(): assert True\n"
        ),
        "tests/custom_cases.py": (
            "import pytest\n"
            "pytestmark = pytest.mark.telescope(inputs=[])\n"
            "def test_custom(): assert True\n"
        ),
        "tests/build/test_in_build.py": (
            "import pytest\n"
            "pytestmark = pytest.mark.telescope(inputs=[])\n"
            "def test_in_build(): assert True\n"
        ),
    }
    _write_project(
        root,
        files,
        extra_ini='python_files = ["test_*.py", "custom_*.py"]\n',
    )

    result = controller.run(
        root,
        structural_files={
            "default": [
                "tests/build/test_in_build.py",
                "tests/custom_cases.py",
                "tests/test_a.py",
                "tests/test_b.py",
            ]
        },
        execution_mode="batch",
        cache_dir=tmp_path / "cache",
    )

    assert result["status"] == "passed"
    assert result["counts"]["selected"] == 4
    assert result["counts"]["executed"] == 4
    collected_files = sorted({row["file"] for row in result["units"]})
    assert collected_files == [
        "tests/build/test_in_build.py",
        "tests/custom_cases.py",
        "tests/test_a.py",
        "tests/test_b.py",
    ]


def test_view_registry_deduplication_across_scopes_sharing_inputs(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    _write_project(
        root,
        {
            "helper.py": "VALUE = 11\n",
            "tests/test_shared_view.py": (
                "import pytest\n"
                "from helper import VALUE\n"
                'pytestmark = pytest.mark.telescope(inputs=["helper.py"])\n'
                '@pytest.mark.telescope(inputs=["helper.py"])\n'
                "def test_one():\n"
                "    assert VALUE == 11\n"
                '@pytest.mark.telescope(inputs=["helper.py"])\n'
                "def test_two():\n"
                "    assert VALUE == 11\n"
                "def test_three():\n"
                "    assert VALUE == 11\n"
            ),
        },
    )

    calls = []
    original_for_view = frozen_registry.FrozenRegistry.for_view

    def counted_for_view(self, unit):
        calls.append(tuple(unit.inputs))
        return original_for_view(self, unit)

    monkeypatch.setattr(frozen_registry.FrozenRegistry, "for_view", counted_for_view)

    result = controller.run(
        root,
        execution_mode="batch",
        cache_dir=tmp_path / "cache",
    )

    assert result["status"] == "passed"
    assert result["counts"]["executed"] == 3
    # 3 distinct scope signatures share 1 identical view: collection (2) + planning (1) + batch pre-exec (1) = 4.
    assert len(calls) == 4, f"expected 4 for_view calls, got {len(calls)}"


def test_collection_targets_and_protocol_validation(tmp_path):
    assert controller._collection_targets([]) == []
    assert controller._collection_targets(["tests/test_a.py"]) == ["tests/test_a.py"]
    assert controller._collection_targets(["test_a.py", "test_b.py"]) == ["."]
    assert controller._collection_targets(
        ["tests/test_a.py", "tests/test_b.py", "tests/sub/test_c.py"]
    ) == ["tests"]
    assert controller._collection_targets(["a/test_1.py", "b/test_2.py", "b/test_3.py"]) == [
        "a/test_1.py",
        "b",
    ]


def test_directory_collection_preserves_module_level_collection_skip(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _write_project(
        root,
        {
            "tests/test_ok.py": (
                "import pytest\n"
                "pytestmark = pytest.mark.telescope(inputs=[])\n"
                "def test_ok(): assert True\n"
            ),
            "tests/test_skip_mod.py": (
                "import pytest\n"
                "pytestmark = pytest.mark.telescope(inputs=[])\n"
                'pytest.skip("module skipped", allow_module_level=True)\n'
                "def test_never(): assert False\n"
            ),
        },
    )

    result = controller.run(
        root,
        execution_mode="batch",
        cache_dir=tmp_path / "cache",
    )

    assert result["status"] == "passed"
    assert result["counts"]["executed"] == 1
    skip_files = [row["file"] for row in result["collection"]["skips"]]
    assert skip_files == ["tests/test_skip_mod.py"]
