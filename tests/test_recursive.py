"""Tests for folders as input (--recursive)."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from mutagen.mp3 import MP3

from ffmpeg_normalize import FFmpegNormalize, FFmpegNormalizeError
from ffmpeg_normalize import __main__ as cli
from ffmpeg_normalize.__main__ import _default_output_path, find_media_files


def make_audio(path: Path, volume: float = 0.1, duration: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    source = f"aevalsrc={volume}*sin(2*PI*1000*t):s=44100:d={duration}"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source, str(path)],
        check=True,
    )
    return path


def make_silent_video(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    source = "testsrc=s=64x64:r=5:d=1"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source, str(path)],
        check=True,
    )
    return path


def touch(*paths: Path) -> None:
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()


def run(*args: object, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "ffmpeg_normalize", *map(str, args)],
        capture_output=True,
        text=True,
        cwd=cwd,
    )


def tree(folder: Path) -> list[str]:
    """All files and folders below a folder."""
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*"))


def files(folder: Path) -> list[str]:
    return [name for name in tree(folder) if (folder / name).is_file()]


def codec(path: Path) -> str:
    output = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)]
    )
    return json.loads(output)["streams"][0]["codec_name"]


def peak(path: Path) -> float:
    result = subprocess.run(
        ["ffmpeg", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    return float(result.stderr.split("max_volume:")[1].split("dB")[0])


# File discovery


def found(folder: Path, output_folder: object = "normalized") -> list[str]:
    paths = find_media_files(str(folder), str(output_folder))
    return [Path(path).relative_to(folder).as_posix() for path in paths]


def test_find_media_files(tmp_path):
    touch(
        tmp_path / "z.MP3",
        tmp_path / "b" / "ü ñ 音.Flac",
        tmp_path / "b" / "cover.jpg",
        tmp_path / "b" / "noextension",
        tmp_path / "a" / "deep er" / "x.mkv",
        tmp_path / "a" / "y.wav",
        tmp_path / ".hidden" / "x.mp3",
        tmp_path / "a" / "._y.wav",
    )
    assert found(tmp_path) == ["z.MP3", "a/y.wav", "a/deep er/x.mkv", "b/ü ñ 音.Flac"]


def test_find_skips_only_the_output_folder(tmp_path):
    touch(
        *(tmp_path / d / "x.mp3" for d in ("out", "out2", "sub/out", "Out put")),
        tmp_path / "out" / "deep" / "x.mp3",
    )
    expected = ["Out put/x.mp3", "out2/x.mp3", "sub/out/x.mp3"]
    assert found(tmp_path, tmp_path / "out") == expected
    # other spellings of the same folder
    assert found(tmp_path, f"{tmp_path}/sub/../out/") == expected
    (tmp_path / "link").symlink_to(tmp_path / "out")
    assert found(tmp_path, tmp_path / "link") == expected


def test_find_symlinks(tmp_path):
    root = tmp_path / "root"
    touch(root / "a" / "x.mp3", tmp_path / "elsewhere" / "y.mp3")
    (root / "a" / "cycle").symlink_to(root)
    (root / "folder").symlink_to(tmp_path / "elsewhere")
    (root / "file.mp3").symlink_to(tmp_path / "elsewhere" / "y.mp3")
    assert found(root) == ["file.mp3", "a/x.mp3"]
    # a link given as input is searched
    assert found(root / "folder") == ["y.mp3"]


@pytest.mark.parametrize(
    "attributes", [{"st_file_attributes": 2}, {"st_reparse_tag": 0xA0000003}]
)
def test_find_skips_windows_hidden_and_junctions(tmp_path, monkeypatch, attributes):
    touch(tmp_path / "$RECYCLE.BIN" / "x.mp3", tmp_path / "a" / "x.mp3")
    lstat = os.lstat
    monkeypatch.setattr(
        cli.os,
        "lstat",
        lambda path, **kwargs: (
            SimpleNamespace(**attributes)
            if str(path).endswith("BIN")
            else lstat(path, **kwargs)
        ),
    )
    assert found(tmp_path) == ["a/x.mp3"]


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a non-root user"
)
def test_find_warns_about_unreadable_folder(tmp_path, caplog):
    touch(tmp_path / "locked" / "x.mp3", tmp_path / "open" / "x.mp3")
    (tmp_path / "locked").chmod(0)
    try:
        assert found(tmp_path) == ["open/x.mp3"]
    finally:
        (tmp_path / "locked").chmod(0o755)
    assert "locked" in caplog.text


def test_default_output_path():
    path = os.path.join("music", "a", "b.c.mp3")
    assert _default_output_path(path, "out", "mkv") == os.path.join("out", "b.c.mkv")
    for folder in ["music", "music" + os.sep, os.path.join(".", "music")]:
        assert _default_output_path(path, "out", "flac", folder) == os.path.join(
            "out", "a", "b.c.flac"
        )


# Whole program


def test_mirrors_structure_and_second_run_is_stable(tmp_path):
    # EBU normalization to FLAC fails for very short files
    make_audio(tmp_path / "top.wav", duration=4)
    make_audio(tmp_path / "Künstler ä" / "CD 1" / "01 - 音.MP3", duration=4)
    outputs = ["Künstler ä/CD 1/01 - 音.flac", "top.flac"]
    # the default output folder is inside the input folder
    args = (".", "--recursive", "-ext", "flac")
    result = run(*args, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert files(tmp_path / "normalized") == outputs
    assert codec(tmp_path / "normalized" / outputs[0]) == "flac"

    result = run(*args, "-f", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert files(tmp_path / "normalized") == outputs


def test_shell_wildcard_matching_the_output_folder(tmp_path):
    make_audio(tmp_path / "a" / "x.wav")
    make_audio(tmp_path / "y.wav")
    touch(tmp_path / "normalized" / "old.wav")
    result = run("a", "normalized", "y.wav", "--recursive", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "Skipping 'normalized'" in result.stderr
    assert files(tmp_path / "normalized") == ["old.wav", "x.mkv", "y.mkv"]


def test_interrupted_run_can_be_resumed(tmp_path):
    for name in ["a/x.wav", "b/y.wav"]:
        make_audio(tmp_path / "in" / name)
    args = ("in", "--recursive", "-of", "out")
    assert run(*args, cwd=tmp_path).returncode == 0
    (tmp_path / "out" / "b" / "y.mkv").unlink()
    done = tmp_path / "out" / "a" / "x.mkv"
    os.utime(done, (1, 1))

    result = run(*args, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "already exists, skipping" in result.stderr
    assert files(tmp_path / "out") == ["a/x.mkv", "b/y.mkv"]
    assert done.stat().st_mtime == 1


def test_dry_run_creates_nothing(tmp_path):
    make_audio(tmp_path / "in" / "a" / "x.wav")
    result = run("in", "--recursive", "-of", "out", "-n", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "out").exists()


def test_unusable_files_are_skipped(tmp_path):
    folder = tmp_path / "in"
    make_audio(folder / "good.wav")
    # would collide with good.wav if it was not skipped
    make_silent_video(folder / "good.mp4")
    (folder / "broken.mp3").write_bytes(b"garbage" * 100)
    (folder / "dangling.mp3").symlink_to("nowhere")
    result = run("in", "--recursive", "-of", "out", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("Skipping input: ") == 3
    assert "does not contain any audio streams" in result.stderr
    assert files(tmp_path / "out") == ["good.mkv"]

    # the same file is an error if it was named
    result = run("in", "in/broken.mp3", "--recursive", "-of", "out2", cwd=tmp_path)
    assert result.returncode == 1
    assert "Validation failed" in result.stderr
    assert not (tmp_path / "out2").exists()


def test_each_file_is_validated_once(tmp_path, monkeypatch):
    make_audio(tmp_path / "in" / "x.wav")
    make_audio(tmp_path / "y.wav")
    validated = []
    validate = FFmpegNormalize.validate_input_files
    monkeypatch.setattr(
        FFmpegNormalize,
        "validate_input_files",
        staticmethod(lambda paths: validated.extend(paths) or validate(paths)),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["ffmpeg-normalize", "in", "y.wav", "in/x.wav", "--recursive"]
    )
    cli.main()
    # a file that is named and also found is used once, as a named file
    assert sorted(validated) == ["in/x.wav", "y.wav"]
    assert files(tmp_path / "normalized") == ["x.mkv", "y.mkv"]


def test_input_list_with_folder_and_preset(tmp_path, monkeypatch):
    make_audio(tmp_path / "my music" / "a" / "x.wav")
    make_audio(tmp_path / "other" / "y.wav")
    (tmp_path / "list.txt").write_text("my music\nother/y.wav\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    presets = tmp_path / "config" / "ffmpeg-normalize" / "presets"
    presets.mkdir(parents=True)
    (presets / "tree.json").write_text('{"recursive": true, "output-folder": "out"}')
    result = run("--input-list", "list.txt", "--preset", "tree", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    # named files are still written directly to the output folder
    assert files(tmp_path / "out") == ["a/x.mkv", "y.mkv"]


@pytest.mark.parametrize(
    "args,message",
    [
        (["in"], "Use --recursive"),
        (["in", "--recursive", "-o", "x.wav"], "Cannot use -o/--output with a folder"),
        (["empty", "--recursive"], "No media files to process in 'empty'"),
        (["silent", "--recursive"], "No usable media files remain"),
        (["missing", "--recursive"], "does not exist"),
    ],
)
def test_errors(tmp_path, args, message):
    make_audio(tmp_path / "in" / "x.wav")
    make_silent_video(tmp_path / "silent" / "x.mp4")
    touch(tmp_path / "empty" / "notes.txt")
    result = run(*args, cwd=tmp_path)
    assert result.returncode == 1
    assert message in " ".join(result.stderr.split())
    assert not (tmp_path / "normalized").exists()


@pytest.mark.parametrize("names", [["in/x.wav", "in/x.flac"], ["in/x.wav", "b/x.wav"]])
def test_collisions_write_nothing(tmp_path, names):
    for name in names:
        make_audio(tmp_path / name)
    folders = sorted({name.split("/")[0] for name in names})
    result = run(*folders, "--recursive", "-f", cwd=tmp_path)
    assert result.returncode == 1
    message = " ".join(result.stderr.split())
    assert "Output collision" in message
    assert all(f"'{name}'" in message for name in names)
    assert "separately" in message
    assert not (tmp_path / "normalized").exists()


@pytest.mark.parametrize("folders", [("A", "a"), ("s", "s")])
def test_case_collision_in_missing_folder(tmp_path, monkeypatch, folders):
    """Emulate a case-insensitive file system, e.g. on macOS."""
    exists, samefile = os.path.exists, os.path.samefile
    outputs = [str(tmp_path / "new" / folders[0] / "X.mkv")]
    outputs.append(str(tmp_path / "new" / folders[1] / "x.mkv"))
    FFmpegNormalize.validate_output_files(["1", "2"], outputs)
    monkeypatch.setattr(os.path, "exists", lambda p: exists(p) or exists(p.swapcase()))
    monkeypatch.setattr(
        os.path, "samefile", lambda a, b: samefile(a, b if exists(b) else b.swapcase())
    )
    with pytest.raises(FFmpegNormalizeError, match="Output collision"):
        FFmpegNormalize.validate_output_files(["1", "2"], outputs)


def test_input_folder_as_output_folder(tmp_path):
    source = make_audio(tmp_path / "in" / "a" / "x.wav")
    original = source.read_bytes()
    args = ("in", "--recursive", "-of", "in", "-ext", "wav", "-nt", "peak", "-t", "-3")
    # nothing is overwritten without -f
    result = run(*args, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert source.read_bytes() == original

    result = run(*args, "-f", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert files(tmp_path / "in") == ["a/x.wav"]
    assert peak(source) == pytest.approx(-3, abs=0.2)


def test_results_next_to_originals_are_not_overwritten(tmp_path):
    make_audio(tmp_path / "in" / "x.wav")
    args = ("in", "--recursive", "-of", "in", "-f")
    assert run(*args, cwd=tmp_path).returncode == 0
    content = (tmp_path / "in" / "x.mkv").read_bytes()
    result = run(*args, cwd=tmp_path)
    assert result.returncode == 1
    assert "Output collision" in result.stderr
    assert (tmp_path / "in" / "x.mkv").read_bytes() == content


def test_batch_treats_all_files_as_one_album(tmp_path):
    make_audio(tmp_path / "in" / "a" / "loud.wav", 0.5)
    make_audio(tmp_path / "in" / "b" / "quiet.wav", 0.05)
    args = ("in", "--recursive", "--batch", "-nt", "peak", "-t", "-1", "-ext", "wav")
    result = run(*args, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    output = tmp_path / "normalized"
    assert peak(output / "a" / "loud.wav") == pytest.approx(-1, abs=0.2)
    assert peak(output / "b" / "quiet.wav") == pytest.approx(-21, abs=0.2)
    result = run(*args, cwd=tmp_path)
    assert result.returncode == 1
    assert "Batch mode needs to process all files together" in result.stderr


def test_replaygain_skips_unsupported_formats(tmp_path):
    source = make_audio(tmp_path / "in" / "a" / "x.mp3")
    # same name, but no output is written, so this is not a collision
    make_audio(tmp_path / "in" / "a" / "x.m4a")
    unsupported = make_audio(tmp_path / "in" / "y.flac")
    original = unsupported.read_bytes()
    result = run("in", "--recursive", "--replaygain", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert (
        "Files skipped because --replaygain cannot tag their format: 1" in result.stderr
    )
    assert "TXXX:REPLAYGAIN_TRACK_GAIN" in MP3(source)
    assert unsupported.read_bytes() == original
    assert not (tmp_path / "normalized").exists()


def test_replaygain_continues_after_failed_file(tmp_path):
    flac = make_audio(tmp_path / "x.flac")
    failing = tmp_path / "in" / "a.ogg"
    failing.parent.mkdir()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(flac), "-c", "copy", str(failing)],
        check=True,
    )
    original = failing.read_bytes()
    source = make_audio(tmp_path / "in" / "b.mp3")
    result = run("in", "--recursive", "--replaygain", cwd=tmp_path)
    assert result.returncode == 1
    assert "1 of 2 file(s) failed" in result.stderr
    assert failing.read_bytes() == original
    assert "TXXX:REPLAYGAIN_TRACK_GAIN" in MP3(source)


@pytest.mark.skipif(sys.platform != "linux", reason="needs arbitrary bytes in names")
def test_undecodable_file_name(tmp_path):
    name = os.fsdecode(b"caf\xe9.wav")
    make_audio(tmp_path / "in" / "x.wav").rename(tmp_path / "in" / name)
    for _ in range(2):
        result = run("in", "--recursive", cwd=tmp_path)
        assert result.returncode == 0, result.stderr
    assert os.listdir(tmp_path / "normalized") == [os.fsdecode(b"caf\xe9.mkv")]


def test_skipped_file_is_not_overwritten(tmp_path: Path) -> None:
    video = make_silent_video(tmp_path / "in" / "x.mkv")
    make_audio(tmp_path / "in" / "x.mp3")
    before = video.read_bytes()
    result = run("--recursive", "in", "-of", "in", "-f", cwd=tmp_path)
    assert result.returncode == 1
    assert video.read_bytes() == before


def test_output_folder_blocked_by_file(tmp_path: Path) -> None:
    make_audio(tmp_path / "in" / "album" / "x.mp3")
    touch(tmp_path / "out" / "album")
    result = run("--recursive", "in", "-of", "out", cwd=tmp_path)
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
