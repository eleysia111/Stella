from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


def load_runner():
    path = Path(__file__).resolve().parents[1] / "run_tests.py"
    spec = importlib.util.spec_from_file_location("backend_test_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_runner_returns_timeout_exit_code(monkeypatch, capsys):
    runner = load_runner()
    monkeypatch.setattr(runner, "TIMEOUT_SECONDS", 2)

    def timeout(*args, **kwargs):
        assert kwargs["timeout"] == 2
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(runner.subprocess, "run", timeout)

    assert runner.main() == 124
    assert capsys.readouterr().err == "pytest exceeded the 2s wall-clock limit\n"


@pytest.mark.parametrize("exit_code", [0, 1, 2, 5])
def test_runner_preserves_pytest_selection_and_exit_status(monkeypatch, capsys, exit_code):
    runner = load_runner()
    monkeypatch.setattr(runner.sys, "argv", ["run_tests.py", "tests", "-q", "--durations=15"])
    clock = iter([100.0, 312.5])
    monkeypatch.setattr(runner.time, "perf_counter", lambda: next(clock))

    def run(command, **kwargs):
        assert command == [runner.sys.executable, "-m", "pytest", "-p", "xdist", "-n", "auto",
                           "tests", "-q", "--durations=15"]
        assert kwargs == {"cwd": Path(runner.__file__).resolve().parent,
                          "timeout": 300, "check": False}
        return SimpleNamespace(returncode=exit_code)

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.main() == exit_code
    assert capsys.readouterr().out == "pytest wall-clock: 212.50s (limit 300s)\n"


def test_runner_can_validate_master_without_changing_its_files(monkeypatch, tmp_path):
    runner = load_runner()
    backend = tmp_path / "master" / "backend"
    backend.mkdir(parents=True)
    monkeypatch.setattr(runner.sys, "argv", ["run_tests.py", "-q"])

    def run(command, **kwargs):
        assert kwargs["cwd"] == backend
        assert command == [runner.sys.executable, "-m", "pytest", "-p", "xdist", "-n", "auto", "-q"]
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.main(backend_dir=backend) == 0


@pytest.mark.parametrize("passes", [True, False])
def test_real_pytest_child_uses_target_directory_and_preserves_failure(monkeypatch, tmp_path, passes):
    runner = load_runner()
    target, decoy = tmp_path / "master-backend", tmp_path / "worktree-backend"
    target.mkdir()
    decoy.mkdir()
    (target / "origin_probe.py").write_text("VALUE = 'master'\n", encoding="utf-8")
    (decoy / "origin_probe.py").write_text("VALUE = 'wrong-tree'\n", encoding="utf-8")
    (target / "test_origin.py").write_text(
        "from pathlib import Path\nimport origin_probe\n"
        "def test_origin():\n"
        "    assert origin_probe.VALUE == 'master'\n"
        "    Path('selected.txt').write_text(origin_probe.VALUE)\n"
        f"    assert {passes!r}\n", encoding="utf-8")
    monkeypatch.chdir(decoy)
    monkeypatch.setenv("PYTHONPATH", str(decoy))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    monkeypatch.setenv("PYTEST_ADDOPTS", "")
    # -n 0 loads xdist but starts no worker process: the real child stays well inside its
    # 15 s budget even when the full suite is running on every core (the default is covered above).
    monkeypatch.setattr(runner.sys, "argv", ["run_tests.py", "-p", "xdist", "-n", "0", "-q", "--import-mode=importlib"])
    monkeypatch.setattr(runner, "TIMEOUT_SECONDS", 15)
    assert runner.main(backend_dir=target) == (0 if passes else 1)
    assert (target / "selected.txt").read_text() == "master"
    assert not (decoy / "selected.txt").exists()


@pytest.mark.parametrize("args,expected", [
    (["-q"], ["-p", "xdist", "-n", "auto", "-q"]),
    (["-n", "4", "-q"], ["-n", "4", "-q"]),
    (["-n0"], ["-n0"]),
    (["--numprocesses=2"], ["--numprocesses=2"]),
    (["--no-header", "-p", "no:cacheprovider"], ["-p", "xdist", "-n", "auto", "--no-header", "-p", "no:cacheprovider"]),
])
def test_runner_adds_parallel_workers_unless_a_count_was_chosen(args, expected):
    """v1.1.2: the full suite runs once, spread over pytest-xdist workers."""
    assert load_runner()._pytest_args(args) == expected
