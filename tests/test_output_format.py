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


def normalize_and_probe(source, destination, output_format):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ffmpeg_normalize",
            str(source),
            "-nt",
            "peak",
            *(["-ofmt", output_format] if output_format else []),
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
