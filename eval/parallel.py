"""Running tasks on a thread pool so that Ctrl+C stops the command."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any


def run_all(tasks: Sequence[Callable[[], Any]], workers: int) -> None:
    """Run the tasks on `workers` threads; raise the first exception that one of them raised.

    On Windows a wait without a timeout does not see Ctrl+C, so the wait is renewed every half second. On Ctrl+C
    the tasks not yet started are dropped and KeyboardInterrupt goes on to the caller. A thread inside a task cannot
    be stopped: the caller ends the process.
    """
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = [pool.submit(task) for task in tasks]
    try:
        while wait(futures, timeout=0.5).not_done:
            pass
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown()
    for future in futures:
        future.result()
