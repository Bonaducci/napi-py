"""Subprocess helpers that let Ctrl+C stop active child processes."""

from __future__ import annotations

import subprocess
from threading import Event, Lock
from typing import Any

_CANCEL_REQUESTED = Event()
_ACTIVE_PROCESSES: set[subprocess.Popen[Any]] = set()
_ACTIVE_PROCESSES_LOCK = Lock()


class ProcessCancellationRequested(BaseException):
    """Raised when a new subprocess is requested after cancellation."""


def reset_subprocess_cancellation() -> None:
    _CANCEL_REQUESTED.clear()


def check_cancellation_requested() -> None:
    if _CANCEL_REQUESTED.is_set():
        raise ProcessCancellationRequested("Operation cancelled")


def wait_for_cancellation(timeout: float) -> bool:
    return _CANCEL_REQUESTED.wait(timeout)


def _terminate_process(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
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
    input: str | bytes | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    check_cancellation_requested()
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
