"""Subprocess helpers that let Ctrl+C stop active child processes."""

from __future__ import annotations

import os
import subprocess
from threading import Event, Lock
import time
from typing import Any, Sequence

_CANCEL_REQUESTED = Event()
_ACTIVE_PROCESSES: set[subprocess.Popen[Any]] = set()
_ACTIVE_PROCESSES_LOCK = Lock()
PROCESS_WATCHDOG_POLL_INTERVAL_SECONDS = 2.0


class ProcessCancellationRequested(BaseException):
    """Raised when a new subprocess is requested after cancellation."""


def reset_subprocess_cancellation() -> None:
    _CANCEL_REQUESTED.clear()


def check_cancellation_requested() -> None:
    if _CANCEL_REQUESTED.is_set():
        raise ProcessCancellationRequested("Operation cancelled")


def wait_for_cancellation(timeout: float) -> bool:
    return _CANCEL_REQUESTED.wait(timeout)


def terminate_process_tree(pid: int) -> bool:
    if os.name != "nt":
        return False
    try:
        result = subprocess.run(
            ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _process_tree_metrics(pid: int) -> dict[int, tuple[float, int, int]]:
    try:
        import psutil  # type: ignore[import-untyped]
    except ImportError:
        return {}

    try:
        processes = [psutil.Process(pid), *psutil.Process(pid).children(recursive=True)]
    except psutil.Error:
        return {}

    metrics: dict[int, tuple[float, int, int]] = {}
    for process in processes:
        try:
            cpu_times = process.cpu_times()
            cpu_seconds = cpu_times.user + cpu_times.system
            try:
                io = process.io_counters()
                read_activity = io.read_count + io.read_bytes
                write_activity = io.write_count + io.write_bytes
            except (psutil.Error, NotImplementedError):
                read_activity = 0
                write_activity = 0
            metrics[process.pid] = (cpu_seconds, read_activity, write_activity)
        except psutil.Error:
            continue
    return metrics


def _watched_file_state(paths: Sequence[str]) -> tuple[tuple[str, int | None, int | None], ...]:
    state: list[tuple[str, int | None, int | None]] = []
    for file_path in paths:
        try:
            metadata = os.stat(file_path)
            state.append((file_path, metadata.st_size, metadata.st_mtime_ns))
        except OSError:
            state.append((file_path, None, None))
    return tuple(state)


def _process_tree_made_progress(
    previous: dict[int, tuple[float, int, int]],
    current: dict[int, tuple[float, int, int]],
) -> bool:
    return any(
        pid not in previous or any(current_value > previous[pid][index] for index, current_value in enumerate(values))
        for pid, values in current.items()
    )


def _terminate_process(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    if terminate_process_tree(process.pid):
        try:
            process.wait(timeout=1)
            return
        except subprocess.TimeoutExpired:
            pass
    try:
        process.terminate()
        process.wait(timeout=1)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
            process.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass


def cancel_active_subprocesses() -> None:
    _CANCEL_REQUESTED.set()
    with _ACTIVE_PROCESSES_LOCK:
        processes = list(_ACTIVE_PROCESSES)
    for process in processes:
        _terminate_process(process)


def run_interruptible(
    args: Any,
    *,
    check: bool = False,
    timeout: float | None = None,
    idle_timeout: float | None = None,
    watch_paths: Sequence[str] = (),
    input: str | bytes | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    check_cancellation_requested()
    if idle_timeout is not None:
        if idle_timeout <= 0:
            raise ValueError("idle_timeout must be positive")
        if input is not None:
            raise ValueError("input cannot be used with the progress watchdog")
    if kwargs.pop("capture_output", False):
        if kwargs.get("stdout") is not None or kwargs.get("stderr") is not None:
            raise ValueError("stdout and stderr arguments may not be used with capture_output")
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    if input is not None:
        if kwargs.get("stdin") is not None:
            raise ValueError("stdin and input arguments may not both be used")
        kwargs["stdin"] = subprocess.PIPE

    process = subprocess.Popen(args, **kwargs)
    with _ACTIVE_PROCESSES_LOCK:
        _ACTIVE_PROCESSES.add(process)
    try:
        if _CANCEL_REQUESTED.is_set():
            _terminate_process(process)
        if idle_timeout is None:
            try:
                stdout, stderr = process.communicate(input=input, timeout=timeout)
            except subprocess.TimeoutExpired as error:
                _terminate_process(process)
                stdout, stderr = process.communicate()
                raise subprocess.TimeoutExpired(
                    args,
                    error.timeout,
                    output=stdout if stdout is not None else error.output,
                    stderr=stderr if stderr is not None else error.stderr,
                ) from None
        else:
            started_at = time.monotonic()
            last_progress_at = started_at
            previous_files = _watched_file_state(watch_paths)
            previous_metrics = _process_tree_metrics(process.pid)
            pending_input = input
            while True:
                now = time.monotonic()
                elapsed = now - started_at
                idle_elapsed = now - last_progress_at
                if timeout is not None and elapsed >= timeout:
                    timed_out_after = timeout
                elif idle_elapsed >= idle_timeout:
                    timed_out_after = idle_timeout
                else:
                    timed_out_after = None

                if timed_out_after is not None:
                    _terminate_process(process)
                    stdout, stderr = process.communicate()
                    raise subprocess.TimeoutExpired(args, timed_out_after, output=stdout, stderr=stderr)

                poll_timeout = PROCESS_WATCHDOG_POLL_INTERVAL_SECONDS
                if timeout is not None:
                    poll_timeout = min(poll_timeout, max(0.01, timeout - elapsed))
                poll_timeout = min(poll_timeout, max(0.01, idle_timeout - idle_elapsed))
                try:
                    stdout, stderr = process.communicate(input=pending_input, timeout=poll_timeout)
                    break
                except subprocess.TimeoutExpired:
                    pending_input = None
                    current_files = _watched_file_state(watch_paths)
                    current_metrics = _process_tree_metrics(process.pid)
                    if current_files != previous_files or _process_tree_made_progress(
                        previous_metrics, current_metrics
                    ):
                        last_progress_at = time.monotonic()
                    previous_files = current_files
                    previous_metrics = current_metrics
    except BaseException:
        _terminate_process(process)
        process.communicate()
        raise
    finally:
        with _ACTIVE_PROCESSES_LOCK:
            _ACTIVE_PROCESSES.discard(process)

    result = subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
    if _CANCEL_REQUESTED.is_set():
        raise ProcessCancellationRequested("Subprocess cancelled")
    if check:
        result.check_returncode()
    return result
