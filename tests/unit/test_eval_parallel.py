from __future__ import annotations

import _thread
import threading
import time

import pytest

from eval.parallel import run_all


def test_run_all_stops_on_ctrl_c_and_drops_the_tasks_not_started():
    started = []
    release = threading.Event()

    def task(i):
        started.append(i)
        release.wait(10)

    # What Ctrl+C does: the interrupt is raised in the main thread once it runs Python code again.
    threading.Timer(0.2, _thread.interrupt_main).start()
    began = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        run_all([lambda i=i: task(i) for i in range(6)], workers=2)
    waited = time.monotonic() - began
    release.set()
    time.sleep(0.3)  # a task that was not dropped would start now

    assert waited < 5
    assert sorted(started) == [0, 1]


def test_run_all_raises_what_a_task_raised():
    done = []
    with pytest.raises(ZeroDivisionError):
        run_all([lambda: 1 / 0, lambda: done.append(1)], workers=1)
    assert done == [1]
