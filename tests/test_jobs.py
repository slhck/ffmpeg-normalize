"""Tests for processing several files at the same time (--jobs)."""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

import pytest
from rich.progress import Progress

from ffmpeg_normalize import FFmpegNormalize, FFmpegNormalizeError, ffmpeg_env
from ffmpeg_normalize._cmd_utils import CommandRunner, get_ffmpeg_exe
from ffmpeg_normalize._jobs import RunningProcesses, running_processes
from ffmpeg_normalize._media_file import MediaFile

CLI = [sys.executable, "-m", "ffmpeg_normalize"]
FILES = 6


@pytest.fixture
def inputs(tmp_path: Path) -> list[Path]:
    """Files of different level, pitch and length, so that mix-ups are noticed."""
    paths = []
    for index in range(FILES):
        path = tmp_path / f"in{index}.wav"
        source = (
            f"sine=frequency={300 + 100 * index}:duration={2 + index % 3}"
            f":sample_rate=48000,volume=-{3 * index}dB"
        )
        subprocess.run(
            [get_ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i", source, str(path)],
            check=True,
        )
        paths.append(path)
    return paths


def run_cli(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*CLI, *(str(arg) for arg in args)], capture_output=True, text=True
    )


def audio_md5(path: Path) -> str:
    return subprocess.run(
        [get_ffmpeg_exe(), "-v", "error", "-i", str(path), "-map", "0:a"]
        + ["-f", "md5", "-"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def make_normalizer(inputs: list[Path], folder: Path, **kwargs) -> FFmpegNormalize:
    folder.mkdir(exist_ok=True)
    normalizer = FFmpegNormalize(**kwargs)
    for path in inputs:
        normalizer.add_media_file(str(path), str(folder / path.name))
    return normalizer


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["-nt", "peak", "-t", "-1", "--verify", "--keep-mtime"],
        ["--dynamic", "-ar", "48000"],
        ["--batch"],
        ["--batch", "-nt", "rms", "-t", "-30", "--verify"],
        ["--batch", "-nt", "peak", "-t", "-3"],
        # only some of the files are close enough to the target to be skipped
        ["-nt", "peak", "-t", "-21", "--threshold", "4"],
    ],
    ids=" ".join,
)
def test_same_result_as_one_job(tmp_path, inputs, options):
    for index, path in enumerate(inputs):
        os.utime(path, (1_000_000 + index, 1_000_000 + index))

    stats, summaries = {}, {}
    for jobs in (1, 4):
        folder = tmp_path / f"jobs{jobs}"
        result = run_cli(
            *(*inputs, "-of", folder, "-ext", "wav", "-j", jobs),
            *("--print-stats", "--print-summary", *options),
        )
        assert result.returncode == 0, result.stderr
        stats[jobs] = json.loads(result.stdout.replace(str(folder), "out"))
        summaries[jobs] = result.stderr[result.stderr.index("Summary (") :].replace(
            str(folder), "out"
        )

    assert [entry["input_file"] for entry in stats[4]] == [str(path) for path in inputs]
    assert stats[4] == stats[1]
    assert summaries[4] == summaries[1]
    if "--threshold" in options:
        assert {entry["status"] for entry in stats[4]} == {"normalized", "skipped"}
    for path in inputs:
        output = tmp_path / "jobs4" / path.name
        assert audio_md5(output) == audio_md5(tmp_path / "jobs1" / path.name)
        if "--keep-mtime" in options:
            assert output.stat().st_mtime == path.stat().st_mtime


def test_files_are_processed_at_the_same_time(tmp_path, inputs, monkeypatch):
    # nobody gets past the barrier unless three files are being processed at
    # once, whatever the speed of the machine
    barrier = threading.Barrier(3)
    lock = threading.Lock()
    active, most = 0, 0
    run_normalization = MediaFile.run_normalization

    def wait_for_others(self, *args, **kwargs):
        nonlocal active, most
        with lock:
            active += 1
            most = max(most, active)
        barrier.wait(timeout=60)
        try:
            run_normalization(self, *args, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(MediaFile, "run_normalization", wait_for_others)
    normalizer = make_normalizer(inputs, tmp_path / "out", jobs=3)
    normalizer.run_normalization()
    assert [file.error for file in normalizer.media_files] == [None] * FILES
    assert most == 3


def test_batch_waits_for_all_measurements(tmp_path, inputs, monkeypatch):
    analysis, normalization = threading.Barrier(3), threading.Barrier(3)
    events = []
    first_pass, second_pass = MediaFile._first_pass, MediaFile._second_pass

    def _first_pass(self):
        analysis.wait(timeout=60)
        first_pass(self)
        events.append("measured")

    def _second_pass(self):
        events.append("normalizing")
        normalization.wait(timeout=60)
        yield from second_pass(self)

    monkeypatch.setattr(MediaFile, "_first_pass", _first_pass)
    monkeypatch.setattr(MediaFile, "_second_pass", _second_pass)
    normalizer = make_normalizer(
        inputs, tmp_path / "out", jobs=3, batch=True, normalization_type="rms"
    )
    normalizer.run_normalization()
    assert [file.error for file in normalizer.media_files] == [None] * FILES
    assert events == ["measured"] * FILES + ["normalizing"] * FILES


def test_one_job_uses_the_calling_thread(tmp_path, inputs, monkeypatch):
    threads = []
    monkeypatch.setattr(
        MediaFile, "_first_pass", lambda self: threads.append(threading.get_ident())
    )
    make_normalizer(inputs, tmp_path / "out", dry_run=True).run_normalization()
    assert threads == [threading.get_ident()] * FILES


@pytest.mark.parametrize("options", [[], ["--batch"]], ids=["normal", "batch"])
def test_failed_files_do_not_stop_the_others(tmp_path, inputs, options):
    outputs = [tmp_path / f"out{index}.wav" for index in range(FILES)]
    # these pass validation, but ffmpeg cannot write to a folder
    for index in (0, 3):
        outputs[index].mkdir()

    results = {}
    for jobs in (1, 4):
        args = [*inputs, "-o", *outputs, "-f", "-nt", "rms", "--print-stats"]
        results[jobs] = result = run_cli(*args, "-j", jobs, *options)
        assert result.returncode == 1
        statuses = [entry["status"] for entry in json.loads(result.stdout)]
        assert statuses == ["error" if i in (0, 3) else "normalized" for i in range(6)]
        assert all(outputs[index].is_file() for index in (1, 2, 4, 5))
        errors = [
            line for line in result.stderr.splitlines() if line.startswith("ERROR")
        ]
        # one per file, in any order, and a list of all in input order
        assert len(errors) == 3
        assert {re.findall(r"in\d\.wav", line)[0] for line in errors[:2]} == {
            "in0.wav",
            "in3.wav",
        }
        assert f"{inputs[0]}, {inputs[3]}" in errors[2]
    assert results[1].stdout == results[4].stdout


def test_messages_name_the_file(tmp_path, inputs, caplog):
    def messages(jobs: int) -> list[str]:
        caplog.clear()
        options = {"normalization_type": "rms", "batch": True, "jobs": jobs}
        normalizer = make_normalizer(inputs, tmp_path / "out", **options)
        with caplog.at_level(logging.INFO, logger="ffmpeg_normalize"):
            normalizer.run_normalization()
        return [record.getMessage() for record in caplog.records]

    alone, parallel = messages(1), messages(3)
    # apart from the added names, the messages are the same
    without_names = [re.sub(r"^\S+in\d\.wav: ", "", message) for message in parallel]
    assert sorted(without_names) == sorted(alone)
    # with one job, messages from within a file's processing lack its name
    named = [message for message in parallel if message not in alone]
    assert named
    for path in inputs:
        assert len([m for m in named if m.startswith(f"{path}: ")]) == (
            len(named) / FILES
        )
    # the rest are about the whole run
    whole_run = [m for m in parallel if not re.search(r"in\d\.wav", m)]
    assert 0 < len(whole_run) < FILES


def test_uses_the_custom_ffmpeg_environment(tmp_path, inputs, monkeypatch):
    seen = []
    popen = subprocess.Popen

    def spy(*args, **kwargs):
        seen.append((kwargs.get("env") or {}).get("FFMPEG_NORMALIZE_TEST"))
        return popen(*args, **kwargs)

    with ffmpeg_env({**os.environ, "FFMPEG_NORMALIZE_TEST": "1"}):
        normalizer = make_normalizer(inputs, tmp_path / "out", jobs=3)
        monkeypatch.setattr(subprocess, "Popen", spy)
        normalizer.run_normalization()
    assert seen == ["1"] * FILES * 2


def test_replaygain(tmp_path, inputs):
    from mutagen.mp3 import MP3

    tags = {}
    for jobs in (1, 4):
        folder = tmp_path / f"mp3-{jobs}"
        folder.mkdir()
        files = [folder / f"{path.stem}.mp3" for path in inputs]
        for path, mp3 in zip(inputs, files):
            subprocess.run(
                [get_ffmpeg_exe(), "-v", "error", "-i", str(path), str(mp3)], check=True
            )
        before = [audio_md5(mp3) for mp3 in files]
        assert run_cli(*files, "--replaygain", "-j", jobs).returncode == 0
        assert [audio_md5(mp3) for mp3 in files] == before
        tags[jobs] = [str(MP3(mp3)["TXXX:REPLAYGAIN_TRACK_GAIN"]) for mp3 in files]
    assert tags[1] == tags[4]
    assert len(set(tags[4])) == FILES


def test_replaygain_does_not_process_a_file_twice_at_once(tmp_path, monkeypatch):
    """The tags are written to the input, so this must not happen while it is read."""
    import shutil

    inputs = [tmp_path / "a.mp3", tmp_path / "b.mp3"]
    for path in inputs:
        shutil.copyfile(Path(__file__).with_name("test.mp3"), path)
    link = tmp_path / "link.mp3"
    link.symlink_to(inputs[0])
    active, clashes = set(), []

    normalizer = make_normalizer(
        [inputs[0], link, inputs[0], inputs[1]],
        tmp_path / "out",
        replaygain=True,
        jobs=4,
    )

    def run_normalization(self):
        path = os.path.realpath(self.input_file)
        if path in active:
            clashes.append(path)
        active.add(path)
        time.sleep(0.1)
        active.remove(path)

    monkeypatch.setattr(MediaFile, "run_normalization", run_normalization)
    normalizer.run_normalization()
    assert [file.error for file in normalizer.media_files] == [None] * 4
    assert not clashes


def test_dry_run_writes_nothing(tmp_path, inputs):
    result = run_cli(*inputs, "-of", tmp_path / "out", "-n", "-j", 4)
    assert result.returncode == 0
    for path in inputs:
        assert f"{path}: " in result.stderr
    assert not (tmp_path / "out").exists()


def test_progress_bars_name_the_files(tmp_path, inputs, monkeypatch):
    bars = []
    add_task = Progress.add_task

    def spy(self, description, **kwargs):
        bars.append(description.strip())
        return add_task(self, description, **kwargs)

    monkeypatch.setattr(Progress, "add_task", spy)
    normalizer = make_normalizer(inputs, tmp_path / "out", jobs=3, progress=True)
    normalizer.run_normalization()
    assert sorted(bars) == sorted(
        ["[bold]Files[/bold]"]
        + [f"{path.name}: First pass, stream 1/1" for path in inputs]
        + [f"{path.name}: Second pass" for path in inputs]
    )


@pytest.mark.parametrize("jobs", [0, -1, 1.5, "2", True, None])
def test_invalid_jobs(jobs):
    with pytest.raises(FFmpegNormalizeError, match="jobs"):
        FFmpegNormalize(jobs=jobs)


def test_invalid_jobs_on_the_command_line(inputs):
    result = run_cli(inputs[0], "-j", 0)
    assert result.returncode == 1
    assert "jobs" in result.stderr


def test_jobs_in_preset(tmp_path, inputs):
    presets = tmp_path / "config" / "ffmpeg-normalize" / "presets"
    presets.mkdir(parents=True)
    (presets / "fast.json").write_text('{"jobs": 0}')
    result = subprocess.run(
        [*CLI, str(inputs[0]), "--preset", "fast"],
        capture_output=True,
        text=True,
        env={**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "config")},
    )
    assert "jobs" in result.stderr


def test_run_after_an_interrupted_run(tmp_path, inputs, monkeypatch):
    """An interrupted run must not affect other runs in the same Python process."""
    normalizer = make_normalizer(inputs, tmp_path / "out", jobs=3)
    with monkeypatch.context() as patch:

        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        patch.setattr("ffmpeg_normalize._jobs.wait", interrupt)
        with pytest.raises(KeyboardInterrupt):
            normalizer.run_normalization()
    assert not [t for t in threading.enumerate() if "ThreadPool" in t.name]
    normalizer = make_normalizer(inputs, tmp_path / "out", jobs=3)
    normalizer.run_normalization()
    assert [file.error for file in normalizer.media_files] == [None] * FILES


@pytest.mark.skipif(sys.platform == "win32", reason="needs ps and process groups")
@pytest.mark.parametrize("whole_group", [True, False], ids=["terminal", "python-only"])
@pytest.mark.parametrize("options", [["--dynamic"], ["--batch"]], ids=" ".join)
def test_interrupt_stops_everything(tmp_path, inputs, whole_group, options):
    def children() -> set[str]:
        """The processes in the group of the CLI, without the CLI itself."""
        lines = subprocess.run(
            ["ps", "-A", "-o", "pgid=,pid=,stat="], capture_output=True, text=True
        ).stdout.splitlines()
        rows = [line.split() for line in lines]
        return {
            pid
            for pgid, pid, stat, *_ in rows
            if pgid == str(process.pid) != pid and not stat.startswith("Z")
        }

    # -re makes ffmpeg read at normal speed, and the loop makes it endless
    process = subprocess.Popen(
        [*CLI, *map(str, inputs), "-of", str(tmp_path / "out"), "-ext", "wav"]
        + ["-j", "3", "-v", "-ei=-re -stream_loop -1", *options],
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        # shells ignore SIGINT in background jobs, and child processes inherit that
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    try:
        deadline = time.monotonic() + 60
        while len(children()) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(children()) == 3

        if whole_group:  # like Ctrl-C in a terminal
            os.killpg(process.pid, signal.SIGINT)
        else:
            process.send_signal(signal.SIGINT)
        _, stderr = process.communicate(timeout=30)
        assert not children()
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    assert process.returncode not in (0, 1)
    # no further files were started, and the killed ones are not reported as errors
    messages = "".join(re.findall(r"^INFO: .*\n", stderr, re.MULTILINE))
    assert set(re.findall(r"in\d\.wav", messages)) == {"in0.wav", "in1.wav", "in2.wav"}
    assert "ERROR" not in stderr


def test_stop_also_kills_other_commands():
    """Trial encodes and bitrate measurements do not report any progress."""
    endless = [get_ffmpeg_exe(), "-v", "error", "-re", "-f", "lavfi", "-i", "anullsrc"]
    commands = [
        lambda: CommandRunner().run_command([*endless, "-f", "null", "-"]),
        lambda: list(CommandRunner().iterate_output([*endless, "-f", "framecrc", "-"])),
    ]
    for command in commands:
        processes = RunningProcesses()

        def run():
            running_processes.set(processes)
            command()

        pool = ThreadPoolExecutor(max_workers=1)
        future = pool.submit(copy_context().run, run)
        try:
            deadline = time.monotonic() + 10
            while not processes._processes and time.monotonic() < deadline:
                time.sleep(0.01)
            assert processes._processes
        finally:
            processes.stop()
        with pytest.raises(RuntimeError):
            future.result(timeout=10)
        pool.shutdown()
        assert not processes._processes


@pytest.mark.skipif(sys.platform == "win32", reason="needs SIGINT")
@pytest.mark.parametrize("jobs", [1, 2])
def test_interrupt_leaves_no_unfinished_files(tmp_path, inputs, jobs):
    """The next run would skip them, as they exist already."""
    folder = tmp_path / "out"
    process = subprocess.Popen(
        [*CLI, *map(str, inputs[:2]), "-of", str(folder), "-ext", "wav"]
        + ["-j", str(jobs), "--dynamic", "-ei=-re -stream_loop -1"],
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    try:
        deadline = time.monotonic() + 60
        while len(list(folder.glob("*"))) < jobs and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(list(folder.glob("*"))) == jobs
        process.send_signal(signal.SIGINT)
        process.wait(timeout=30)
        assert not list(folder.glob("*"))
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
