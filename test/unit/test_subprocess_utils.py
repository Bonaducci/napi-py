import subprocess
import sys
import threading
import time

import napi.subprocess_utils as subprocess_utils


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
