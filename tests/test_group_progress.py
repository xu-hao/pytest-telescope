"""Live group progress on stderr: counts, percentages, prompt flushing and clean stdout.

The live controls run real subprocesses, one of them with real Bubblewrap sandboxes. A
running test blocks until this process has read the earlier group's line from a redirected
log, so they fail, instead of merely slowing down, when progress is buffered until exit.
"""

import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from pytest_telescope import controller, sandbox

LINE = re.compile(r"pytest-telescope: \[(\d+)/(\d+) (\d+)%\] group (\w+)")


def parse(text):
    """Every stderr line as (completed, total, percent, outcome); any other line fails."""
    matches = [LINE.fullmatch(line) for line in text.splitlines()]
    assert all(matches), text
    return [(int(m[1]), int(m[2]), int(m[3]), m[4]) for m in matches]


@contextlib.contextmanager
def released_by(path, expected):
    """Serve one loopback connection, answered only once `expected` is in the log.

    `seen` records it only when the waiting test confirms the answer: a line that appears
    after that test gave up, such as one released at exit, was not live.
    """
    with socket.create_server(("127.0.0.1", 0)) as server:
        seen, finished = [], threading.Event()
        server.settimeout(0.1)

        def serve():
            while not finished.is_set():
                try:
                    connection, _ = server.accept()
                except TimeoutError:
                    continue
                with connection:
                    while not finished.is_set():
                        if path.exists() and expected in path.read_text():
                            with contextlib.suppress(OSError):
                                connection.sendall(b"go")
                                connection.settimeout(10)
                                if connection.recv(2) == b"ok":
                                    seen.append(expected)
                            return
                        time.sleep(0.02)

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            yield server.getsockname()[1], seen
        finally:
            finished.set()
            thread.join()


def waiting_test(port, *, decorator=""):
    return (
        "import socket\n"
        "import pytest\n"
        f"{decorator}"
        "def test_waits():\n"
        f"    with socket.create_connection(('127.0.0.1', {port}), timeout=20) as link:\n"
        "        link.settimeout(20)\n"
        "        assert link.recv(2) == b'go'\n"
        "        link.sendall(b'ok')\n"
    )


def cli(root, *command, stderr, preexec_fn=None):
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    with subprocess.Popen(
        [sys.executable, "-m", *command],
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=stderr,
        text=True,
        start_new_session=True,
        preexec_fn=preexec_fn,
    ) as process:
        try:
            stdout, _ = process.communicate(timeout=90)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
    return process.returncode, stdout


def ordinary_suites(root, tests):
    """One wholly ordinary suite, hence one group, for each named test source."""
    text = "[tool.pytest_telescope.dependency_graph]\nenabled = false\n"
    for name, source in tests.items():
        (root / name).mkdir(parents=True)
        (root / name / f"test_{name}.py").write_text(source)
        text += f'[tool.pytest_telescope.suites.{name}]\nroot = "."\ntest_roots = ["{name}"]\n'
    (root / "pyproject.toml").write_text(text)


COMMANDS = pytest.mark.parametrize(
    "command",
    [("pytest_telescope", "run"), ("pytest", "--telescope")],
    ids=["cli", "pytest-adapter"],
)
PASSES = "def test_passes(): pass\n"
FAILS = "def test_fails(): assert False\n"


def test_counts_cover_executed_and_reused_groups(machines, monkeypatch, capsys):
    monkeypatch.chdir(machines("project", count=3))
    assert controller.main(["run"]) == 0
    cold = capsys.readouterr()
    assert parse(cold.err) == [
        (1, 3, 33, "executed"),
        (2, 3, 66, "executed"),
        (3, 3, 100, "executed"),
    ]
    assert json.loads(cold.out)["counts"]["executed"] == 3

    # Losing one record leaves two hits, reported first, and one group to execute.
    record = next(Path(".pytest-telescope/cache").glob("*.json"))
    record.unlink()
    assert controller.main(["run"]) == 0
    mixed = capsys.readouterr()
    assert parse(mixed.err) == [
        (1, 3, 33, "reused"),
        (2, 3, 66, "reused"),
        (3, 3, 100, "executed"),
    ]
    assert json.loads(mixed.out)["counts"]["reused"] == 2

    assert controller.main(["run"]) == 0
    warm = capsys.readouterr()
    assert [row[3] for row in parse(warm.err)] == ["reused"] * 3


def test_python_api_and_collect_only_are_silent(machines, monkeypatch, capsys):
    root = machines("project", count=2)
    assert controller.run(root)["status"] == "passed"
    monkeypatch.chdir(root)
    assert controller.main(["run", "--collect-only"]) == 0
    assert capsys.readouterr().err == ""


def test_scoped_and_ordinary_groups_stream_to_a_redirected_log(tmp_path):
    root, log = tmp_path / "project", tmp_path / "run.log"
    (root / "tests").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        '[tool.pytest_telescope]\ntest_roots = ["tests"]\n'
        "[tool.pytest_telescope.dependency_graph]\nenabled = false\n"
    )
    scope = "@pytest.mark.telescope(inputs=[])\n"
    (root / "tests/test_a_ordinary.py").write_text(PASSES)
    (root / "tests/test_b_scoped.py").write_text(f"import pytest\n{scope}{PASSES}")
    with released_by(log, "[2/3 66%]") as (port, seen):
        (root / "tests/test_c_waits.py").write_text(waiting_test(port, decorator=scope))
        with log.open("w") as stream:
            code, stdout = cli(root, "pytest_telescope", "run", stderr=stream)
    report = json.loads(stdout)
    assert seen == ["[2/3 66%]"]
    assert (code, report["status"]) == (0, "passed"), report
    assert parse(log.read_text()) == [
        (1, 3, 33, "executed"),
        (2, 3, 66, "executed"),
        (3, 3, 100, "executed"),
    ]

    with log.open("w") as stream:
        code, stdout = cli(root, "pytest_telescope", "run", stderr=stream)
    assert code == 0 and json.loads(stdout)["route_counts"]["scoped"]["reused"] == 2
    assert parse(log.read_text()) == [
        (1, 3, 33, "executed"),
        (2, 3, 66, "reused"),
        (3, 3, 100, "reused"),
    ]


@COMMANDS
def test_ordinary_groups_stream_to_a_redirected_log(tmp_path, command):
    root, log = tmp_path / "project", tmp_path / "run.log"
    with released_by(log, "[1/2 50%]") as (port, seen):
        ordinary_suites(root, {"first": FAILS, "second": waiting_test(port)})
        with log.open("w") as stream:
            code, stdout = cli(root, *command, stderr=stream)
    assert seen == ["[1/2 50%]"]
    assert (code, json.loads(stdout)["status"]) == (1, "failed")
    assert parse(log.read_text()) == [(1, 2, 50, "failed"), (2, 2, 100, "executed")]


@pytest.fixture(params=["broken-pipe", "full-device"])
def unwritable(request):
    if request.param == "full-device":
        descriptor = os.open("/dev/full", os.O_WRONLY)
    else:
        reader, descriptor = os.pipe()
        os.close(reader)
    yield descriptor
    os.close(descriptor)


@COMMANDS
def test_unwritable_stderr_changes_neither_result_nor_exit_status(tmp_path, unwritable, command):
    root = tmp_path / "project"
    ordinary_suites(root, {"first": PASSES, "second": PASSES})
    code, stdout = cli(root, *command, stderr=unwritable)
    assert (code, json.loads(stdout)["status"]) == (0, "passed")


def test_closed_stderr_keeps_progress_out_of_stdout(tmp_path):
    root = tmp_path / "project"
    ordinary_suites(root, {"first": PASSES})
    code, stdout = cli(root, "pytest_telescope", "run", stderr=None, preexec_fn=lambda: os.close(2))
    assert (code, json.loads(stdout)["status"]) == (0, "passed")


def test_full_nonblocking_pipe_drops_lines_without_ending_progress(monkeypatch):
    reader, writer = os.pipe()
    with open(reader, "rb", buffering=0) as source, open(writer, "w") as stream:
        os.set_blocking(writer, False)
        filled = 0
        with contextlib.suppress(BlockingIOError):
            while True:
                filled += os.write(writer, b"x" * 4096)
        monkeypatch.setattr(sys, "stderr", stream)
        report = controller.GroupProgress()
        report(1, 2, "executed")
        while filled:
            filled -= len(source.read(filled))
        report(2, 2, "executed")
        assert parse(source.read(4096).decode()) == [(2, 2, 100, "executed")]


def test_cancelled_and_unstarted_groups_are_not_counted(machines, monkeypatch, capsys):
    monkeypatch.chdir(machines("project", count=4))
    passes = sandbox.execute

    def execute(box, frozen, arguments, *args, **kwargs):
        if kwargs["request"]["mode"] != "collection":
            if arguments[-1].endswith("test_1.py"):
                assert kwargs["cancellation"].wait(30)
                raise sandbox.InvocationInterrupted("synthetic interruption")
            if arguments[-1].endswith("test_2.py"):
                raise sandbox.CleanupError("synthetic cleanup failure")
        return passes(box, frozen, arguments, *args, **kwargs)

    monkeypatch.setattr(sandbox, "execute", execute)
    assert controller.main(["run", "--workers", "2"]) == 3
    captured = capsys.readouterr()
    groups = json.loads(captured.out)["groups"]
    assert [group["stop_reason"] == "cancelled" for group in groups] == [False, True, False, True]
    assert parse(captured.err) == [(1, 4, 25, "executed"), (2, 4, 50, "infrastructure_error")]
