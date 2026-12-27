"""ReplayGain format validation through the CLI and public API."""

import subprocess
import sys

import pytest
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4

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


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"output_format": "mp3"},
        {"audio_codec": "pcm_bluray", "output_format": "mpegts"},
    ],
)
def test_replaygain_ignores_output_encoding(tmp_path, options):
    source = make_audio(tmp_path / "input.mp3")
    normalizer = FFmpegNormalize(replaygain=True, **options)
    normalizer.add_media_file(str(source), str(source))
    normalizer.run_normalization()
    assert normalizer.media_files[0].error is None
    assert "TXXX:REPLAYGAIN_TRACK_GAIN" in MP3(source)
    assert next(iter(normalizer.media_files[0].get_stats()))["ebu_pass2"] is not None


def test_replaygain_ignores_unused_output_path(tmp_path):
    source = make_audio(tmp_path / "input.mp3")
    destination = tmp_path / "unused" / "out.mp3"
    result = run(tmp_path, source, "--replaygain", "-o", destination, "-ofmt", "mp3")
    assert result.returncode == 0, result.stderr
    assert not destination.parent.exists()
    assert "TXXX:REPLAYGAIN_TRACK_GAIN" in MP3(source)


def test_replaygain_uses_selected_stream_regardless_of_output(tmp_path):
    source = tmp_path / "input.m4a"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2"]
        + ["-f", "lavfi", "-i", "sine=duration=2,volume=-12dB"]
        + ["-map", "0:a", "-map", "1:a", str(source)],
        check=True,
    )
    key = "----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN"
    gains = []
    for index in (0, 1):
        result = run(tmp_path, source, "--replaygain", "-as", index, "-ofmt", "mp3")
        assert result.returncode == 0, result.stderr
        gains.append(float(MP4(source)[key][0].split()[0]))
    assert gains[1] - gains[0] == pytest.approx(12, abs=0.3)
    assert not (tmp_path / "normalized").exists()

    before = source.read_bytes()
    result = run(tmp_path, source, "--replaygain", "-as", 2)
    assert result.returncode == 1
    assert "No audio streams selected" in result.stderr
    assert source.read_bytes() == before
