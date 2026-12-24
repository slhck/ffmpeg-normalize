"""Check that normalized audio streams keep their disposition flags."""

import json
import subprocess
import sys

import pytest

from ffmpeg_normalize._media_file import _parse_dispositions

ACCESSIBLE = "comment+visual_impaired"


def make_input(path, audio, videos=0, subtitles=0):
    """Create a file with one audio stream per entry in audio, holding its flags.

    Video and subtitle streams come after the audio and have no flags.
    """
    srt = path.parent / "subtitle.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
    inputs = []
    for index in range(len(audio)):
        inputs += ["-f", "lavfi", "-i", f"sine=f={440 * (index + 1)}:d=2"]
    inputs += ["-f", "lavfi", "-i", "color=s=64x64:r=5:d=2"] * videos
    inputs += ["-i", srt] * subtitles
    options = ["-c:a", "aac", "-c:v", "mpeg4"]
    for index in range(len(audio) + videos + subtitles):
        options += ["-map", str(index)]
    for index, flags in enumerate(audio):
        options += [f"-disposition:a:{index}", flags]
    for index in range(videos):
        options += [f"-disposition:v:{index}", "0"]
    for index in range(subtitles):
        options += [f"-disposition:s:{index}", "0"]
    subprocess.check_call(["ffmpeg", "-v", "error", *inputs, *options, path])
    return path


def normalize(source, output, *arguments):
    result = subprocess.run(
        [sys.executable, "-m", "ffmpeg_normalize", str(source), "-o", str(output)]
        + ["-c:a", "aac", *arguments],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result


def get_flags(path, stream_type="audio"):
    """Return the flags of each stream of a type, joined like -disposition's."""
    output = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", path]
    )
    return [
        "+".join(name for name, value in stream["disposition"].items() if value)
        for stream in json.loads(output)["streams"]
        if stream["codec_type"] == stream_type
    ]


@pytest.mark.parametrize(
    "line,expected",
    [
        ("Stream #0:0: Audio: aac (LC), 44100 Hz, mono, fltp", []),
        ("Stream #0:0(eng): Audio: aac (LC), 44100 Hz, fltp (default)", ["default"]),
        (
            "Stream #0:1[0x2](ger): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, "
            "mono, fltp, 70 kb/s (comment) (hearing impaired) (visual impaired)",
            ["comment", "hearing_impaired", "visual_impaired"],
        ),
        (
            "Stream #0:0: Audio: flac, 48000 Hz, stereo, s32 (24 bit) (non-diegetic)",
            ["non_diegetic"],
        ),
        # language tags are free text
        ("Stream #0:1(dub): Audio: aac (LC), 44100 Hz, mono, fltp", []),
        ("Stream #0:1(default): Audio: aac (LC), 44100 Hz, mono, fltp", []),
        # unknown to us, so it must not reach the command line
        ("Stream #0:0: Audio: aac, 44100 Hz, fltp (new flag) (dub)", ["dub"]),
        ("Stream #0:2: Subtitle: subrip (srt) (default)", ["default"]),
    ],
)
def test_parses_only_dispositions(line, expected):
    assert _parse_dispositions(line) == expected


def test_keeps_flags(tmp_path):
    flags = [
        "default",
        ACCESSIBLE,
        "original",
        "dub",
        "forced+hearing_impaired",
        "0",
    ]
    source = make_input(tmp_path / "in.mkv", flags)
    output = tmp_path / "out.mkv"

    normalize(source, output)

    assert get_flags(output) == flags[:-1] + [""]


def test_keeps_flags_in_mp4(tmp_path):
    source = make_input(tmp_path / "in.mp4", ["default", ACCESSIBLE, "dub"])
    output = tmp_path / "out.mp4"

    normalize(source, output)

    first, second, third = get_flags(output)
    assert (first, third) == ("default", "dub")
    # ffmpeg may read the MP4 marker for visual_impaired as descriptions, too
    assert second.startswith(ACCESSIBLE)


def test_keeps_flags_when_overwriting_input(tmp_path):
    source = make_input(tmp_path / "in.mkv", ["default", ACCESSIBLE])

    normalize(source, source, "-f")

    assert get_flags(source) == ["default", ACCESSIBLE]


def test_without_default_first_streams_still_become_default(tmp_path):
    # ffmpeg marks the first stream of each type if there are several, but
    # would stop doing so for all of them once a -disposition is given
    source = make_input(tmp_path / "in.mkv", ["dub", ACCESSIBLE], 2, 2)
    output = tmp_path / "out.mkv"

    normalize(source, output)

    assert get_flags(output) == ["default+dub", ACCESSIBLE]
    assert get_flags(output, "video") == ["default", ""]
    assert get_flags(output, "subtitle") == ["default", ""]


def test_without_default_first_subtitle_keeps_other_flags(tmp_path):
    plain = make_input(tmp_path / "plain.mkv", ["dub", ACCESSIBLE], 0, 2)
    source = tmp_path / "in.mkv"
    subprocess.check_call(
        ["ffmpeg", "-v", "error", "-i", plain, "-map", "0", "-c", "copy"]
        + ["-disposition:s:0", "forced", source]
    )
    output = tmp_path / "out.mkv"

    normalize(source, output)

    assert get_flags(output, "subtitle") == ["default+forced", ""]


def test_without_default_single_stream_stays_non_default(tmp_path):
    source = make_input(tmp_path / "in.mkv", [ACCESSIBLE], 1, 1)
    output = tmp_path / "out.mkv"

    normalize(source, output)

    assert get_flags(output) == [ACCESSIBLE]
    assert get_flags(output, "video") == [""]
    assert get_flags(output, "subtitle") == [""]


def test_without_default_cover_art_is_not_made_default(tmp_path):
    plain = make_input(tmp_path / "plain.mkv", ["0", ACCESSIBLE])
    cover = tmp_path / "cover.png"
    subprocess.check_call(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:d=1:r=1"]
        + ["-frames:v", "1", cover]
    )
    source = tmp_path / "in.mkv"
    subprocess.check_call(
        ["ffmpeg", "-v", "error", "-i", plain, "-map", "0", "-c", "copy"]
        + ["-disposition:a:0", "0", "-attach", cover, "-attach", cover]
        + ["-metadata:s:t", "mimetype=image/png", source]
    )
    output = tmp_path / "out.mkv"

    normalize(source, output)

    assert get_flags(output) == ["default", ACCESSIBLE]
    assert get_flags(output, "video") == ["", ""]


@pytest.mark.parametrize(
    "audio,arguments,expected",
    [
        (["default", ACCESSIBLE], ["--audio-streams", "1"], [ACCESSIBLE]),
        # normalized streams come first in the output
        (
            ["default", ACCESSIBLE, "dub"],
            ["--audio-streams", "1", "--keep-other-audio"],
            [ACCESSIBLE, "default", "dub"],
        ),
        (
            ["dub", ACCESSIBLE],
            ["--audio-streams", "1", "--keep-other-audio"],
            [f"default+{ACCESSIBLE}", "dub"],
        ),
        (
            [ACCESSIBLE, "default+original"],
            ["--audio-default-only", "--keep-other-audio"],
            ["default+original", ACCESSIBLE],
        ),
        # the copies lose default, but nothing else
        (
            ["default+original", ACCESSIBLE],
            ["--keep-original-audio"],
            ["default+original", ACCESSIBLE, "original", ACCESSIBLE],
        ),
        (
            ["original", ACCESSIBLE],
            ["--keep-original-audio"],
            ["original", ACCESSIBLE, "original", ACCESSIBLE],
        ),
        # flags are not metadata tags
        (["default", ACCESSIBLE], ["--metadata-disable"], ["default", ACCESSIBLE]),
        # the user has the last word
        (
            ["default", ACCESSIBLE],
            ["-e=-disposition:a:1 lyrics+forced"],
            ["default", "forced"],
        ),
    ],
)
def test_flags_follow_selected_streams(tmp_path, audio, arguments, expected):
    source = make_input(tmp_path / "in.mkv", audio)
    output = tmp_path / "out.mkv"

    normalize(source, output, *arguments)

    assert get_flags(output) == expected


@pytest.mark.parametrize("extension", ["m4a", "mov", "mp3"])
def test_container_without_flags_does_not_fail(tmp_path, extension):
    source = make_input(tmp_path / "in.mkv", ["default", ACCESSIBLE])
    output = tmp_path / f"out.{extension}"
    codec = ["-c:a", "libmp3lame"] if extension == "mp3" else []

    normalize(source, output, *codec)

    assert not any("comment" in flags for flags in get_flags(output))


def test_command_is_unchanged_without_flags(tmp_path):
    source = make_input(tmp_path / "in.mkv", ["0", "0"])

    result = normalize(source, tmp_path / "out.mkv", "--dry-run", "--debug")

    assert "-filter_complex" in result.stderr
    assert "-disposition" not in result.stderr


def test_threshold_skip_keeps_flags(tmp_path):
    source = make_input(tmp_path / "in.mkv", ["default", ACCESSIBLE])
    output = tmp_path / "out.mkv"

    result = normalize(source, output, "--threshold", "90", "--print-stats")

    assert {s["status"] for s in json.loads(result.stdout)} == {"skipped"}
    assert output.read_bytes() == source.read_bytes()


def test_replaygain_keeps_flags(tmp_path):
    source = make_input(tmp_path / "in.mp4", ["default", ACCESSIBLE])
    before = get_flags(source)

    # only writes tags to the input file
    normalize(source, tmp_path / "out.mp4", "--replaygain")

    assert b"REPLAYGAIN_TRACK_GAIN" in source.read_bytes().upper()
    assert get_flags(source) == before
