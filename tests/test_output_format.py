"""Check stream selection when the muxer is specified independently of the suffix."""

import json
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "output_format, suffix, audio_tracks, expected_types",
    [
        ("wav", "mkv", 2, ["audio"]),
        ("wav", "mkv", 1, ["audio"]),
        ("mp3", "wav", 1, ["audio"]),
        ("matroska", "wav", 2, ["video", "audio", "audio", "attachment"]),
        ("adts", "mkv", 2, ["audio"]),
        (None, "wav", 2, ["audio"]),
        (None, "mkv", 2, ["video", "audio", "audio", "attachment"]),
    ],
)
def test_stream_selection_uses_explicit_output_format(
    tmp_path, output_format, suffix, audio_tracks, expected_types
):
    source = tmp_path / "input.mkv"
    attachment = tmp_path / "metadata.txt"
    attachment.write_text("Example attachment")
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=size=16x16:duration=1",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1",
    ]
    if audio_tracks == 2:
        command.extend(["-f", "lavfi", "-i", "sine=frequency=880:duration=1"])
    command.extend(["-map", "0:v", "-map", "1:a"])
    if audio_tracks == 2:
        command.extend(["-map", "2:a"])
    subprocess.run(
        command
        + [
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            "-attach",
            str(attachment),
            "-metadata:s:t",
            "mimetype=text/plain",
            str(source),
        ],
        check=True,
    )

    destination = tmp_path / f"output.{suffix}"
    assert normalize_and_probe(source, destination, output_format) == expected_types


@pytest.mark.parametrize(
    "output_format, expected_types",
    [
        ("wav", ["audio"]),
        ("adts", ["audio"]),
        ("matroska", ["audio", "subtitle"]),
    ],
)
def test_single_audio_track_with_subtitles(tmp_path, output_format, expected_types):
    source = tmp_path / "input.mkv"
    subtitles = tmp_path / "input.srt"
    subtitles.write_text("1\n00:00:00,000 --> 00:00:00,500\nExample\n")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-i",
            str(subtitles),
            "-c:a",
            "pcm_s16le",
            "-c:s",
            "copy",
            str(source),
        ],
        check=True,
    )
    destination = tmp_path / "output.mkv"
    assert normalize_and_probe(source, destination, output_format) == expected_types


@pytest.mark.parametrize(
    "extension",
    ["ac3", "aif", "aifc", "aiff", "caf", "eac3", "mp2", "tta", "w64", "wv"],
)
def test_single_stream_formats_drop_other_streams(tmp_path, extension):
    source = tmp_path / "input.mkv"
    subtitles = tmp_path / "input.srt"
    subtitles.write_text("1\n00:00:00,000 --> 00:00:00,500\nExample\n")
    subprocess.run(
        ["ffmpeg", "-v", "error"]
        + ["-f", "lavfi", "-i", "color=size=16x16:duration=1"]
        + ["-f", "lavfi", "-i", "sine=frequency=440:duration=1"]
        + ["-f", "lavfi", "-i", "sine=frequency=880:duration=1"]
        + ["-i", str(subtitles)]
        + ["-map", "0", "-map", "1", "-map", "2", "-map", "3"]
        + ["-c:v", "ffv1", "-c:a", "pcm_s16le", "-c:s", "copy", str(source)],
        check=True,
    )

    destination = tmp_path / f"output.{extension}"
    assert normalize_and_probe(source, destination, None) == ["audio"]


def test_aiff_output_can_keep_cover_art(tmp_path):
    source = tmp_path / "input.flac"
    subprocess.run(
        ["ffmpeg", "-v", "error"]
        + ["-f", "lavfi", "-i", "sine=duration=1"]
        + ["-f", "lavfi", "-i", "color=size=16x16:rate=1:duration=1"]
        + ["-map", "0", "-map", "1", "-c:v", "png"]
        + ["-disposition:v", "attached_pic", str(source)],
        check=True,
    )

    # ffmpeg only writes pictures to AIFF files if ID3 tags are enabled
    types = normalize_and_probe(
        source, tmp_path / "output.aiff", None, "-e=-write_id3v2 1"
    )
    assert types == ["audio", "video"]


def normalize_and_probe(source, destination, output_format, *options):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ffmpeg_normalize",
            str(source),
            "-nt",
            "peak",
            *(["-ofmt", output_format] if output_format else []),
            *options,
            "-o",
            str(destination),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    probe = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "json",
            str(destination),
        ],
        text=True,
    )
    return [stream["codec_type"] for stream in json.loads(probe)["streams"]]


@pytest.mark.parametrize(
    "extension, source_format, output_format, expected_format, expected_status",
    [
        ("wav", "wav", "flac", "flac", "normalized"),
        ("mkv", "matroska", "wav", "wav", "normalized"),
        ("wav", "matroska", "wav", "wav", "normalized"),
        ("wav", "wav", "wav", "wav", "skipped"),
        ("mkv", "matroska", "matroska", "matroska,webm", "skipped"),
        ("wav", "wav", None, "wav", "skipped"),
    ],
)
def test_threshold_respects_explicit_output_format(
    tmp_path, extension, source_format, output_format, expected_format, expected_status
):
    source = tmp_path / f"input.{extension}"
    destination = tmp_path / f"output.{extension}"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-c:a",
            "pcm_s16le",
            "-f",
            source_format,
            str(source),
        ],
        check=True,
    )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ffmpeg_normalize",
            str(source),
            "-nt",
            "peak",
            "--threshold",
            "90",
            "--print-stats",
            *(["-ofmt", output_format] if output_format else []),
            "-o",
            str(destination),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    probe = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=format_name",
            "-of",
            "json",
            str(destination),
        ],
        text=True,
    )
    assert json.loads(probe)["format"]["format_name"] == expected_format
    stats = json.loads(result.stdout)
    assert stats
    assert all(row["status"] == expected_status for row in stats)
    if expected_status == "skipped":
        assert destination.read_bytes() == source.read_bytes()
