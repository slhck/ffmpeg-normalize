"""
Process several files in parallel with the `jobs` option.

Each worker inherits the caller's context, including the ffmpeg environment.
"""

from __future__ import annotations

import logging
import subprocess
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar, copy_context
from itertools import islice
from threading import Lock
from typing import TYPE_CHECKING, Any, Callable, Iterator

from ._errors import FFmpegNormalizeError

if TYPE_CHECKING:
    from ffmpeg_progress_yield import FfmpegProgress

    from ._media_file import MediaFile

current_file: ContextVar[str | None] = ContextVar("current_file", default=None)
running_processes: ContextVar[RunningProcesses | None] = ContextVar(
    "running_processes", default=None
)


def add_file_name(record: logging.LogRecord) -> bool:
    """
    Add the current file path to log messages that do not already include it.

    Attach this filter to each logger that reports progress or errors for
    parallel jobs. Child loggers do not inherit their parent's filters.
    """
    name = current_file.get()
    if name is not None:
        message = record.getMessage()
        if name not in message:
            record.msg = f"{name}: {message}"
            record.args = None
    return True


class RunningProcesses:
    """Track the ffmpeg processes that need to stop when a run is interrupted."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._processes: set[subprocess.Popen[bytes]] = set()
        self._stopped = False

    def track(self, ff: FfmpegProgress, progress: Iterator[float]) -> Iterator[float]:
        """
        Track the process while reporting its progress.

        Args:
            ff (FfmpegProgress): The ffmpeg command to monitor.
            progress (Iterator[float]): Reading the first value starts the process.

        Yields:
            float: Progress percentage

        Raises:
            FFmpegNormalizeError: If the run was stopped
        """
        process: subprocess.Popen[bytes] | None = None
        self._check_stopped()
        with ExitStack() as stack:
            for percentage in progress:
                if process is None and ff.process is not None:
                    process = ff.process
                    stack.enter_context(self.watch(process))
                yield percentage

    @contextmanager
    def watch(self, process: subprocess.Popen[bytes]) -> Iterator[None]:
        """
        Register a process with stop() and terminate it if still running on exit.

        Args:
            process (subprocess.Popen[bytes]): A running ffmpeg process.

        Raises:
            FFmpegNormalizeError: If the run was stopped
        """
        try:
            with self._lock:
                self._processes.add(process)
            # stop() may have run while the process was being started
            self._check_stopped()
            yield
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            with self._lock:
                self._processes.discard(process)

    def _check_stopped(self) -> None:
        with self._lock:
            if self._stopped:
                raise FFmpegNormalizeError("Processing interrupted.")

    def stop(self) -> None:
        """Kill tracked processes and reject new work."""
        with self._lock:
            self._stopped = True
            for process in self._processes:
                process.kill()


def run_parallel(
    func: Callable[[int, MediaFile], None],
    media_files: list[MediaFile],
    jobs: int,
    on_done: Callable[[MediaFile, Future[None]], None],
) -> None:
    """
    Submit files in input order and process up to `jobs` at once.

    On interruption, stop active ffmpeg processes and leave pending files
    unprocessed.

    Args:
        func (Callable[[int, MediaFile], None]): Function to call with the index and the file
        media_files (list[MediaFile]): Files in submission order
        jobs (int): Maximum number of files to process at the same time
        on_done (Callable[[MediaFile, Future[None]], None]): Callback that runs
            in the calling thread as each file finishes.
    """
    processes = RunningProcesses()

    def run(index: int, media_file: MediaFile) -> None:
        current_file.set(media_file.input_file)
        running_processes.set(processes)
        func(index, media_file)

    queue = enumerate(media_files)
    running: dict[Future[Any], MediaFile] = {}
    pool = ThreadPoolExecutor(max_workers=jobs)
    try:
        while True:
            # Ctrl-C can stop ffmpeg before the main thread handles it. Keep
            # pending files out of the pool so workers cannot start them.
            for index, media_file in islice(queue, jobs - len(running)):
                future = pool.submit(copy_context().run, run, index, media_file)
                running[future] = media_file
            if not running:
                break
            # The timeout is for Windows, where Ctrl-C does not interrupt waiting
            done, _ = wait(running, timeout=0.5, return_when=FIRST_COMPLETED)
            for future in done:
                on_done(running.pop(future), future)
    finally:
        processes.stop()
        pool.shutdown()
