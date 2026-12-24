"""Check the built-in presets against the measured loudness of real output."""

import json
import re
import subprocess
import sys

import pytest

from ffmpeg_normalize.__main__ import create_parser
from ffmpeg_normalize._presets import get_default_presets_dir

BUILTIN = sorted(path.stem for path in get_default_presets_dir().glob("*.json"))
LAYOUTS = {"mono": 1, "stereo": 2, "5.1": 6}


def ffmpeg(*arguments):
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-y", *map(str, arguments)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stderr


def generate(path, volume, layout="stereo", duration=24):
    """Write noise in 4-second passages whose level follows a volume expression."""
    channels = "|".join(f"c{i}=c0" for i in range(LAYOUTS[layout]))
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "anoisesrc=c=pink:r=44100:a=0.5:seed=1",
        "-t",
        duration,
        "-af",
        f"volume='{volume}':eval=frame,pan={layout}|{channels}",
        path,
    )
    return path


def measure(path):
    """Measure integrated loudness, loudness range and true peak."""
    summary = ffmpeg("-i", path, "-af", "ebur128=peak=true", "-f", "null", "-")
    summary = summary[summary.rindex("Summary:") :]
    values = []
    for label in ("I", "LRA", "Peak"):
        match = re.search(rf"^\s+{label}:\s+(-?[\d.]+)", summary, re.M)
        assert match, summary
        values.append(float(match.group(1)))
    return values


def probe(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries"]
        + ["stream=sample_rate,channels", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    (stream,) = json.loads(result.stdout)["streams"]
    return int(stream["sample_rate"]), stream["channels"]


def normalize(source, preset, tmp_path, monkeypatch):
    # a user preset of the same name would take precedence
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    output = tmp_path / "output.wav"
    result = subprocess.run(
        [sys.executable, "-m", "ffmpeg_normalize", str(source), "--preset", preset]
        + ["-o", str(output), "--print-stats"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    (stats,) = json.loads(result.stdout)
    return output, stats["ebu_pass2"]["normalization_type"], result.stderr


def test_expected_presets_exist():
    assert {"audiobook", "broadcast", "night-mode"} <= set(BUILTIN)


@pytest.mark.parametrize("name", BUILTIN)
def test_preset_has_only_known_options_and_no_format(name):
    preset = json.loads((get_default_presets_dir() / f"{name}.json").read_text())
    options = {
        option
        for action in create_parser()._actions
        for option in action.option_strings
    }
    assert {f"--{key}" for key in preset} <= options
    assert not {"audio-codec", "audio-bitrate", "extension", "output-format"} & set(
        preset
    )


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize(
    "preset,target,true_peak",
    [("audiobook", -18, -3.5), ("broadcast", -23, -1), ("night-mode", -20, -2)],
)
def test_output_level_and_format(
    tmp_path, monkeypatch, preset, target, true_peak, layout
):
    source = generate(
        tmp_path / "input.wav", "if(lt(mod(t,8),4),0.05,0.15)", layout=layout
    )
    output, _, stderr = normalize(source, preset, tmp_path, monkeypatch)

    assert probe(output) == (48000, LAYOUTS[layout])
    assert "192 kHz" not in stderr
    loudness, _, peak = measure(output)
    if preset == "audiobook" and layout == "mono":
        target -= 3  # dual mono: the meter does not add the second channel
    # loudnorm's own meter differs from ebur128 by about 0.3 LU on these
    # synthetic level steps; one-pass dynamic mode is less exact in general
    tolerance = 1.2 if preset == "night-mode" else 0.5
    assert loudness == pytest.approx(target, abs=tolerance)
    assert peak <= true_peak + 0.3


def test_audiobook_evens_out_level_between_files(tmp_path, monkeypatch):
    levels = []
    for index, gain in enumerate((0.02, 0.3)):
        folder = tmp_path / str(index)
        folder.mkdir()
        source = generate(
            folder / "input.wav", f"{gain}*if(lt(mod(t,8),4),0.7,1)", layout="mono"
        )
        output, _, _ = normalize(source, "audiobook", folder, monkeypatch)
        levels.append(measure(output)[0])
    assert levels[0] == pytest.approx(levels[1], abs=0.3)


def test_broadcast_is_linear_and_keeps_loudness_range(tmp_path, monkeypatch):
    source = generate(tmp_path / "input.wav", "if(lt(mod(t,8),4),0.04,0.2)")
    input_range = measure(source)[1]
    assert input_range > 10
    output, mode, _ = normalize(source, "broadcast", tmp_path, monkeypatch)
    assert mode == "linear"
    assert measure(output)[1] == pytest.approx(input_range, abs=0.3)


def test_night_mode_halves_loudness_range(tmp_path, monkeypatch):
    source = generate(
        tmp_path / "input.wav", "if(lt(mod(t,16),8),0.04,0.2)", duration=48
    )
    input_range = measure(source)[1]
    assert input_range > 10
    output, mode, _ = normalize(source, "night-mode", tmp_path, monkeypatch)
    assert mode == "dynamic"
    assert measure(output)[1] <= input_range / 2
