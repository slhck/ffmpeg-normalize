"""
Helpers to process several files at the same time (the `jobs` option).

The work is done by ffmpeg subprocesses, so threads are enough. Each file is
processed in its own copy of the caller's context, which holds the ffmpeg
environment set by the user and the variables below. They are only set when
several files are processed at the same time.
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
    Logging filter that adds the name of the file to messages without it.

    Messages of files that are processed at the same time are interleaved. The
    filter has to be added to each module's logger, since filters of a parent
    logger are not applied to its children.
    """
    name = current_file.get()
    if name is not None:
        message = record.getMessage()
        if name not in message:
            record.msg = f"{name}: {message}"
            record.args = None
    return True


class RunningProcesses:
    """The ffmpeg processes of one run, so that they can be killed together."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._processes: set[subprocess.Popen[bytes]] = set()
        self._stopped = False

    def track(self, ff: FfmpegProgress, progress: Iterator[float]) -> Iterator[float]:
        """
        Pass on the progress of an ffmpeg command while keeping track of its process.

        Args:
            ff (FfmpegProgress): The command
            progress (Iterator[float]): Its progress; the process starts with the first value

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
        Let stop() kill a process, and make sure that it has ended on exit.

        Args:
            process (subprocess.Popen[bytes]): The process, which was just started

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
                raise FFmpegNormalizeError("Interrupted")

    def stop(self) -> None:
        """Kill all running processes and prevent new ones from starting."""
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
    Call a function for all media files, for several of them at the same time.

    If this is interrupted, e.g. with Ctrl-C, all running ffmpeg processes are
    killed and no further files are started.

    Args:
        func (Callable[[int, MediaFile], None]): Function to call with the index and the file
        media_files (list[MediaFile]): The files, started in this order
        jobs (int): Maximum number of files to process at the same time
        on_done (Callable[[MediaFile, Future[None]], None]): Called in the
            calling thread whenever a file is done, in order of completion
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
            # Ctrl-C in a terminal also reaches the ffmpeg processes. Starting
            # files only from here, instead of queueing them all in the pool,
            # keeps the threads from moving on to the next file in that case.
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
