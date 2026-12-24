"""Check that --linear applies one constant gain, and that warnings point to it."""

import array
import json
import math
import re
import subprocess
import sys

import pytest

from ffmpeg_normalize import FFmpegNormalize
from ffmpeg_normalize._errors import FFmpegNormalizeError

# 6 s quiet, then 6 s loud: a loudness range far above the default target of 7
WIDE = "anoisesrc=d=12:a=0.5:seed=1,volume='if(lt(t,6),0.08,0.5)':eval=frame"
# A short full-scale click every 2 s on top of a quiet tone: peaks limit the gain
PEAKY = "aevalsrc='0.02*sin(2*PI*440*t)*(1+sin(PI*t))+0.9*lt(mod(t,2),0.002)':d=10"
STEADY = "sine=d=5,volume=0.5"


def run_cli(*arguments):
    return subprocess.run(
        [sys.executable, "-m", "ffmpeg_normalize", *map(str, arguments)],
        capture_output=True,
        text=True,
    )


def make(path, source, *options):
    subprocess.check_call(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source]
        + ["-ar", "48000", "-c:a", "pcm_f32le", *options, str(path)]
    )
    return path


def level(path, start, end, stream):
    """RMS level in dB of a section of the decoded audio."""
    data = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:a:{stream}"]
        + ["-af", f"atrim={start}:{end}", "-ac", "1", "-ar", "48000"]
        + ["-f", "f32le", "-"]
    )
    samples = array.array("f", data)
    assert samples
    return 10 * math.log10(sum(x * x for x in samples) / len(samples))


def gains(source, output, sections, stream=0):
    return [
        level(output, start, end, stream) - level(source, start, end, stream)
        for start, end in sections
    ]


def measure(path):
    """
    Integrated loudness and true peak, independent of loudnorm.

    The loudness differs by up to 0.3 LU, as loudnorm measures at 192 kHz.
    """
    output = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path)]
        + ["-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-"],
        capture_output=True,
        text=True,
    ).stderr
    loudness = re.findall(r"I:\s+(\S+) LUFS", output)[-1]
    peak = re.findall(r"Peak:\s+(\S+) dBFS", output)[-1]
    return float(loudness), float(peak)


def sample_rate(path):
    return subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "stream=sample_rate"]
        + ["-of", "csv=p=0", str(path)],
        text=True,
    ).strip()


def normalize(files, **options):
    normalizer = FFmpegNormalize(audio_codec="pcm_f32le", **options)
    for source, output in files:
        normalizer.add_media_file(str(source), str(output))
    normalizer.run_normalization()
    return normalizer


WIDE_SECTIONS = [(1, 5), (7, 11)]


def test_wide_range_gets_constant_gain(tmp_path):
    source = make(tmp_path / "in.wav", WIDE)
    default, linear = tmp_path / "default.wav", tmp_path / "linear.wav"
    normalize([(source, default)])
    normalizer = normalize([(source, linear)], linear=True, verify=True)

    # without the option, loudnorm goes dynamic, so the check below means something
    quiet, loud = gains(source, default, WIDE_SECTIONS)
    assert abs(quiet - loud) > 1

    quiet, loud = gains(source, linear, WIDE_SECTIONS)
    assert quiet == pytest.approx(loud, abs=0.01)
    (row,) = normalizer.get_summary()
    assert row["status"] == "normalized"
    assert row["gain"] == pytest.approx(quiet, abs=0.01)
    assert row["output_level"] == pytest.approx(-23)
    assert row["verification"]["passed"] is True
    loudness, peak = measure(linear)
    assert loudness == pytest.approx(-23, abs=0.35)
    assert peak <= -2
    # dynamic mode would resample to 192 kHz
    assert sample_rate(linear) == "48000"


@pytest.mark.parametrize("extra", [[], ["--dual-mono"], ["--offset", "3"]])
def test_target_is_lowered_for_true_peak(tmp_path, extra):
    source = make(tmp_path / "in.wav", PEAKY)
    output = tmp_path / "out.wav"
    result = run_cli(
        source, "-o", output, "-t", "-10", "--linear", *extra, "--verify", "-p"
    )
    assert result.returncode == 0, result.stderr
    log = " ".join(result.stderr.split())
    match = re.search(
        r"target of (-\S+) LUFS, (\S+) LU below the requested -10.00", log
    )
    assert match, result.stderr
    target, below = map(float, match.groups())
    assert below > 1
    assert target == pytest.approx(-10 - below, abs=0.02)

    (stats,) = json.loads(result.stdout)
    assert stats["verification"]["passed"] is True
    assert stats["verification"]["expected_level"] == pytest.approx(target, abs=0.01)
    # lowered only as far as needed
    assert stats["verification"]["output_peak"] == pytest.approx(-2.1, abs=0.15)
    first, second = gains(source, output, [(0.1, 1.9), (8.1, 9.9)])
    assert first == pytest.approx(second, abs=0.01)


def test_target_is_kept_when_peaks_allow_it(tmp_path):
    source = make(tmp_path / "in.wav", PEAKY)
    result = run_cli(source, "-o", tmp_path / "out.wav", "-t", "-40", "--linear")
    assert result.returncode == 0
    assert "below the requested" not in result.stderr
    assert measure(tmp_path / "out.wav")[0] == pytest.approx(-40, abs=0.35)


@pytest.mark.parametrize(
    "source_filter,sections",
    [
        # loudness range of zero, for which loudnorm always uses dynamic mode
        (STEADY, [(0.5, 1), (4, 4.5)]),
        ("sine=d=1,volume='if(lt(t,0.5),0.5,5)':eval=frame", [(0, 0.4), (0.6, 1)]),
        # louder than 0 LUFS, which loudnorm does not accept as input loudness
        ("anoisesrc=d=5:a=1:seed=1,volume=20dB", [(0.5, 1), (4, 4.5)]),
    ],
    ids=["steady", "short", "too-loud"],
)
def test_cases_in_which_loudnorm_cannot_be_linear(tmp_path, source_filter, sections):
    source = make(tmp_path / "in.wav", source_filter)
    output = tmp_path / "out.wav"
    normalizer = normalize([(source, output)], linear=True, verify=True)
    (row,) = normalizer.get_summary()
    assert row["verification"]["passed"] is True
    first, second = gains(source, output, sections)
    assert first == pytest.approx(second, abs=0.02)
    assert first == pytest.approx(row["gain"], abs=0.02)
    assert abs(first) > 0.5


@pytest.mark.parametrize("source_filter", ["anullsrc=d=2", "sine=d=0.2"])
def test_unmeasurable_input_stays_unchanged(tmp_path, source_filter):
    source = make(tmp_path / "in.wav", source_filter)
    normalizer = normalize([(source, tmp_path / "out.wav")], linear=True)
    (row,) = normalizer.get_summary()
    assert row["status"] == "normalized"
    assert row["gain"] == 0


def test_streams_are_limited_separately(tmp_path):
    source, output = tmp_path / "in.mka", tmp_path / "out.mka"
    subprocess.check_call(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", WIDE]
        + ["-f", "lavfi", "-i", PEAKY, "-map", "0", "-map", "1"]
        + ["-c:a", "pcm_f32le", str(source)]
    )
    normalizer = normalize([(source, output)], linear=True, verify=True)
    wide, peaky = normalizer.get_summary()
    assert wide["output_level"] == pytest.approx(-23)
    assert peaky["output_level"] < -24
    assert wide["verification"]["passed"] and peaky["verification"]["passed"]
    for stream, sections in enumerate([WIDE_SECTIONS, [(0.1, 1.9), (8.1, 9.9)]]):
        first, second = gains(source, output, sections, stream)
        assert first == pytest.approx(second, abs=0.01)


@pytest.mark.parametrize("lower_only,target", [(False, -14), (True, -14), (True, -50)])
def test_batch_applies_one_gain_to_all_files(tmp_path, lower_only, target):
    files = [
        (make(tmp_path / f"in{index}.wav", source), tmp_path / f"out{index}.wav")
        for index, source in enumerate([WIDE, PEAKY, STEADY])
    ]
    normalizer = normalize(
        files,
        linear=True,
        batch=True,
        lower_only=lower_only,
        target_level=target,
        verify=True,
    )
    rows = normalizer.get_summary()
    assert [row["status"] for row in rows] == ["normalized"] * 3
    assert all(row["verification"]["passed"] for row in rows)
    measured = [gains(source, output, [(0.1, 1.9)])[0] for source, output in files]
    assert measured == pytest.approx([rows[0]["gain"]] * 3, abs=0.02)
    assert max(row["output_peak"] for row in rows) <= -2
    if lower_only:
        assert max(measured) <= 0.01


def test_batch_reports_lowered_target_once(tmp_path):
    sources = [make(tmp_path / f"{i}.wav", PEAKY) for i in range(2)]
    result = run_cli(*sources, "-of", tmp_path / "out", "--batch", "--linear")
    assert result.returncode == 0, result.stderr
    log = " ".join(result.stderr.split())
    assert len(re.findall("Reducing album gain by", log)) == 1
    assert "For true album normalization" not in log


def test_lower_only_never_raises_the_level(tmp_path):
    quiet = make(tmp_path / "quiet.wav", STEADY + ",volume=-20dB")
    loud = make(tmp_path / "loud.wav", WIDE)
    normalizer = normalize(
        [(quiet, tmp_path / "a.wav"), (loud, tmp_path / "b.wav")],
        linear=True,
        lower_only=True,
        target_level=-30,
    )
    quiet_row, loud_row = normalizer.get_summary()
    assert quiet_row["gain"] == 0
    assert loud_row["output_level"] == pytest.approx(-30)


def test_threshold_skips_file_near_target(tmp_path):
    source = make(tmp_path / "in.wav", WIDE)
    first, second = tmp_path / "first.wav", tmp_path / "second.wav"
    normalize([(source, first)], linear=True)
    normalizer = normalize([(first, second)], linear=True, threshold=0.5)
    assert normalizer.media_files[0].status == "skipped"


def test_summary_shows_real_levels(tmp_path):
    source = make(tmp_path / "in.wav", PEAKY)
    output = tmp_path / "out.wav"
    result = run_cli(source, "-o", output, "--linear", "--print-summary")
    assert "linear mode" in result.stderr
    row = next(
        line.split()
        for line in result.stderr.splitlines()
        if line.rstrip().endswith("normalized")
    )
    loudness, peak = measure(output)
    assert float(row[3]) == pytest.approx(loudness, abs=0.35)
    assert float(row[4]) == pytest.approx(peak, abs=0.25)


def test_dynamic_is_rejected():
    with pytest.raises(FFmpegNormalizeError, match="Choose either --linear"):
        FFmpegNormalize(linear=True, dynamic=True)
    result = run_cli("tests/test.mp3", "--linear", "--dynamic")
    assert result.returncode == 1
    assert "Choose either --linear" in result.stderr


@pytest.mark.parametrize(
    "options", [{"normalization_type": "peak"}, {"replaygain": True}]
)
def test_no_effect_is_reported(options, caplog):
    normalizer = FFmpegNormalize(linear=True, **options)
    assert normalizer.linear is False
    assert "--linear has no effect" in caplog.text


def test_replaygain_does_not_warn_about_fallback(tmp_path):
    source = tmp_path / "in.mp3"
    make(source, WIDE, "-c:a", "libmp3lame")
    result = run_cli(source, "--replaygain")
    assert result.returncode == 0, result.stderr
    assert "--linear" not in result.stderr
    assert "dynamic" not in result.stderr


def test_works_in_preset(tmp_path, monkeypatch):
    presets = tmp_path / "ffmpeg-normalize" / "presets"
    presets.mkdir(parents=True)
    (presets / "constant.json").write_text('{"linear": true}')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    source = make(tmp_path / "in.wav", WIDE)
    output = tmp_path / "out.wav"
    result = run_cli(source, "-o", output, "--preset", "constant")
    assert result.returncode == 0, result.stderr
    quiet, loud = gains(source, output, WIDE_SECTIONS)
    assert quiet == pytest.approx(loud, abs=0.02)


@pytest.mark.parametrize("source_filter", [WIDE, STEADY], ids=["range", "zero-range"])
def test_fallback_warning_names_linear(tmp_path, source_filter):
    source = make(tmp_path / "in.wav", source_filter)
    result = run_cli(source, "-o", tmp_path / "default.wav")
    assert "dynamic" in result.stderr and "--linear" in result.stderr
    result = run_cli(source, "-o", tmp_path / "linear.wav", "--linear")
    assert "dynamic" not in result.stderr


@pytest.mark.parametrize("target,options", [(-10, []), (-30, ["-tp", "-9"])])
def test_true_peak_advice_works(tmp_path, target, options):
    source = make(tmp_path / "in.wav", PEAKY)
    output = tmp_path / "out.wav"

    def run(*arguments):
        result = run_cli(source, "-o", output, "-f", "-lrt", "50", "-p", *arguments)
        (stats,) = json.loads(result.stdout)
        return stats["ebu_pass2"]["normalization_type"], " ".join(result.stderr.split())

    mode, log = run("-t", target, *options)
    assert mode == "dynamic"
    assert "use --linear" in log
    lower = re.search(r"\(-t\) to at most (-\d+\.\d)", log)
    assert lower
    assert run("-t", lower[1], *options)[0] == "linear"
    higher = re.search(r"\(-tp\) to at least (-?\d+\.\d)", log)
    if target == -10:
        # would need a limit above 0 dBTP, which loudnorm does not accept
        assert higher is None
    else:
        assert higher
        assert run("-t", target, "-tp", higher[1])[0] == "linear"


def test_true_peak_advice_for_zero_range_names_only_linear(tmp_path):
    # no target level or true peak limit makes loudnorm linear here
    source = make(tmp_path / "in.wav", STEADY)
    result = run_cli(source, "-o", tmp_path / "out.wav", "-t", "-10", "-tp", "-9")
    log = " ".join(result.stderr.split())
    assert (
        "To keep the difference between quiet and loud passages, use --linear." in log
    )
    assert "(-t) to at most" not in log


def test_loudness_range_above_loudnorm_maximum(tmp_path):
    normalizer = FFmpegNormalize(linear=True)
    source = make(tmp_path / "in.wav", STEADY)
    normalizer.add_media_file(str(source), str(tmp_path / "out.wav"))
    stream = normalizer.media_files[0].streams["audio"][0]
    for _ in stream.parse_loudnorm_stats():
        pass
    stats = stream.loudness_statistics["ebu_pass1"]
    assert stats is not None
    stats["input_lra"] = 60
    assert stream.get_second_pass_opts_ebu().startswith("volume=")


def test_batch_includes_streams_too_short_to_measure(tmp_path):
    quiet = make(tmp_path / "quiet.wav", "sine=d=3,volume=-16dB")
    short = make(tmp_path / "short.wav", "sine=d=0.25,volume=17dB")
    result = run_cli(
        *(quiet, short, "--batch", "--linear", "--verify"),
        *("-of", tmp_path / "out", "-ext", "wav"),
    )
    assert result.returncode == 0, result.stderr
    (first,) = gains(quiet, tmp_path / "out" / "quiet.wav", [(0, 3)])
    (second,) = gains(short, tmp_path / "out" / "short.wav", [(0, 0.25)])
    assert first == pytest.approx(second, abs=0.05)
    assert first < 0


def test_lower_only_still_lowers_peaks(tmp_path):
    source = make(tmp_path / "in.wav", PEAKY.replace("0.9*", "0.99*"))
    output = tmp_path / "out.wav"
    arguments = ("--linear", "--lower-only", "--verify", "-o", output)
    result = run_cli(source, *arguments, "-t", "-10")
    assert result.returncode == 0, result.stderr
    assert gains(source, output, [(0, 10)])[0] < -0.5

    # nothing to do if the peak is fine as well
    source = make(tmp_path / "low.wav", PEAKY.replace("0.9*", "0.3*"))
    result = run_cli(source, *arguments, "-t", "-10", "-f")
    assert result.returncode == 0, result.stderr
    assert gains(source, output, [(0, 10)])[0] == pytest.approx(0, abs=0.05)


def test_batch_with_input_below_the_gate(tmp_path):
    """The shared gain can make a file measurable that was too quiet before."""
    normal = make(tmp_path / "normal.wav", "sine=d=3,volume=-16dB")
    faint = make(tmp_path / "faint.wav", "sine=d=3,volume=-53dB")
    silent = make(tmp_path / "silent.wav", "anullsrc=d=3")
    result = run_cli(
        *(normal, faint, silent, "--batch", "--linear", "--verify", "--print-stats"),
        *("--print-summary", "-of", tmp_path / "out", "-ext", "wav"),
    )
    assert result.returncode == 0, result.stderr
    (row,) = [
        line
        for line in result.stderr.splitlines()
        if re.search(r"-99\.0\s+-99\.0", line)
    ][:1]
    assert "-84" not in row


def test_batch_with_very_low_target(tmp_path):
    """A calculated target below -99 is not the same as unmeasurable loudness."""
    loud = make(
        tmp_path / "loud.wav",
        "sine=d=3:r=44100,volume=17dB",
        "-ar",
        "44100",
        "-c:a",
        "pcm_f32le",
    )
    quiet = make(
        tmp_path / "quiet.wav", "sine=d=3:r=48000,volume=-47dB", "-c:a", "pcm_f32le"
    )
    result = run_cli(
        *(loud, quiet, "--batch", "--linear", "--verify", "-t", "-70"),
        *("-c:a", "pcm_f32le", "-ext", "wav", "-of", tmp_path / "out"),
        *("-pof", "volume='if(eq(sample_rate,48000),10000,1)'"),
    )
    assert result.returncode != 0
    assert "differs from expected -1" in result.stderr
