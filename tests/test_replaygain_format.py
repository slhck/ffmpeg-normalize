"""ReplayGain format validation through the CLI and public API."""

import subprocess
import sys

import pytest
from mutagen.mp3 import MP3

from ffmpeg_normalize import FFmpegNormalize, FFmpegNormalizeError


def make_audio(path):
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=1",
            str(path),
        ],
        check=True,
    )
    return path


def run(tmp_path, *args):
    return subprocess.run(
        [sys.executable, "-m", "ffmpeg_normalize", *map(str, args)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("extension", ["wav", "flac", "WAV"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_explicit_unsupported_replaygain_fails(tmp_path, extension, dry_run):
    source = make_audio(tmp_path / f"input.{extension}")
    before = source.read_bytes()
    options = ["--dry-run"] if dry_run else []
    result = run(tmp_path, source, "--replaygain", *options)
    assert result.returncode == 1, result.stderr
    assert "ReplayGain" in result.stderr
    assert "does not support" in result.stderr
    assert source.read_bytes() == before


def test_api_rejects_unsupported_replaygain_input(tmp_path):
    source = make_audio(tmp_path / "input.wav")
    normalizer = FFmpegNormalize(replaygain=True)
    with pytest.raises(FFmpegNormalizeError, match="ReplayGain"):
        normalizer.add_media_file(str(source), str(tmp_path / "out.mkv"))
    assert not normalizer.media_files


def test_supported_explicit_file_can_still_be_tagged(tmp_path):
    source = make_audio(tmp_path / "input.MP3")
    result = run(tmp_path, source, "--replaygain")
    assert result.returncode == 0, result.stderr
    assert "TXXX:REPLAYGAIN_TRACK_GAIN" in MP3(source)


def test_regular_wav_normalization_is_unchanged(tmp_path):
    source = make_audio(tmp_path / "input.wav")
    destination = tmp_path / "out.wav"
    result = run(tmp_path, source, "-nt", "peak", "-o", destination)
    assert result.returncode == 0, result.stderr
    assert destination.exists()


@pytest.mark.parametrize("batch", [False, True])
def test_unsupported_explicit_file_aborts_before_tagging_supported_file(
    tmp_path, batch
):
    supported = make_audio(tmp_path / "supported.mp3")
    unsupported = make_audio(tmp_path / "unsupported.wav")
    before = [path.read_bytes() for path in (supported, unsupported)]
    options = ["--batch"] if batch else []
    result = run(tmp_path, supported, unsupported, "--replaygain", *options)
    assert result.returncode == 1, result.stderr
    assert [path.read_bytes() for path in (supported, unsupported)] == before


def test_input_list_rejects_unsupported_replaygain_input(tmp_path):
    source = make_audio(tmp_path / "input.flac")
    input_list = tmp_path / "inputs.txt"
    input_list.write_text(str(source) + "\n", encoding="utf-8")
    before = source.read_bytes()
    result = run(tmp_path, "--input-list", input_list, "--replaygain")
    assert result.returncode == 1, result.stderr
    assert "does not support ReplayGain" in result.stderr
    assert source.read_bytes() == before
