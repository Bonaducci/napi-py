import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import napi.subprocess_utils as subprocess_utils


def test_terminate_process_tree_uses_taskkill_on_windows(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess_utils, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(subprocess_utils.subprocess, "run", fake_run)

    assert subprocess_utils.terminate_process_tree(1234)
    assert calls == [
        (
            ["taskkill.exe", "/PID", "1234", "/T", "/F"],
            {
                "check": False,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "timeout": 5,
            },
        )
    ]


def test_watchdog_resets_when_watched_output_changes(tmp_path, monkeypatch):
    subprocess_utils.reset_subprocess_cancellation()
    monkeypatch.setattr(subprocess_utils, "PROCESS_WATCHDOG_POLL_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(subprocess_utils, "_process_tree_metrics", lambda _pid: {})
    output_path = tmp_path / "aligned.srt"
    script = (
        "import pathlib,sys,time; p=pathlib.Path(sys.argv[1]); "
        "[(time.sleep(0.1), p.open('a').write('progress')) for _ in range(4)]"
    )

    try:
        result = subprocess_utils.run_interruptible(
            [sys.executable, "-c", script, str(output_path)],
            check=True,
            idle_timeout=0.18,
            watch_paths=[str(output_path)],
        )
    finally:
        subprocess_utils.reset_subprocess_cancellation()

    assert result.returncode == 0
    assert output_path.read_text() == "progress" * 4


def test_watchdog_resets_when_process_tree_activity_advances(monkeypatch):
    subprocess_utils.reset_subprocess_cancellation()
    monkeypatch.setattr(subprocess_utils, "PROCESS_WATCHDOG_POLL_INTERVAL_SECONDS", 0.02)
    activity = 0

    def increasing_metrics(pid):
        nonlocal activity
        activity += 1
        return {pid: (float(activity), activity, activity)}

    monkeypatch.setattr(subprocess_utils, "_process_tree_metrics", increasing_metrics)
    try:
        result = subprocess_utils.run_interruptible(
            [sys.executable, "-c", "import time; time.sleep(0.2)"],
            check=True,
            idle_timeout=0.08,
        )
    finally:
        subprocess_utils.reset_subprocess_cancellation()

    assert result.returncode == 0


def test_watchdog_terminates_process_after_inactivity(monkeypatch):
    subprocess_utils.reset_subprocess_cancellation()
    monkeypatch.setattr(subprocess_utils, "PROCESS_WATCHDOG_POLL_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(subprocess_utils, "_process_tree_metrics", lambda pid: {pid: (0.0, 0, 0)})
    processes = []
    popen = subprocess.Popen

    def track_process(*args, **kwargs):
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(subprocess_utils.subprocess, "Popen", track_process)
    try:
        try:
            subprocess_utils.run_interruptible(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                idle_timeout=0.1,
            )
        except subprocess.TimeoutExpired as error:
            assert error.timeout == 0.1
        else:
            raise AssertionError("Expected the watchdog to time out an idle process")
    finally:
        subprocess_utils.reset_subprocess_cancellation()

    assert processes and processes[0].poll() is not None


def test_cancellation_terminates_running_subprocess():
    subprocess_utils.reset_subprocess_cancellation()
    failures = []

    def run_child():
        try:
            subprocess_utils.run_interruptible(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except subprocess_utils.ProcessCancellationRequested as error:
            failures.append(error)

    worker = threading.Thread(target=run_child)
    try:
        worker.start()
        deadline = time.monotonic() + 5
        while not subprocess_utils._ACTIVE_PROCESSES and time.monotonic() < deadline:
            time.sleep(0.01)

        assert subprocess_utils._ACTIVE_PROCESSES
        subprocess_utils.cancel_active_subprocesses()
        worker.join(timeout=2)

        assert not worker.is_alive()
        assert len(failures) == 1
    finally:
        subprocess_utils.cancel_active_subprocesses()
        if worker.is_alive():
            worker.join(timeout=2)
        subprocess_utils.reset_subprocess_cancellation()
