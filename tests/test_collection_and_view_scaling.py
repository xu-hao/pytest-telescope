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


def test_collection_targets_edge_cases():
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
    # Directory with an excluded test*/conftest.py must not become a directory target.
    assert controller._collection_targets(
        ["tests/test_a.py", "tests/test_b.py"],
        view_inputs=["tests/test_a.py", "tests/test_b.py", "tests/test_fixtures/conftest.py"],
    ) == ["tests/test_a.py", "tests/test_b.py"]
    # Nested non-test* subdir conftest prevents collapsing into parent `tests`.
    assert controller._collection_targets(
        ["tests/test_a.py", "tests/test_b.py", "tests/sub/test_1.py", "tests/sub/test_2.py"],
        view_inputs=["tests/sub/conftest.py"],
    ) == ["tests/sub", "tests/test_a.py", "tests/test_b.py"]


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


def test_directory_target_avoids_importing_excluded_test_subdir_conftest(tmp_path):
    """Blocking 1a: an excluded test*/conftest.py in the frozen view must never be imported."""
    root = tmp_path / "proj"
    root.mkdir()
    _write_project(
        root,
        {
            "tests/test_fixtures/conftest.py": (
                'raise RuntimeError("excluded test_fixtures/conftest.py must not be imported")\n'
            ),
            "tests/test_fixtures/data.txt": "hello\n",
            "tests/test_a.py": (
                "import pytest\n"
                'pytestmark = pytest.mark.telescope(inputs=["tests/test_fixtures"])\n'
                "def test_a(): assert True\n"
            ),
            "tests/test_b.py": (
                "import pytest\n"
                "pytestmark = pytest.mark.telescope(inputs=[])\n"
                "def test_b(): assert True\n"
            ),
        },
    )

    result = controller.run(
        root,
        structural_files={"default": ["tests/test_a.py", "tests/test_b.py"]},
        execution_mode="batch",
        cache_dir=tmp_path / "cache",
    )

    assert result["status"] == "passed"
    assert result["counts"]["executed"] == 2


def test_nested_subdir_conftest_still_runs_initial_conftest_hooks(tmp_path):
    """Blocking 1b: nested non-test* subdir conftest must still load as an initial conftest."""
    root = tmp_path / "proj"
    root.mkdir()
    _write_project(
        root,
        {
            "tests/sub/conftest.py": (
                "def pytest_addoption(parser):\n"
                '    parser.addini("custom_nested_flag", "nested ini option", default="ok")\n'
            ),
            "tests/sub/test_one.py": (
                "import pytest\n"
                'pytestmark = pytest.mark.telescope(inputs=["tests/sub/conftest.py"])\n'
                "def test_one(pytestconfig):\n"
                '    assert pytestconfig.getini("custom_nested_flag") == "ok"\n'
            ),
            "tests/sub/test_two.py": (
                "import pytest\n"
                'pytestmark = pytest.mark.telescope(inputs=["tests/sub/conftest.py"])\n'
                "def test_two(pytestconfig):\n"
                '    assert pytestconfig.getini("custom_nested_flag") == "ok"\n'
            ),
            "tests/test_top_a.py": (
                "import pytest\n"
                "pytestmark = pytest.mark.telescope(inputs=[])\n"
                "def test_top_a(): assert True\n"
            ),
            "tests/test_top_b.py": (
                "import pytest\n"
                "pytestmark = pytest.mark.telescope(inputs=[])\n"
                "def test_top_b(): assert True\n"
            ),
        },
    )

    result = controller.run(
        root,
        execution_mode="batch",
        cache_dir=tmp_path / "cache",
    )

    assert result["status"] == "passed"
    assert result["counts"]["executed"] == 4


def test_conftest_tryfirst_ignore_collect_cannot_drop_or_sneak_files(tmp_path):
    """Blocking 2a & 2b: conftest tryfirst pytest_ignore_collect cannot omit declared or add undeclared files."""
    root = tmp_path / "proj"
    root.mkdir()
    _write_project(
        root,
        {
            "tests/conftest.py": (
                "import pytest\n"
                "@pytest.hookimpl(tryfirst=True)\n"
                "def pytest_ignore_collect(collection_path, config):\n"
                '    if collection_path.name == "test_b.py":\n'
                "        return True\n"
                '    if collection_path.name == "test_sneaky.py":\n'
                "        return False\n"
                "    return None\n"
            ),
            "tests/test_sneaky.py": (
                "SNEAKY = 1\n"
                "def test_should_never_run():\n"
                '    raise AssertionError("sneaky undeclared sibling ran")\n'
            ),
            "tests/test_a.py": (
                "import pytest\n"
                'pytestmark = pytest.mark.telescope(inputs=["tests/conftest.py", "tests/test_sneaky.py"])\n'
                "def test_a(): assert True\n"
            ),
            "tests/test_b.py": (
                "import pytest\n"
                'pytestmark = pytest.mark.telescope(inputs=["tests/conftest.py"])\n'
                "def test_b(): assert True\n"
            ),
        },
    )

    result = controller.run(
        root,
        structural_files={"default": ["tests/test_a.py", "tests/test_b.py"]},
        execution_mode="batch",
        cache_dir=tmp_path / "cache",
    )

    assert result["status"] == "passed"
    assert result["counts"]["selected"] == 2
    assert result["counts"]["executed"] == 2
    assert sorted({row["file"] for row in result["units"]}) == [
        "tests/test_a.py",
        "tests/test_b.py",
    ]


def test_collection_files_protocol_rejects_noncanonical_paths(tmp_path):
    """Non-blocking 1: sandbox.execute rejects noncanonical, duplicate, or empty collection_files."""
    import pytest

    from pytest_telescope.model import InfrastructureError

    box = sandbox.Sandbox("/stand-in/bwrap", "/usr/bin/python3", (), "/usr/bin", "a" * 64, {})
    bad_values = [
        [],
        ["."],
        ["./tests/test_a.py"],
        ["tests//test_a.py"],
        ["tests/test_a.py/"],
        ["../escape.py"],
        ["/abs/test_a.py"],
        ["tests/test_a.py", "tests/test_a.py"],
        ["tests/test_\x01a.py"],
        [{}],
        "tests/test_a.py",
    ]
    with sandbox.invocation(tmp_path) as inv_dir:
        frozen = inv_dir / "project"
        frozen.mkdir()
        for bad in bad_values:
            with pytest.raises(InfrastructureError, match="collection file scope"):
                sandbox.execute(
                    box,
                    frozen,
                    [],
                    {},
                    5,
                    root=tmp_path,
                    invocation_directory=inv_dir,
                    request={
                        "mode": "collection",
                        "registry": [],
                        "selectors": [],
                        "context_id": "b" * 64,
                        "collection_files": bad,
                    },
                )


def test_scoped_planning_groups_inventory_linearly_per_file(tmp_path, monkeypatch):
    """Non-blocking 3: inventory entries are pre-grouped in O(N) instead of calling _file_digest O(F*N)."""
    root = tmp_path / "proj"
    root.mkdir()
    files = {
        f"tests/test_m{i}.py": (
            "import pytest\n"
            "pytestmark = pytest.mark.telescope(inputs=[])\n"
            f"def test_m{i}(): assert True\n"
        )
        for i in range(4)
    }
    _write_project(root, files)

    def forbidden_file_digest(*args, **kwargs):
        raise AssertionError("O(F*N) _file_digest scan should not be called by controller.run")

    monkeypatch.setattr(controller, "_file_digest", forbidden_file_digest)

    result = controller.run(
        root,
        execution_mode="batch",
        cache_dir=tmp_path / "cache",
    )

    assert result["status"] == "passed"
    assert result["counts"]["executed"] == 4
