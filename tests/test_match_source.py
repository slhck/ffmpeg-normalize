"""Tests for --match-source, which keeps codec, bitrate and container of the input."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from mutagen.mp3 import MP3

from ffmpeg_normalize import FFmpegNormalize, FFmpegNormalizeError
from ffmpeg_normalize._match_source import (
    _count_channels,
    _limit_bitrate,
    _parse_source_info,
)

# a tone with changing volume plus bursts of noise, so that encoders need the bitrate
SOURCE = (
    "aevalsrc=exprs="
    "0.15*sin(2*PI*220*t)*(0.6+0.4*sin(3*t))+0.1*(random(0)-0.5)*gt(mod(t\\,2)\\,1)"
    "|0.15*sin(2*PI*330*t)*(0.6+0.4*cos(2*t))+0.1*(random(1)-0.5)*gt(mod(t\\,3)\\,1)"
    ":s={rate}:d={duration}"
)
SURROUND = "pan=5.1(side)|FL=c0|FR=c1|FC=0.5*c0|LFE=0.1*c1|SL=0.3*c0|SR=0.3*c1"


def _ffmpeg(*args: str | Path) -> None:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *(str(arg) for arg in args)], check=True
    )


def _make(path: Path, *args: str, rate: int = 44100, duration: int = 6) -> Path:
    source = SOURCE.format(rate=rate, duration=duration)
    _ffmpeg("-f", "lavfi", "-i", source, *args, path)
    return path


def _run(*args: str | Path, ok: bool = True) -> str:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ffmpeg_normalize",
            *(str(arg) for arg in args),
            "--no-progress",
        ],
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) is ok, result.stderr
    # the log is wrapped at the terminal width
    return " ".join(result.stderr.split())


def _match(path: Path, *args: str, ok: bool = True) -> tuple[Path, str]:
    folder = path.parent / "out"
    log = _run(path, "--match-source", "-of", folder, *args, ok=ok)
    return folder / path.name, log


def _streams(path: Path, kind: str = "a") -> list[dict[str, Any]]:
    output = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", kind]
        + ["-show_streams", "-show_chapters", "-of", "json", str(path)]
    )
    return json.loads(output)["streams"]


def _codecs(path: Path) -> list[str]:
    return [stream["codec_name"] for stream in _streams(path)]


def _bitrate(path: Path, index: int = 0) -> float:
    """Average bitrate from the packet sizes."""
    output = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", f"a:{index}"]
        + ["-show_entries", "packet=size", "-of", "csv=p=0", str(path)],
        text=True,
    )
    size = sum(int(line.strip(",")) for line in output.split())
    duration = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration"]
        + ["-of", "csv=p=0", str(path)],
        text=True,
    )
    return size * 8 / float(duration)


def test_off_by_default(tmp_path: Path) -> None:
    """Without the option, the output is still PCM in MKV."""
    source = _make(tmp_path / "in.mp3", "-b:a", "128k")
    _run(source, "-of", tmp_path / "out")
    output = tmp_path / "out" / "in.mkv"
    assert _codecs(output) == ["pcm_s16le"]


@pytest.mark.parametrize(
    "name, args, codec",
    [
        ("cbr.mp3", ["-b:a", "128k"], "mp3"),
        ("vbr.mp3", ["-q:a", "2"], "mp3"),
        # without a Xing header, ffmpeg reports a wrong bitrate and duration
        ("noxing.mp3", ["-q:a", "2", "-write_xing", "0"], "mp3"),
        # reported with the bitrate of the first frame
        ("vbr.mkv", ["-c:a", "libmp3lame", "-q:a", "2"], "mp3"),
        ("aac.m4a", ["-b:a", "128k"], "aac"),
        ("aac.m4b", ["-c:a", "aac", "-b:a", "96k"], "aac"),
        ("aac.mkv", ["-c:a", "aac", "-b:a", "128k"], "aac"),
        ("aac.aac", ["-b:a", "128k"], "aac"),
        ("aac.ts", ["-c:a", "aac", "-b:a", "128k"], "aac"),
        ("opus.opus", ["-c:a", "libopus", "-b:a", "96k"], "opus"),
        ("opus.webm", ["-c:a", "libopus", "-b:a", "96k"], "opus"),
        # reported with a nominal bitrate
        ("vorbis.ogg", ["-c:a", "libvorbis", "-q:a", "4"], "vorbis"),
        ("mp2.mp2", ["-b:a", "192k"], "mp2"),
        ("ac3.ac3", ["-b:a", "192k"], "ac3"),
        ("wma.wma", ["-c:a", "wmav2", "-b:a", "128k"], "wmav2"),
        ("UPPER.MP3", ["-b:a", "64k"], "mp3"),
    ],
)
def test_lossy(tmp_path: Path, name: str, args: list[str], codec: str) -> None:
    source = _make(tmp_path / name, *args, duration=10)
    output, _ = _match(source)
    assert _codecs(output)[0] == codec
    assert _streams(output)[0]["sample_rate"] == _streams(source)[0]["sample_rate"]
    assert 0.8 < output.stat().st_size / source.stat().st_size < 1.2


@pytest.mark.parametrize(
    "name, args, codec, bits",
    [
        ("16.flac", ["-sample_fmt", "s16"], "flac", 16),
        ("24.flac", ["-sample_fmt", "s32"], "flac", 24),
        ("16.m4a", ["-c:a", "alac", "-sample_fmt", "s16p"], "alac", 16),
        ("24.m4a", ["-c:a", "alac", "-sample_fmt", "s32p"], "alac", 24),
        ("16.wav", ["-c:a", "pcm_s16le"], "pcm_s16le", 16),
        ("24.wav", ["-c:a", "pcm_s24le"], "pcm_s24le", 24),
        ("float.wav", ["-c:a", "pcm_f32le"], "pcm_f32le", 32),
        ("24.aiff", ["-c:a", "pcm_s24be"], "pcm_s24be", 24),
        ("24.mkv", ["-c:a", "flac", "-sample_fmt", "s32"], "flac", 24),
    ],
)
def test_lossless(
    tmp_path: Path, name: str, args: list[str], codec: str, bits: int
) -> None:
    source = _make(tmp_path / name, *args, rate=96000, duration=3)
    output, log = _match(source)
    stream = _streams(output)[0]
    assert stream["codec_name"] == codec
    assert int(stream.get("bits_per_raw_sample") or stream["bits_per_sample"]) == bits
    assert stream["sample_rate"] == "96000"
    assert "--match-source" not in log


def _make_multi(path: Path) -> Path:
    return _make(
        path,
        "-filter_complex",
        f"[0:a]asplit[a][b];[a]{SURROUND}[c]",
        *("-map", "[c]", "-map", "[b]"),
        *("-c:a:0", "ac3", "-b:a:0", "448k", "-c:a:1", "aac", "-b:a:1", "128k"),
        *("-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=deu"),
        rate=48000,
    )


def test_streams_keep_their_own_codec(tmp_path: Path) -> None:
    source = _make_multi(tmp_path / "multi.mkv")
    output, _ = _match(source, "--write-encoder-settings")
    streams = _streams(output)
    assert [s["codec_name"] for s in streams] == ["ac3", "aac"]
    assert [s["channels"] for s in streams] == [6, 2]
    assert [s["tags"]["language"] for s in streams] == ["eng", "deu"]
    for index in (0, 1):
        expected = _bitrate(source, index)
        assert _bitrate(output, index) == pytest.approx(expected, rel=0.1)

    settings = [s["tags"]["ENCODER_SETTINGS"] for s in streams]
    assert settings[0].startswith("-c:a ac3 -b:a 448000 -ar 48000 -af loudnorm=")
    assert settings[1].startswith("-c:a aac -b:a 1")
    assert " -ar 48000 " in settings[1]


def test_stream_selection(tmp_path: Path) -> None:
    """Settings go to the right output streams next to copied ones."""
    source = _make_multi(tmp_path / "multi.mkv")
    # output: normalized AAC, then the copied AC-3
    output, _ = _match(source, "-as", "1", "--keep-other-audio")
    assert _codecs(output) == ["aac", "ac3"]
    assert _bitrate(output, 0) == pytest.approx(_bitrate(source, 1), rel=0.1)
    assert _bitrate(output, 1) == pytest.approx(_bitrate(source, 0), rel=0.01)

    output, _ = _match(source, "--keep-original-audio", "-f")
    assert _codecs(output) == ["ac3", "aac", "ac3", "aac"]


def test_dynamic_mode_keeps_sample_rate(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.flac", "-sample_fmt", "s16", rate=48000)
    output, log = _match(source, "--dynamic")
    assert _streams(output)[0]["sample_rate"] == "48000"
    assert "192 kHz" not in log


def test_verify(tmp_path: Path) -> None:
    source = _make_multi(tmp_path / "multi.mkv")
    folder = tmp_path / "out"
    normalizer = FFmpegNormalize(match_source=True, verify=True, target_level=-30)
    folder.mkdir()
    normalizer.add_media_file(str(source), str(folder / "multi.mkv"))
    normalizer.run_normalization()
    rows = normalizer.get_summary()
    assert [row["status"] for row in rows] == ["normalized"] * 2
    assert [row.get("verification", {}).get("passed") for row in rows] == [True] * 2


def test_unencodable_codec_warns(tmp_path: Path) -> None:
    source = _make(
        tmp_path / "dts.mkv",
        *("-af", SURROUND, "-c:a", "dca", "-strict", "-2", "-b:a", "768k"),
        rate=48000,
    )
    output, log = _match(source)
    stream = _streams(output)[0]
    assert (stream["codec_name"], stream["channels"]) == ("ac3", 6)
    # the highest AC-3 bitrate
    assert "--match-source" in log
    assert "'ac3' at 640000" in log


def test_truehd_becomes_flac(tmp_path: Path) -> None:
    source = _make(
        tmp_path / "thd.mkv",
        *("-af", SURROUND, "-c:a", "truehd", "-strict", "-2", "-sample_fmt", "s32p"),
        rate=48000,
    )
    output, log = _match(source)
    stream = _streams(output)[0]
    assert (stream["codec_name"], stream["channels"]) == ("flac", 6)
    assert stream["bits_per_raw_sample"] == "24"
    assert "--match-source" in log and "'flac'" in log


def test_unwritable_extension_fails(tmp_path: Path) -> None:
    """ffmpeg has no muxer for this extension, so report what to do."""
    source = _make(tmp_path / "in.flac")
    renamed = source.rename(tmp_path / "in.ape")
    _, log = _match(renamed, ok=False)
    assert "--match-source" in log and "-ext" in log


def test_opus_surround_layout(tmp_path: Path) -> None:
    """libopus rejects 5.1(side), which AC-3 uses, unless it is renamed to 5.1."""
    source = _make(tmp_path / "in.mkv", "-af", SURROUND, "-c:a", "ac3", "-b:a", "448k")
    output, log = _match(source, "-ext", "webm")
    streams = _streams(output.with_suffix(".webm"))
    assert (streams[0]["codec_name"], streams[0]["channels"]) == ("opus", 6)
    assert streams[0]["sample_rate"] == "48000"
    assert "--match-source" in log and "'libopus'" in log


@pytest.mark.parametrize(
    "source_args, output_name, codec",
    [
        (["-c:a", "aac"], "out.mp4", "aac"),
        (["-c:a", "libopus"], "out.m4a", "aac"),
        (["-c:a", "aac"], "out.mp3", "mp3"),
        (["-c:a", "libmp3lame"], "out.wav", "pcm_s16le"),
        (["-c:a", "pcm_s24le"], "out.aiff", "pcm_s24be"),
        (["-c:a", "pcm_s16le"], "out.m4a", "alac"),
        (["-c:a", "pcm_s16le"], "out.flac", "flac"),
        (["-c:a", "flac"], "out.mp3", "mp3"),
    ],
)
def test_codec_suits_output_file(
    tmp_path: Path, source_args: list[str], output_name: str, codec: str
) -> None:
    source = _make(tmp_path / "in.mkv", *source_args, duration=3)
    output = tmp_path / output_name
    _run(source, "--match-source", "-o", output)
    assert _codecs(output) == [codec]


def test_bluray_pcm_stays_lossless(tmp_path: Path) -> None:
    """MPEG-TS stores no PCM but Blu-ray PCM, so keep it in another .m2ts file."""
    source = _make(tmp_path / "in.m2ts", "-c:a", "pcm_bluray", duration=3)
    source = source.rename(tmp_path / "in.mts")
    output = tmp_path / "out.m2ts"
    _run(source, "--match-source", "-o", output)
    assert _codecs(output) == ["pcm_bluray"]


def test_surround_to_mp3_warns_about_downmix(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.mkv", "-af", SURROUND, "-c:a", "ac3", "-b:a", "448k")
    output = tmp_path / "out.mp3"
    log = _run(source, "--match-source", "-o", output)
    assert _streams(output)[0]["channels"] == 2
    assert "--match-source" in log and "from 6 to 2" in log
    # 448k for 6 channels is about 149k for two
    assert _bitrate(output) == pytest.approx(160_000, rel=0.05)


def test_explicit_options_win(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.mp3", "-b:a", "128k", duration=10)

    output, _ = _match(source, "-b:a", "64k")
    assert _bitrate(output) == pytest.approx(64_000, rel=0.05)

    # the extension from the option, the bitrate still from the source
    output, _ = _match(source, "-c:a", "aac", "-ext", "m4a")
    output = output.with_suffix(".m4a")
    assert _codecs(output) == ["aac"]
    assert _bitrate(output) == pytest.approx(128_000, rel=0.15)

    output, _ = _match(source, "-ar", "48000", "-f")
    assert _streams(output)[0]["sample_rate"] == "48000"

    # also if the given value is the default
    output, _ = _match(source, "-ext", "mkv")
    assert _codecs(output.with_suffix(".mkv")) == ["mp3"]

    output, _ = _match(source, "-c:a", "pcm_s16le", "-ext", "wav")
    assert _codecs(output.with_suffix(".wav")) == ["pcm_s16le"]


def test_filters_that_resample(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.flac", rate=48000)
    output, _ = _match(source, "-pof", "aresample=32000")
    assert _streams(output)[0]["sample_rate"] == "32000"


def test_output_format(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.mkv", "-c:a", "libopus", "-b:a", "96k")
    output, _ = _match(source, "-ofmt", "ipod", "-ext", "m4a")
    assert _codecs(output.with_suffix(".m4a")) == ["aac"]


def test_audio_channels_scale_bitrate(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.mkv", "-af", SURROUND, "-c:a", "ac3", "-b:a", "384k")
    output, _ = _match(source, "-ac", "2")
    stream = _streams(output)[0]
    assert (stream["codec_name"], stream["channels"]) == ("ac3", 2)
    assert int(stream["bit_rate"]) == 128_000


def test_preset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    presets = tmp_path / "config" / "ffmpeg-normalize" / "presets"
    presets.mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    (presets / "match.json").write_text('{"match-source": true}')
    (presets / "ext.json").write_text('{"match-source": true, "extension": "mkv"}')
    source = _make(tmp_path / "in.mp3", "-b:a", "128k")

    _run(source, "--preset", "match", "-of", tmp_path / "a")
    assert _codecs(tmp_path / "a" / "in.mp3") == ["mp3"]
    _run(source, "--preset", "ext", "-of", tmp_path / "b")
    assert _codecs(tmp_path / "b" / "in.mkv") == ["mp3"]


def test_api_default_codec_is_not_explicit(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.mp3", "-b:a", "128k")
    output = tmp_path / "out.mp3"
    normalizer = FFmpegNormalize(match_source=True)
    normalizer.add_media_file(str(source), str(output))
    normalizer.run_normalization()
    assert _codecs(output) == ["mp3"]

    # PCM given by the caller still wins, and still does not fit into MP3
    normalizer = FFmpegNormalize(match_source=True, audio_codec="pcm_s16le")
    with pytest.raises(FFmpegNormalizeError, match="PCM"):
        normalizer.add_media_file(str(source), str(output))


def test_threshold_skips(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.mp3", "-b:a", "128k")
    output, _ = _match(source, "--threshold", "90")
    assert output.read_bytes() == source.read_bytes()


def test_replaygain_ignores_option(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.mp3", "-b:a", "128k")
    before = _bitrate(source)
    output, log = _match(source, "--replaygain")
    assert "--match-source" in log and "--replaygain" in log
    assert not output.exists()
    assert _bitrate(source) == pytest.approx(before, rel=0.01)
    tags = MP3(source).tags
    assert tags is not None and "TXXX:REPLAYGAIN_TRACK_GAIN" in tags


def test_batch_with_mixed_files(tmp_path: Path) -> None:
    files = [
        _make(tmp_path / "in.mp3", "-b:a", "128k"),
        _make(tmp_path / "in.flac"),
        _make(tmp_path / "in.m4a", "-b:a", "128k"),
    ]
    folder = tmp_path / "out"
    _run(*files, "--match-source", "--batch", "-nt", "rms", "-t", "-25", "-of", folder)
    codecs = [_codecs(folder / path.name)[0] for path in files]
    assert codecs == ["mp3", "flac", "aac"]


def test_in_place(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.mp3", "-b:a", "128k")
    size = source.stat().st_size
    _run(source, "--match-source", "-of", tmp_path, "-f")
    assert _codecs(source) == ["mp3"]
    assert source.stat().st_size == pytest.approx(size, rel=0.05)


@pytest.mark.parametrize("name", ["cover.mp3", "cover.m4a", "cover.flac"])
def test_cover_art(tmp_path: Path, name: str) -> None:
    cover = tmp_path / "cover.png"
    _ffmpeg("-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", cover)
    audio = _make(tmp_path / f"audio{Path(name).suffix}")
    source = tmp_path / name
    _ffmpeg(
        *("-i", audio, "-i", cover, "-map", "0", "-map", "1", "-c", "copy"),
        *("-disposition:v", "attached_pic", source),
    )
    output, _ = _match(source)
    pictures = _streams(output, "v")
    assert [p["codec_name"] for p in pictures] == ["png"]
    assert pictures[0]["disposition"]["attached_pic"] == 1


@pytest.mark.parametrize("name", ["book.m4a", "book.m4b"])
def test_chapters(tmp_path: Path, name: str) -> None:
    metadata = tmp_path / "chapters.txt"
    metadata.write_text(
        ";FFMETADATA1\ntitle=Book\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=3000\ntitle=One\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=3000\nEND=6000\ntitle=Two\n"
    )
    audio = _make(tmp_path / "audio.m4a", "-b:a", "64k")
    source = tmp_path / name
    _ffmpeg("-i", audio, "-i", metadata, "-map_metadata", "1", "-c", "copy", source)
    output, _ = _match(source)
    chapters = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(output)]
        )
    )["chapters"]
    assert [chapter["tags"]["title"] for chapter in chapters] == ["One", "Two"]


def test_video_is_kept(tmp_path: Path) -> None:
    source = tmp_path / "video.mp4"
    shutil.copy(Path(__file__).parent / "test.mp4", source)
    output, _ = _match(source)
    assert _streams(output, "v")[0]["codec_name"] == "h264"
    assert _codecs(output) == _codecs(source)
    assert output.stat().st_size == pytest.approx(source.stat().st_size, rel=0.1)


def _mkv_info(encoder: str, written: str) -> list[str]:
    return [
        "Input #0, matroska,webm, from 'in.mkv':",
        "Metadata:",
        f"encoder         : {encoder}",
        "creation_time   : 2024-05-06T07:08:09.000000Z",
        "Duration: 01:59:56.66, start: 0.000000, bitrate: 5000 kb/s",
        "Stream #0:0: Video: h264 (High), yuv420p(progressive), 1920x1080, 24 fps",
        "Stream #0:1(eng): Audio: aac (LC), 48000 Hz, 5.1, fltp (default)",
        "Metadata:",
        "BPS-eng         : 238470",
        f"_STATISTICS_WRITING_DATE_UTC-eng: {written}",
        "Stream #0:10: Audio: aac (LC), 48000 Hz, stereo, fltp",
    ]


def test_statistics_tags() -> None:
    """The BPS tag is only used if mkvmerge wrote it for this very file."""
    current, stale = "2024-05-06 07:08:09", "2021-12-31 14:24:29"
    mkvmerge = "libebml v1.4.4 + libmatroska v1.7.1"
    info = _parse_source_info(_mkv_info(mkvmerge, current), 1)
    assert (info.codec, info.channels, info.bitrate) == ("aac", 6, 238470)
    assert _parse_source_info(_mkv_info(mkvmerge, stale), 1).bitrate is None
    assert _parse_source_info(_mkv_info("Lavf60.3.100", current), 1).bitrate is None
    assert _parse_source_info(_mkv_info(mkvmerge, current), 10).bitrate is None


def test_wrong_bps_tag_is_ignored(tmp_path: Path) -> None:
    source = _make(
        tmp_path / "in.mkv",
        *("-c:a", "aac", "-b:a", "128k", "-metadata:s:a:0", "BPS=1509000"),
        duration=10,
    )
    output, _ = _match(source)
    assert _bitrate(output) == pytest.approx(_bitrate(source), rel=0.1)


@pytest.mark.parametrize(
    "encoder, bitrate, rate, channels, expected",
    [
        ("libmp3lame", 500_000, 44100, 2, 320_000),
        ("libmp3lame", 122_000, 44100, 2, 128_000),
        ("libmp3lame", 200_000, 22050, 1, 160_000),
        ("libmp3lame", 200_000, 8000, 1, 64_000),
        ("libopus", 900_000, 48000, 2, 512_000),
        ("libopus", 900_000, 48000, 6, 900_000),
        ("ac3", 1_509_000, 48000, 6, 640_000),
        ("mp2", 213_000, 48000, 2, 224_000),
        ("aac", 700_000, 44100, 2, 529_200),
        ("libvorbis", 20_000, 44100, 2, 64_000),
        ("wmav2", 123_456, 44100, 2, 123_456),
    ],
)
def test_limit_bitrate(
    encoder: str, bitrate: int, rate: int, channels: int, expected: int
) -> None:
    assert _limit_bitrate(encoder, bitrate, rate, channels) == expected


@pytest.mark.parametrize(
    "layout, channels",
    [
        ("mono", 1),
        ("stereo", 2),
        ("5.1(side)", 6),
        ("7.1.4", 12),
        ("quad(side)", 4),
        ("16 channels", 16),
        ("6 channels (FL+FR+FC+LFE+BL+BR)", 6),
        ("something", None),
    ],
)
def test_count_channels(layout: str, channels: int | None) -> None:
    assert _count_channels(layout) == channels


def test_dry_run_does_not_run_the_post_filter(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.mp3", duration=1)
    marker = tmp_path / "marker"
    marker.write_text("keep")
    subprocess.run(
        [sys.executable, "-m", "ffmpeg_normalize", str(source), "--match-source"]
        + ["-n", "-pof", "astats=metadata=1,ametadata=mode=print:file=marker"],
        check=True,
        cwd=tmp_path,
    )
    assert marker.read_text() == "keep"


def test_endless_input_is_not_measured(tmp_path: Path) -> None:
    source = _make(tmp_path / "in.mp3", duration=1)
    output = tmp_path / "out.mp3"
    subprocess.run(
        [sys.executable, "-m", "ffmpeg_normalize", str(source), "--match-source"]
        + ["--dynamic", "-ei=-stream_loop -1", "-e=-t 2", "-o", str(output)],
        check=True,
        timeout=60,
    )
    info = MP3(output).info
    assert info is not None
    assert info.length == pytest.approx(2, abs=0.1)


@pytest.mark.parametrize("option", ["-strict", "-strict:a"])
def test_experimental_encoder_enabled_by_the_user(tmp_path: Path, option: str) -> None:
    source = _make(
        tmp_path / "in.mkv",
        *("-c:a", "dca", "-strict", "-2", "-b:a", "768k"),
        rate=48000,
        duration=2,
    )
    output, _ = _match(source, f"-e={option} -2")
    assert _codecs(output) == ["dts"]


def test_experimental_encoder_enabled_for_one_stream(tmp_path: Path) -> None:
    source = _make(
        tmp_path / "in.mkv",
        *("-map", "0:a", "-map", "0:a"),
        *("-c:a", "dca", "-strict", "-2", "-b:a", "768k"),
        rate=48000,
        duration=2,
    )
    output, _ = _match(source, "-e=-strict:a:1 -2")
    assert _codecs(output) == ["ac3", "dts"]
