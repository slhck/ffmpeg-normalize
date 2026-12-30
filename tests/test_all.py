import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from typing import Any, Dict, List, Literal, Tuple, cast

import pytest


def _has_encoder(encoder_name: str) -> bool:
    """Check if a given encoder is available in the local ffmpeg build."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-encoders"],
            capture_output=True,
            text=True,
        )
        return encoder_name in result.stdout
    except FileNotFoundError:
        return False


def ffmpeg_normalize_call(args: List[str]) -> Tuple[str, str]:
    cmd = [sys.executable, "-m", "ffmpeg_normalize"]
    cmd.extend(args)

    print(shlex.join(cmd))
    try:
        p = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True
        )
        stdout, stderr = p.communicate()
        return stdout, stderr
    except subprocess.CalledProcessError as e:
        print(e.output)
        raise e


def _get_stats(
    input_file: str, normalization_type: Literal["ebu", "rms", "peak"] = "ebu"
) -> Dict:
    """
    Get the statistics from an existing output file without converting it.
    """
    stdout, _ = ffmpeg_normalize_call(
        [input_file, "-f", "-n", "--print-stats", "-nt", normalization_type]
    )
    stats = cast(dict, json.loads(stdout))
    # Drop the per-file outcome fields here; the loudness ground-truth tests
    # only compare measured statistics. Status/skip behavior is tested
    # separately.
    for stream_stats in stats:
        stream_stats.pop("status", None)
        stream_stats.pop("error", None)
    print(json.dumps(stats, indent=4))
    return stats


def _get_stream_info(input_file: str) -> List[Dict]:
    cmd = [
        "ffprobe",
        "-hide_banner",
        "-loglevel",
        "error",
        input_file,
        "-of",
        "json",
        "-show_streams",
    ]
    return cast(
        list,
        json.loads(
            subprocess.check_output(
                cmd, stderr=subprocess.STDOUT, universal_newlines=True
            )
        )["streams"],
    )


def fuzzy_equal(d1: Any, d2: Any, precision: float = 0.1) -> bool:
    """
    Compare two objects recursively (just as standard '==' except floating point
    values are compared within given precision.

    Based on https://gist.github.com/durden/4236551, modified to handle lists
    """

    if len(d1) != len(d2):
        print("Length of objects does not match {}, {}".format(d1, d2))
        return False

    if isinstance(d1, list):
        ret = []
        for v1, v2 in zip(d1, d2):
            if isinstance(v1, dict):
                ret.append(fuzzy_equal(v1, v2, precision))
            else:
                if not abs(v1 - v2) < precision:
                    print("Values do not match: Got {}, expected {}".format(v1, v2))
                    return False
                else:
                    ret.append(True)
        return all(ret)
    elif isinstance(d1, dict):
        errors = []
        for k, v in d1.items():
            # Make sure all the keys are equal
            if k not in d2:
                print("Object does not contain: {}, {}".format(k, d2))
                return False

            # Fuzzy float comparison
            if isinstance(v, float) and isinstance(d2[k], float):
                if not abs(v - d2[k]) < precision:
                    errors.append(
                        "Values for {} do not match: Got {}, expected {}".format(
                            k, v, d2[k]
                        )
                    )

            # Recursive compare if there are nested dicts
            elif isinstance(v, dict):
                if not fuzzy_equal(v, d2[k], precision):
                    return False

            # Fall back to default
            elif v != d2[k]:
                errors.append(
                    "Values for {} do not match: Got {}, expected {}".format(
                        k, v, d2[k]
                    )
                )

        if len(errors):
            print("Errors:\n" + "\n".join(errors))
            return False
    else:
        if not abs(d1 - d2) < precision:
            print("Values do not match: Got {}, expected {}".format(d2, d2))
            return False

    return True


class TestFFmpegNormalize:
    @pytest.fixture(scope="function", autouse=True)
    def cleanup(self):
        os.makedirs("normalized", exist_ok=True)
        yield
        for file in [
            "test.mkv",
            "test.wav",
            "test2.wav",
            "test.mp3",
            "test.aac",
            "test.mp4",
            "test1.mkv",
            "test2.mkv",
        ]:
            if os.path.isfile("normalized/" + file):
                os.remove("normalized/" + file)
            if os.path.isdir("normalized"):
                shutil.rmtree("normalized")

    def test_input_list(self, tmp_path):
        # Create a temporary input list file using pytest tmp_path
        input_list_path = tmp_path / "input_list.txt"
        input_list_path.write_text("tests/test.mp4\ntests/test.mp3\n")
        # Run ffmpeg-normalize with --input-list
        first_output = tmp_path / "video.mkv"
        second_output = tmp_path / "audio.mkv"
        ffmpeg_normalize_call(
            [
                "--input-list",
                str(input_list_path),
                "-o",
                str(first_output),
                str(second_output),
            ]
        )
        # Check output files
        assert first_output.is_file()
        assert second_output.is_file()

    @pytest.mark.parametrize(
        "encoding",
        [
            # Windows PowerShell 5.1: `gci -name *.mp3 > filelist.txt`
            "utf-16",
            # PowerShell 7 and most editors
            "utf-8",
            # Notepad "UTF-8 with BOM"
            "utf-8-sig",
        ],
    )
    def test_input_list_encoding(self, tmp_path, encoding):
        input_file = tmp_path / "Łukasz\u2028✨.mp3"
        shutil.copyfile("tests/test.mp3", input_file)
        input_list_path = tmp_path / "input_list.txt"
        input_list_path.write_bytes(f"{input_file}\r\n".encode(encoding))
        output = tmp_path / "audio.mkv"
        _, stderr = ffmpeg_normalize_call(
            ["--input-list", str(input_list_path), "-o", str(output)]
        )
        assert "Error" not in stderr
        assert output.is_file()

    def test_no_input_specified(self):
        """Run the CLI with no arguments; should exit with error"""
        _, stderr = ffmpeg_normalize_call([])
        assert "No input files specified" in stderr

    def test_empty_input_list_file(self, tmp_path):
        # Create an empty input list file using pytest tmp_path
        input_list_path = tmp_path / "empty_input_list.txt"
        input_list_path.write_text("")
        _, stderr = ffmpeg_normalize_call(["--input-list", str(input_list_path)])
        # Should error because the list is empty
        assert "No input files specified" in stderr

    def test_output_filename_and_folder(self):
        ffmpeg_normalize_call(["tests/test.mp4"])
        assert os.path.isfile("normalized/test.mkv")

    def test_default_warnings(self):
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.mp4", "--dynamic", "-o", "normalized/test2.wav"]
        )
        assert "sample rate will automatically be set" in stderr

    def test_multiple_outputs(self):
        os.makedirs("normalized", exist_ok=True)
        ffmpeg_normalize_call(
            [
                "tests/test.mp4",
                "tests/test.mp4",
                "-o",
                "normalized/test1.mkv",
                "normalized/test2.mkv",
            ]
        )
        assert os.path.isfile("normalized/test1.mkv")
        assert os.path.isfile("normalized/test2.mkv")

    def test_overwrites(self):
        ffmpeg_normalize_call(["tests/test.mp4", "-v"])
        _, stderr = ffmpeg_normalize_call(["tests/test.mp4", "-v"])
        assert "exists" in stderr

    def test_in_place_overwrite(self, tmp_path):
        # See issues #22 and #317.
        test_file = tmp_path / "test.mp3"
        shutil.copy("tests/test.mp3", test_file)
        original_bytes = test_file.read_bytes()

        ffmpeg_normalize_call(
            [str(test_file), "-o", str(test_file), "-c:a", "libmp3lame", "-f"]
        )

        assert test_file.stat().st_size > 0
        assert test_file.read_bytes() != original_bytes

    def test_in_place_overwrite_keeps_file_mode(self, tmp_path):
        test_file = tmp_path / "test.mp3"
        shutil.copy("tests/test.mp3", test_file)
        test_file.chmod(0o644)

        ffmpeg_normalize_call(
            [str(test_file), "-o", str(test_file), "-c:a", "libmp3lame", "-f"]
        )

        assert stat.S_IMODE(test_file.stat().st_mode) == 0o644

    @pytest.mark.parametrize(
        "extension, codec", [("flac", "flac"), ("mp3", "libmp3lame")]
    )
    def test_single_audio_track_keeps_cover_art(self, tmp_path, extension, codec):
        cover = tmp_path / "cover.png"
        track = tmp_path / "track.flac"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=red:s=64x64",
                "-frames:v",
                "1",
                str(cover),
            ]
        )
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=d=3",
                "-i",
                str(cover),
                "-map",
                "0",
                "-map",
                "1",
                "-c:a",
                "flac",
                "-c:v",
                "copy",
                "-disposition:v",
                "attached_pic",
                str(track),
            ]
        )
        output = tmp_path / f"out.{extension}"

        ffmpeg_normalize_call([str(track), "-c:a", codec, "-o", str(output)])

        pictures = [
            s
            for s in _get_stream_info(str(output))
            if s["codec_type"] == "video" and s["disposition"]["attached_pic"] == 1
        ]
        assert len(pictures) == 1

    @pytest.mark.parametrize(
        ("extension", "flags", "keep_cover"),
        [
            ("flac", [], True),
            ("mp3", [], True),
            ("flac", ["-vn"], False),
            ("wav", [], False),
        ],
    )
    def test_cover_art_when_limiting_audio_streams(
        self, tmp_path, extension, flags, keep_cover
    ):
        cover = tmp_path / "cover.png"
        track = tmp_path / "tracks.mp4"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=red:s=32x32",
                "-frames:v",
                "1",
                "-threads",
                "1",
                str(cover),
            ]
        )
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=880:duration=1",
                "-i",
                str(cover),
                "-map",
                "0:a",
                "-map",
                "1:a",
                "-map",
                "2:v",
                "-c:a",
                "aac",
                "-c:v",
                "copy",
                "-disposition:v",
                "attached_pic",
                str(track),
            ]
        )
        output = tmp_path / f"selected.{extension}"
        stdout, stderr = ffmpeg_normalize_call(
            [
                str(track),
                "-nt",
                "peak",
                "-t",
                "-6",
                "-as",
                "1",
                "--print-stats",
                "-o",
                str(output),
                *flags,
            ]
        )
        assert output.is_file(), stderr
        assert [row["stream_id"] for row in json.loads(stdout)] == [1]
        streams = _get_stream_info(str(output))
        assert sum(s["codec_type"] == "audio" for s in streams) == 1
        pictures = [s for s in streams if s["codec_type"] == "video"]
        assert len(pictures) == int(keep_cover)
        if keep_cover:
            assert pictures[0]["disposition"]["attached_pic"] == 1
            picture_bytes = subprocess.check_output(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-i",
                    str(output),
                    "-map",
                    "0:v",
                    "-c:v",
                    "copy",
                    "-f",
                    "image2pipe",
                    "-",
                ]
            )
            assert picture_bytes == cover.read_bytes()

    def test_keeps_default_audio_track(self, tmp_path):
        track = tmp_path / "track.mkv"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=3",
                "-f",
                "lavfi",
                "-i",
                "sine=f=880:d=3",
                "-map",
                "0",
                "-map",
                "1",
                "-c:a",
                "aac",
                "-disposition:a:0",
                "0",
                "-disposition:a:1",
                "default",
                str(track),
            ]
        )
        output = tmp_path / "out.mkv"

        ffmpeg_normalize_call([str(track), "-c:a", "aac", "-o", str(output)])

        defaults = [
            s["disposition"]["default"]
            for s in _get_stream_info(str(output))
            if s["codec_type"] == "audio"
        ]
        assert defaults == [0, 1]

    def test_selected_audio_stream_keeps_its_own_tags(self, tmp_path):
        track = tmp_path / "track.mkv"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=3",
                "-f",
                "lavfi",
                "-i",
                "sine=f=880:d=3",
                "-map",
                "0",
                "-map",
                "1",
                "-c:a",
                "aac",
                "-metadata:s:a:0",
                "language=jpn",
                "-metadata:s:a:1",
                "language=eng",
                str(track),
            ]
        )
        output = tmp_path / "out.mkv"

        ffmpeg_normalize_call(
            [
                str(track),
                "-c:a",
                "aac",
                "--audio-streams",
                "1",
                "--keep-other-audio",
                "-o",
                str(output),
            ]
        )

        languages = [
            s["tags"]["language"]
            for s in _get_stream_info(str(output))
            if s["codec_type"] == "audio"
        ]
        # the normalized stream (input a:1) comes first, then the passthrough
        assert languages == ["eng", "jpn"]

    def test_stale_mkvmerge_statistics_are_dropped(self, tmp_path):
        # https://github.com/slhck/ffmpeg-normalize/issues/272
        track = tmp_path / "track.mkv"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=d=3:s=64x64",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=3",
                "-c:v",
                "mpeg4",
                "-c:a",
                "pcm_s16le",
                "-metadata:s:v:0",
                "_STATISTICS_TAGS=BPS",
                "-metadata:s:v:0",
                "BPS=40000",
                "-metadata:s:a:0",
                "language=eng",
                "-metadata:s:a:0",
                "_STATISTICS_TAGS-eng=BPS NUMBER_OF_FRAMES NUMBER_OF_BYTES",
                "-metadata:s:a:0",
                "BPS-eng=1536000",
                "-metadata:s:a:0",
                "NUMBER_OF_FRAMES-eng=150",
                "-metadata:s:a:0",
                "NUMBER_OF_BYTES-eng=576000",
                "-metadata:s:a:0",
                "_STATISTICS_WRITING_APP-eng=mkvmerge v56.0.0",
                "-metadata:s:a:0",
                "_STATISTICS_WRITING_DATE_UTC-eng=2021-12-31 14:24:29",
                str(track),
            ]
        )
        output = tmp_path / "out.mkv"

        ffmpeg_normalize_call([str(track), "-c:a", "aac", "-o", str(output)])

        streams = _get_stream_info(str(output))
        video_tags = streams[0]["tags"]
        audio_tags = streams[1]["tags"]
        # the audio was re-encoded, so its old statistics are wrong
        assert not [tag for tag in audio_tags if "STATISTICS" in tag]
        assert not {"BPS-eng", "NUMBER_OF_FRAMES-eng", "NUMBER_OF_BYTES-eng"} & set(
            audio_tags
        )
        assert audio_tags["language"] == "eng"
        # the video was copied, so its statistics still hold
        assert video_tags["BPS"] == "40000"

    @pytest.mark.parametrize(
        "version, reset", [("61. 19.101", True), ("62. 11.100", False)]
    )
    def test_encoder_tag_reset_depends_on_ffmpeg_version(self, version, reset):
        from ffmpeg_normalize._media_file import _needs_encoder_tag_reset

        assert (
            _needs_encoder_tag_reset([f"libavcodec     {version} / {version}"]) is reset
        )

    def test_stale_encoder_tag_is_replaced(self, tmp_path):
        track = tmp_path / "track.mkv"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=d=3:s=64x64",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=3",
                "-c:v",
                "mpeg4",
                "-c:a",
                "pcm_s16le",
                str(track),
            ]
        )
        output = tmp_path / "out.mkv"

        ffmpeg_normalize_call(
            [str(track), "-c:a", "aac", "--keep-original-audio", "-o", str(output)]
        )

        streams = _get_stream_info(str(output))
        # the copied video and original audio still name their encoders
        assert streams[0]["tags"]["ENCODER"].endswith(" mpeg4")
        assert streams[2]["tags"]["ENCODER"].endswith(" pcm_s16le")
        # the audio was re-encoded, so it names the new encoder
        assert streams[1]["tags"]["ENCODER"].endswith(" aac")

    def test_keep_original_audio_drops_default_from_copies(self, tmp_path):
        track = tmp_path / "track.mkv"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=3",
                "-f",
                "lavfi",
                "-i",
                "sine=f=880:d=3",
                "-map",
                "0",
                "-map",
                "1",
                "-c:a",
                "aac",
                "-disposition:a:0",
                "0",
                "-disposition:a:1",
                "default+comment",
                str(track),
            ]
        )
        output = tmp_path / "out.mkv"

        ffmpeg_normalize_call(
            [str(track), "-c:a", "aac", "--keep-original-audio", "-o", str(output)]
        )

        audio = [
            s["disposition"]
            for s in _get_stream_info(str(output))
            if s["codec_type"] == "audio"
        ]
        # only the normalized stream is default, the copy keeps its other flags
        assert [d["default"] for d in audio] == [0, 1, 0, 0]
        assert audio[3]["comment"] == 1

    def test_keep_original_audio_keeps_tags_on_copies(self, tmp_path):
        track = tmp_path / "track.mkv"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=3",
                "-f",
                "lavfi",
                "-i",
                "sine=f=880:d=3",
                "-map",
                "0",
                "-map",
                "1",
                "-c:a",
                "aac",
                "-metadata:s:a:0",
                "language=jpn",
                "-metadata:s:a:1",
                "language=eng",
                str(track),
            ]
        )
        output = tmp_path / "out.mkv"

        ffmpeg_normalize_call(
            [str(track), "-c:a", "aac", "--keep-original-audio", "-o", str(output)]
        )

        languages = [
            s.get("tags", {}).get("language")
            for s in _get_stream_info(str(output))
            if s["codec_type"] == "audio"
        ]
        # normalized streams, then the original copies, each with its own tags
        assert languages == ["jpn", "eng", "jpn", "eng"]

    @pytest.mark.parametrize("lower_only", [False, True])
    def test_second_pass_stats_match_their_streams(self, tmp_path, lower_only):
        track = tmp_path / "track.mkv"
        cmd = ["ffmpeg", "-v", "error"]
        for freq, vol in [(440, -35), (1000, -10), (200, -25)]:
            cmd += ["-f", "lavfi", "-i", f"sine=f={freq}:d=6,volume={vol}dB"]
        cmd += ["-map", "0", "-map", "1", "-map", "2", "-c:a", "pcm_s16le"]
        subprocess.check_call(cmd + [str(track)])
        output = tmp_path / "out.mkv"

        args = [str(track), "-c:a", "pcm_s16le", "-p", "-o", str(output)]
        if lower_only:
            # Only the first track falls below -50 LUFS.
            args += ["--lower-only", "-t", "-50"]
        stdout, _ = ffmpeg_normalize_call(args)

        stats = json.loads(stdout)
        assert len(stats) == 3
        # ffmpeg prints loudnorm output out of order, but each stream's
        # second pass must measure the same input as its first pass
        for stream in stats:
            if lower_only and stream["stream_id"] == 0:
                assert stream["ebu_pass2"] is None
                continue
            assert stream["ebu_pass2"]["input_i"] == pytest.approx(
                stream["ebu_pass1"]["input_i"], abs=0.5
            )

    def test_audio_default_only_without_default_track(self, tmp_path):
        track = tmp_path / "track.mkv"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=3",
                "-f",
                "lavfi",
                "-i",
                "sine=f=880:d=3",
                "-map",
                "0",
                "-map",
                "1",
                "-c:a",
                "aac",
                "-disposition:a:0",
                "0",
                "-disposition:a:1",
                "0",
                str(track),
            ]
        )

        _, stderr = ffmpeg_normalize_call(
            [str(track), "--audio-default-only", "-n", "-o", "out.mkv"]
        )

        # no stream is default, so none may be selected for normalization
        assert "No audio streams with 'default' disposition found" in stderr

    @pytest.mark.parametrize("normalization_type", ["peak", "rms"])
    def test_silent_input_stays_silent(self, tmp_path, normalization_type):
        track = tmp_path / "silent.wav"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=d=2",
                "-c:a",
                "pcm_f32le",
                str(track),
            ]
        )
        output = tmp_path / "out.wav"

        ffmpeg_normalize_call(
            [
                str(track),
                "-nt",
                normalization_type,
                "-c:a",
                "pcm_f32le",
                "-o",
                str(output),
            ]
        )

        stats = subprocess.run(
            ["ffmpeg", "-i", str(output), "-af", "astats", "-f", "null", "-"],
            capture_output=True,
            text=True,
        ).stderr
        # an infinite gain would turn the silent samples into NaN
        assert "Peak level dB: -inf" in stats

    def test_float_input_stays_float(self, tmp_path):
        track = tmp_path / "float.wav"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=d=2",
                "-c:a",
                "pcm_f32le",
                str(track),
            ]
        )
        output = tmp_path / "out.wav"

        ffmpeg_normalize_call([str(track), "-o", str(output)])

        assert _get_stream_info(str(output))[0]["codec_name"] == "pcm_f32le"

    def test_8bit_wav_input(self, tmp_path):
        track = tmp_path / "u8.wav"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=d=2",
                "-c:a",
                "pcm_u8",
                str(track),
            ]
        )
        output = tmp_path / "out.wav"

        ffmpeg_normalize_call([str(track), "-o", str(output)])

        assert _get_stream_info(str(output))[0]["codec_name"] == "pcm_u8"

    @pytest.mark.parametrize("codec", ["pcm_s24le", "pcm_s32le", "pcm_f32le"])
    def test_aiff_output_keeps_bit_depth(self, tmp_path, codec):
        track = tmp_path / "track.wav"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=d=2",
                "-c:a",
                codec,
                str(track),
            ]
        )
        output = tmp_path / "out.aiff"

        ffmpeg_normalize_call([str(track), "-o", str(output)])

        # AIFF needs big-endian PCM
        expected = codec.replace("le", "be")
        assert _get_stream_info(str(output))[0]["codec_name"] == expected

    @pytest.mark.parametrize(
        ("stream_id", "encoding", "expected"),
        [
            ("500", ["-c:a", "mp2"], "pcm_s16le"),
            (
                "256",
                ["-c:a", "s302m", "-strict", "-2", "-sample_fmt", "s32"]
                + ["-bits_per_raw_sample", "24", "-ar", "48000", "-ac", "2"],
                "pcm_s32le",
            ),
        ],
        ids=["stream ID 0x1f4", "codec s302m"],
    )
    def test_bit_depth_of_mpegts_input(self, tmp_path, stream_id, encoding, expected):
        """Only the sample format sets the bit depth, not a stream ID or codec name."""
        track = tmp_path / "track.ts"
        subprocess.check_call(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=2"]
            + encoding
            + ["-streamid", f"0:{stream_id}", str(track)]
        )
        output = tmp_path / "out.mkv"

        ffmpeg_normalize_call([str(track), "-o", str(output), "-nt", "peak"])

        assert _get_stream_info(str(output))[0]["codec_name"] == expected

    def test_null_device_output_without_force(self):
        stdout, _ = ffmpeg_normalize_call(
            ["tests/test.m4a", "-o", os.devnull, "-ofmt", "null", "-p"]
        )

        # the null device exists, but must not be skipped as an existing output
        assert len(json.loads(stdout)) == 1

    def test_extension_with_leading_dot(self, tmp_path):
        ffmpeg_normalize_call(["tests/test.m4a", "-of", str(tmp_path), "-ext", ".wav"])

        assert os.listdir(tmp_path) == ["test.wav"]

    def test_input_list_warns_about_missing_output_names(self, tmp_path):
        input_list = tmp_path / "list.txt"
        input_list.write_text("tests/test.m4a\ntests/test_loud.m4a\n")

        _, stderr = ffmpeg_normalize_call(
            ["--input-list", str(input_list), "-o", str(tmp_path / "one.wav"), "-n"]
        )

        assert "more input files than output file names" in stderr

    def test_keep_lra_above_target_is_per_file(self, tmp_path):
        from ffmpeg_normalize import FFmpegNormalize

        wide = tmp_path / "wide.wav"
        narrow = tmp_path / "narrow.wav"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "anoisesrc=d=20:a=0.5,volume='pow(10,-t/20)':eval=frame",
                str(wide),
            ]
        )
        subprocess.check_call(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=5", str(narrow)]
        )

        normalizer = FFmpegNormalize(keep_lra_above_loudness_range_target=True)
        normalizer.add_media_file(str(wide), str(tmp_path / "wide_out.wav"))
        normalizer.add_media_file(str(narrow), str(tmp_path / "narrow_out.wav"))
        normalizer.run_normalization()
        # the shared setting must stay as configured
        assert normalizer.loudness_range_target == 7.0

        wide_stream, narrow_stream = (
            next(iter(media_file.streams["audio"].values()))
            for media_file in normalizer.media_files
        )
        assert wide_stream.loudness_range_target is not None
        assert wide_stream.loudness_range_target > 7.0
        # the wide file's range must not carry over to the next file
        assert narrow_stream.loudness_range_target == 7.0

    @pytest.mark.parametrize("dynamic", [True, False])
    @pytest.mark.parametrize("duration", [0.5, 1, 2.9])
    def test_ebu_short_input_to_flac(self, tmp_path, duration, dynamic):
        from ffmpeg_normalize import FFmpegNormalize

        source = tmp_path / "input.wav"
        output = tmp_path / "output.flac"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi"]
            + ["-i", f"anoisesrc=r=44100:a=0.1:d={duration}", str(source)],
            check=True,
        )
        normalizer = FFmpegNormalize(audio_codec="flac", dynamic=dynamic)
        normalizer.add_media_file(str(source), str(output))
        normalizer.run_normalization()
        assert normalizer.media_files[0].error is None
        info = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration"]
            + ["-of", "csv=p=0", str(output)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert float(info.stdout) == pytest.approx(duration, abs=0.01)

    def test_ebu_short_audio_in_long_file_to_flac(self, tmp_path):
        source = tmp_path / "input.mkv"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:r=5:d=6"]
            + ["-f", "lavfi", "-i", "sine=d=2", str(source)],
            check=True,
        )
        output = tmp_path / "output.flac"
        ffmpeg_normalize_call([str(source), "-o", str(output), "-vn"])
        assert output.stat().st_size > 1000

    @pytest.mark.parametrize("name", ["output.wv", "output.flac", "output.wav"])
    def test_ebu_short_input_with_timed_filter(self, tmp_path, name):
        source = tmp_path / "input.wav"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=2", str(source)],
            check=True,
        )
        output = tmp_path / name
        codec = ["-c:a", "wavpack"] if name.endswith("wv") else []
        ffmpeg_normalize_call(
            [str(source), "-o", str(output), *codec]
            + ["-pof", "volume=0:enable='lt(t,0.5)'"]
        )
        result = subprocess.run(
            ["ffmpeg", "-ss", "1", "-i", str(output), "-af", "volumedetect"]
            + ["-f", "null", "-"],
            capture_output=True,
            text=True,
        )
        level = re.search(r"max_volume: (\S+) dB", result.stderr)
        assert level and float(level[1]) > -40

    def test_ebu_leaves_too_short_input_unchanged(self, tmp_path):
        track = tmp_path / "short.wav"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=d=0.3,volume=-20dB",
                str(track),
            ]
        )
        output = tmp_path / "out.wav"

        _, stderr = ffmpeg_normalize_call([str(track), "-o", str(output)])

        # loudness cannot be measured below 0.4 s, so no gain may be applied
        assert "no measurable loudness" in stderr
        peaks = [
            subprocess.run(
                ["ffmpeg", "-i", str(path), "-af", "astats", "-f", "null", "-"],
                capture_output=True,
                text=True,
            ).stderr.count("Peak level dB: -38.")
            for path in (track, output)
        ]
        assert peaks[0] > 0 and peaks[1] == peaks[0]

    def test_mkv_keeps_attachments(self, tmp_path):
        font = tmp_path / "font.ttf"
        font.write_bytes(b"not really a font")
        track = tmp_path / "track.mkv"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=d=3",
                "-c:a",
                "aac",
                "-attach",
                str(font),
                "-metadata:s:t",
                "mimetype=application/x-truetype-font",
                str(track),
            ]
        )
        output = tmp_path / "out.mkv"

        ffmpeg_normalize_call([str(track), "-c:a", "aac", "-o", str(output)])

        attachments = [
            s for s in _get_stream_info(str(output)) if s["codec_type"] == "attachment"
        ]
        assert len(attachments) == 1
        assert attachments[0]["tags"]["filename"] == "font.ttf"

    def test_dry(self):
        ffmpeg_normalize_call(["tests/test.mp4", "-n"])
        assert not os.path.isfile("normalized/test.mkv")

    def test_only_supports_one_stream_output(self):
        os.makedirs("normalized", exist_ok=True)
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.mp4", "-o", "normalized/test.wav", "-v"]
        )
        assert "Output file only supports one stream" in stderr

    def test_peak(self):
        ffmpeg_normalize_call(["tests/test.mp4", "-nt", "peak", "-t", "0"])
        assert os.path.isfile("normalized/test.mkv")
        assert fuzzy_equal(
            _get_stats("normalized/test.mkv", "peak"),
            [
                {
                    "input_file": "normalized/test.mkv",
                    "output_file": "normalized/test.mkv",
                    "stream_id": 1,
                    "ebu_pass1": None,
                    "ebu_pass2": None,
                    "mean": -14.8,
                    "max": -0.0,
                },
                {
                    "input_file": "normalized/test.mkv",
                    "output_file": "normalized/test.mkv",
                    "stream_id": 2,
                    "ebu_pass1": None,
                    "ebu_pass2": None,
                    "mean": -19.3,
                    "max": -0.0,
                },
            ],
        )

    def test_rms(self):
        ffmpeg_normalize_call(["tests/test.mp4", "-nt", "rms", "-t", "-15"])
        assert os.path.isfile("normalized/test.mkv")
        assert fuzzy_equal(
            _get_stats("normalized/test.mkv", "rms"),
            [
                {
                    "input_file": "normalized/test.mkv",
                    "output_file": "normalized/test.mkv",
                    "stream_id": 1,
                    "ebu_pass1": None,
                    "ebu_pass2": None,
                    "mean": -15.0,
                    "max": -0.2,
                },
                {
                    "input_file": "normalized/test.mkv",
                    "output_file": "normalized/test.mkv",
                    "stream_id": 2,
                    "ebu_pass1": None,
                    "ebu_pass2": None,
                    "mean": -15.1,
                    "max": 0.0,
                },
            ],
        )

    def test_ebu(self):
        ffmpeg_normalize_call(["tests/test.mp4", "-nt", "ebu"])
        assert os.path.isfile("normalized/test.mkv")
        assert fuzzy_equal(
            _get_stats("normalized/test.mkv", "ebu"),
            [
                {
                    "input_file": "normalized/test.mkv",
                    "output_file": "normalized/test.mkv",
                    "stream_id": 1,
                    "ebu_pass1": {
                        "input_i": -23.00,
                        "input_tp": -10.32,
                        "input_lra": 2.40,
                        "input_thresh": -33.06,
                        "output_i": -22.03,
                        "output_tp": -8.89,
                        "output_lra": 2.30,
                        "output_thresh": -32.12,
                        "normalization_type": "dynamic",
                        "target_offset": -0.97,
                    },
                    "ebu_pass2": None,
                    "mean": None,
                    "max": None,
                },
                {
                    "input_file": "normalized/test.mkv",
                    "output_file": "normalized/test.mkv",
                    "stream_id": 2,
                    "ebu_pass1": {
                        "input_i": -22.98,
                        "input_tp": -10.72,
                        "input_lra": 2.10,
                        "input_thresh": -33.03,
                        "output_i": -22.16,
                        "output_tp": -9.46,
                        "output_lra": 2.10,
                        "output_thresh": -32.25,
                        "normalization_type": "dynamic",
                        "target_offset": -0.84,
                    },
                    "ebu_pass2": None,
                    "mean": None,
                    "max": None,
                },
            ],
        )

    def test_threshold_skips_file_at_target(self, tmp_path):
        """A file already within the threshold of the target is skipped and
        copied through verbatim, reported as 'skipped' in the stats."""
        # tests/test.m4a is at roughly -22.5 LUFS, within 0.5 of the -23 default
        input_file = tmp_path / "in.m4a"
        shutil.copy("tests/test.m4a", input_file)
        output_file = tmp_path / "out.m4a"

        stdout, _ = ffmpeg_normalize_call(
            [
                str(input_file),
                "-o",
                str(output_file),
                "-c:a",
                "aac",
                "--threshold",
                "0.5",
                "--print-stats",
            ]
        )
        assert output_file.exists()
        # the skipped file is copied through unchanged
        assert output_file.read_bytes() == input_file.read_bytes()

        stats = json.loads(stdout)
        assert len(stats) > 0
        assert all(s["status"] == "skipped" for s in stats)

    def test_threshold_disabled_by_default(self, tmp_path):
        """By default (threshold 0), a file at the target is still normalized."""
        input_file = tmp_path / "in.m4a"
        shutil.copy("tests/test.m4a", input_file)
        output_file = tmp_path / "out.m4a"

        # no --threshold given, and an explicit 0 should behave the same way
        for extra_args in ([], ["--threshold", "0"]):
            stdout, _ = ffmpeg_normalize_call(
                [
                    str(input_file),
                    "-o",
                    str(output_file),
                    "-c:a",
                    "aac",
                    "-f",
                    "--print-stats",
                    *extra_args,
                ]
            )
            stats = json.loads(stdout)
            assert len(stats) > 0
            assert all(s["status"] == "normalized" for s in stats)

    def test_status_normalized_when_not_at_target(self):
        """A file far from the target is normalized and reported as such."""
        # tests/test.mp4 is at roughly -40 LUFS, far from the -23 default
        stdout, _ = ffmpeg_normalize_call(["tests/test.mp4", "-f", "--print-stats"])
        stats = json.loads(stdout)
        assert len(stats) > 0
        assert all(s["status"] == "normalized" for s in stats)
        # no error key for successfully processed files
        assert all("error" not in s for s in stats)

    def test_skip_exit_code_is_zero(self, tmp_path):
        """Skipping a file (already at target) is not an error: exit code 0."""
        input_file = tmp_path / "in.m4a"
        shutil.copy("tests/test.m4a", input_file)
        output_file = tmp_path / "out.m4a"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "ffmpeg_normalize",
                str(input_file),
                "-o",
                str(output_file),
                "-c:a",
                "aac",
                "--threshold",
                "0.5",
            ],
            capture_output=True,
        )
        assert result.returncode == 0

    def test_error_status_and_nonzero_exit_code(self, tmp_path):
        """A processing failure is reported per-file and yields a non-zero exit
        code, while still printing stats with the error attribute."""
        output_file = tmp_path / "out.mkv"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "ffmpeg_normalize",
                "tests/test.mp4",
                "-o",
                str(output_file),
                "-c:a",
                "definitelynotacodec",
                "--print-stats",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        stats = json.loads(result.stdout)
        assert any(s["status"] == "error" for s in stats)
        assert any(s.get("error") for s in stats)

    def test_acodec(self):
        ffmpeg_normalize_call(["tests/test.mp4", "-c:a", "aac"])
        assert os.path.isfile("normalized/test.mkv")
        assert _get_stream_info("normalized/test.mkv")[1]["codec_name"] == "aac"

    def test_abr(self):
        os.makedirs("normalized", exist_ok=True)
        ffmpeg_normalize_call(
            [
                "tests/test.mp4",
                "-c:a",
                "aac",
                "-b:a",
                "320k",
                "-o",
                "normalized/test.aac",
            ]
        )
        assert os.path.isfile("normalized/test.aac")
        assert _get_stream_info("normalized/test.aac")[0]["codec_name"] == "aac"
        assert (
            abs(133000 - float(_get_stream_info("normalized/test.aac")[0]["bit_rate"]))
            > 10000
        )

    def test_ar(self):
        ffmpeg_normalize_call(["tests/test.mp4", "-ar", "48000"])
        assert os.path.isfile("normalized/test.mkv")
        assert _get_stream_info("normalized/test.mkv")[1]["sample_rate"] == "48000"

    def test_vcodec(self):
        ffmpeg_normalize_call(["tests/test.mp4", "-c:v", "libx265"])
        assert os.path.isfile("normalized/test.mkv")
        assert _get_stream_info("normalized/test.mkv")[0]["codec_name"] == "hevc"

    def test_extra_input_options_json(self):
        ffmpeg_normalize_call(
            ["tests/test.mp4", "-c:a", "aac", "-ei", '[ "-f", "mp4" ]']
        )
        # FIXME: some better test that options are respected?
        assert os.path.isfile("normalized/test.mkv")

    def test_extra_output_options_json(self):
        ffmpeg_normalize_call(
            ["tests/test.mp4", "-c:a", "aac", "-e", '[ "-vbr", "3" ]']
        )
        # FIXME: some better test that options are respected?
        assert os.path.isfile("normalized/test.mkv")

    def test_ofmt_pcm_fail(self):
        # Explicitly asking for PCM in a container that cannot hold it still fails.
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test.mp4",
                "-ofmt",
                "mp3",
                "-o",
                "normalized/test.mp3",
                "-c:a",
                "pcm_s16le",
                "-vn",
                "-sn",
            ]
        )
        assert "does not support" in stderr

    def test_ofmt_mp3(self):
        ffmpeg_normalize_call(
            [
                "tests/test.mp4",
                "-ofmt",
                "mp3",
                "-o",
                "normalized/test.mp3",
                "-c:a",
                "libmp3lame",
                "-vn",
                "-sn",
            ]
        )
        assert os.path.isfile("normalized/test.mp3")

    def test_ofmt_mp3_auto_codec(self):
        # Without -c:a, the codec is taken from the output format.
        ffmpeg_normalize_call(
            [
                "tests/test.mp4",
                "-ofmt",
                "mp3",
                "-o",
                "normalized/test.mp3",
                "-vn",
                "-sn",
            ]
        )
        assert os.path.isfile("normalized/test.mp3")
        assert _get_stream_info("normalized/test.mp3")[0]["codec_name"] == "mp3"

    def test_ext_pcm_fail(self):
        # Explicitly asking for PCM in a container that cannot hold it still fails.
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.mp4", "-ext", "mp3", "-c:a", "pcm_s16le"]
        )
        assert "does not support" in stderr

    @pytest.mark.parametrize("flags", [["-ext", "ts"], ["-ofmt", "mpegts"]])
    def test_mpegts_pcm_fail(self, flags):
        # ffmpeg would write the audio as private data that cannot be read back.
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.mp4", *flags, "-c:a", "pcm_s16le"]
        )
        assert "does not support PCM audio" in stderr

    @pytest.mark.parametrize(
        ("extension", "flags"),
        [
            ("ts", []),
            ("mts", []),
            ("m2t", []),
            ("bin", ["-ofmt", "mpegts"]),
            ("m2ts", ["-e", "-mpegts_m2ts_mode 0"]),
        ],
    )
    def test_bluray_pcm_requires_m2ts_mode(self, tmp_path, extension, flags):
        output = tmp_path / f"out.{extension}"
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.m4a", "-c:a", "pcm_bluray", "-o", str(output), *flags]
        )
        assert "pcm_bluray requires M2TS mode" in stderr
        assert not output.exists()

    def test_ext_mp3(self):
        ffmpeg_normalize_call(["tests/test.mp4", "-ext", "mp3", "-c:a", "libmp3lame"])
        assert os.path.isfile("normalized/test.mp3")

    def test_ext_mp3_auto_codec(self):
        # Without -c:a, the codec is taken from the output extension.
        ffmpeg_normalize_call(["tests/test.mp4", "-ext", "mp3"])
        assert os.path.isfile("normalized/test.mp3")
        assert _get_stream_info("normalized/test.mp3")[0]["codec_name"] == "mp3"

    def test_ext_flac_auto_codec(self):
        ffmpeg_normalize_call(["tests/test.m4a", "-ext", "flac"])
        assert os.path.isfile("normalized/test.flac")
        assert _get_stream_info("normalized/test.flac")[0]["codec_name"] == "flac"

    @pytest.mark.skipif(
        not _has_encoder("libopus"), reason="libopus encoder not available"
    )
    def test_ext_opus_auto_codec(self):
        ffmpeg_normalize_call(["tests/test.m4a", "-o", "normalized/test.opus"])
        assert os.path.isfile("normalized/test.opus")
        assert _get_stream_info("normalized/test.opus")[0]["codec_name"] == "opus"

    @pytest.mark.parametrize(
        ("extension", "flags", "codec"),
        [
            ("aac", [], "aac"),
            ("ac3", [], "ac3"),
            ("eac3", [], "eac3"),
            ("f4v", [], "aac"),
            ("m4b", [], "aac"),
            ("m4v", [], "aac"),
            ("m2t", [], "mp2"),
            ("m2ts", [], "mp2"),
            ("mp2", [], "mp2"),
            ("mts", [], "mp2"),
            ("ts", [], "mp2"),
            ("tta", [], "tta"),
            ("wv", [], "wavpack"),
            ("m4r", ["-ofmt", "ipod"], "aac"),
            ("bin", ["-ofmt", "adts"], "aac"),
            ("bin", ["-ofmt", "mpegts"], "mp2"),
            # Blu-ray PCM is the only PCM codec that MPEG-TS can store.
            ("m2ts", ["-c:a", "pcm_bluray"], "pcm_bluray"),
            ("m2ts", ["-ofmt", "mpegts", "-c:a", "pcm_bluray"], "pcm_bluray"),
            ("ts", ["-c:a", "pcm_bluray", "-e", "-mpegts_m2ts_mode 1"], "pcm_bluray"),
            # An explicit format overrides the extension, including for PCM.
            ("m4v", ["-ofmt", "mov"], "pcm_s16le"),
            ("m4v", ["-ofmt", "mov", "-c:a", "pcm_s16le"], "pcm_s16le"),
            ("wv", ["-ofmt", "wav"], "pcm_s16le"),
        ],
    )
    def test_output_codec_selection(self, tmp_path, extension, flags, codec):
        output = tmp_path / f"out.{extension}"
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.m4a", "-nt", "peak", "-o", str(output), *flags]
        )
        assert output.is_file(), stderr
        assert [s["codec_name"] for s in _get_stream_info(str(output))] == [codec]

    def test_muxer_default_audio_encoder(self):
        # The resolver mirrors ffmpeg's own default codec per container.
        from ffmpeg_normalize._cmd_utils import get_muxer_default_audio_encoder

        assert get_muxer_default_audio_encoder("flac") == "flac"
        assert get_muxer_default_audio_encoder("mp4") == "aac"
        # m4a's muxer is registered as "ipod", which must be resolved.
        assert get_muxer_default_audio_encoder("m4a") == "aac"

    def test_version(self):
        stdout, _ = ffmpeg_normalize_call(["--version"])
        assert "ffmpeg-normalize v" in stdout

    @pytest.mark.parametrize("flag", ["-h", "--help"])
    def test_help(self, flag):
        result = subprocess.run(
            [sys.executable, "-m", "ffmpeg_normalize", flag],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert "usage: ffmpeg-normalize" in result.stdout
        assert "--keep-bit-depth" in result.stdout
        assert "--no-keep-bit-depth" in result.stdout

    def test_progress(self):
        _, stderr = ffmpeg_normalize_call(["tests/test.mp4", "-pr"])
        # Without a terminal, rich prints the final state of the overall bar
        assert "Files" in stderr
        assert "100%" in stderr
        assert "1/1" in stderr
        assert os.path.isfile("normalized/test.mkv")

    def test_no_progress_when_not_a_terminal(self):
        # Progress bars are only shown by default in interactive terminals
        _, stderr = ffmpeg_normalize_call(["tests/test.mp4", "-f"])
        assert "Files" not in stderr
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.mp4", "-f", "-pr", "--no-progress"]
        )
        assert "Files" not in stderr

    def test_duration(self):
        _, stderr = ffmpeg_normalize_call(["tests/test.m4a", "--debug"])
        assert "Found duration: " in stderr

    def test_duration_fraction_is_centiseconds(self, tmp_path):
        # ffmpeg prints "Duration: 00:00:03.45": the last two digits are
        # centiseconds, so the parsed duration must be 3.45 s, not 3.045 s
        input_file = tmp_path / "in.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=3.45",
                str(input_file),
            ],
            check=True,
            capture_output=True,
        )
        from ffmpeg_normalize import FFmpegNormalize

        normalizer = FFmpegNormalize()
        normalizer.add_media_file(str(input_file), str(tmp_path / "out.wav"))
        stream = normalizer.media_files[0].streams["audio"][0]
        assert stream.duration == pytest.approx(3.45)

    def test_pre_filters(self):
        ffmpeg_normalize_call(
            [
                "tests/test.m4a",
                "-o",
                "normalized/test2.wav",
                "-prf",
                "volume=0.5,volume=0.5",
            ]
        )
        assert os.path.isfile("normalized/test2.wav")
        assert fuzzy_equal(
            _get_stats("normalized/test2.wav", "ebu"),
            [
                {
                    "input_file": "normalized/test2.wav",
                    "output_file": "normalized/test2.mkv",
                    "stream_id": 0,
                    "ebu_pass1": {
                        "input_i": -23.03,
                        "input_tp": -17.86,
                        "input_lra": 0.4,
                        "input_thresh": -35.86,
                        "output_i": -19.91,
                        "output_tp": -14.76,
                        "output_lra": 0.0,
                        "output_thresh": -32.59,
                        "normalization_type": "dynamic",
                        "target_offset": -3.09,
                    },
                    "ebu_pass2": None,
                    "mean": None,
                    "max": None,
                }
            ],
        )

    def test_post_filters(self):
        ffmpeg_normalize_call(
            [
                "tests/test.m4a",
                "-o",
                "normalized/test2.wav",
                "-pof",
                "volume=0.5,volume=0.5",
            ]
        )
        assert os.path.isfile("normalized/test2.wav")
        assert fuzzy_equal(
            _get_stats("normalized/test2.wav", "ebu"),
            [
                {
                    "input_file": "normalized/test2.wav",
                    "output_file": "normalized/test2.mkv",
                    "stream_id": 0,
                    "ebu_pass1": {
                        "input_i": -35.05,
                        "input_tp": -29.9,
                        "input_lra": 0.4,
                        "input_thresh": -47.87,
                        "output_i": -19.9,
                        "output_tp": -14.76,
                        "output_lra": 0.0,
                        "output_thresh": -32.58,
                        "normalization_type": "dynamic",
                        "target_offset": -3.1,
                    },
                    "ebu_pass2": None,
                    "mean": None,
                    "max": None,
                }
            ],
        )

    def test_quiet(self):
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.mp4", "-ext", "wav", "-vn", "-f", "q"]
        )
        assert "only supports one stream" not in stderr

    def test_audio_channels(self):
        ffmpeg_normalize_call(
            ["tests/test.mp4", "-ac", "1", "-o", "normalized/test.wav"]
        )
        assert os.path.isfile("normalized/test.wav")
        stream_info = _get_stream_info("normalized/test.wav")[0]
        assert stream_info["channels"] == 1

        ffmpeg_normalize_call(
            ["tests/test.mp4", "-ac", "2", "-o", "normalized/test2.wav"]
        )
        assert os.path.isfile("normalized/test2.wav")
        stream_info = _get_stream_info("normalized/test2.wav")[0]
        assert stream_info["channels"] == 2

    def test_peak_with_downmix(self):
        """
        Regression test for https://github.com/slhck/ffmpeg-normalize/issues/316:
        peak normalization combined with -ac downmix should result in the
        target peak in the downmixed output.
        """
        target = -1.0
        ffmpeg_normalize_call(
            [
                "tests/test.mp4",
                "-nt",
                "peak",
                "-t",
                str(target),
                "-ac",
                "2",
                "-o",
                "normalized/test.mkv",
            ]
        )
        assert os.path.isfile("normalized/test.mkv")
        stats = _get_stats("normalized/test.mkv", "peak")
        # Both audio streams in the source should end up close to the target peak.
        for stream_stats in stats:
            assert stream_stats["max"] is not None
            assert abs(stream_stats["max"] - target) < 0.1, (
                f"Stream {stream_stats['stream_id']} peak {stream_stats['max']} "
                f"is not close to target {target}"
            )

    def test_replaygain(self):
        REPLAYGAIN_FILES = [
            "tests/test.mp4",
            "tests/test.mp3",
            "tests/test.ogg",
            "tests/test.opus",
        ]
        try:
            for file in REPLAYGAIN_FILES:
                original_mtime = os.path.getmtime(file)
                ffmpeg_normalize_call([file, "--replaygain"])
                assert os.path.isfile(file)
                assert os.path.getmtime(file) > original_mtime
        except AssertionError:
            print(f"Failed to normalize {file}")
            raise
        finally:
            # git checkout the files!
            for file in REPLAYGAIN_FILES:
                subprocess.run(["git", "checkout", file], check=False)

    def test_replaygain_uppercase_extension(self, tmp_path):
        from mutagen.id3 import ID3
        from mutagen.mp3 import MP3

        track = tmp_path / "TEST.MP3"
        shutil.copy("tests/test.mp3", track)
        mp3 = MP3(str(track), ID3=ID3)
        assert mp3.tags is not None
        mp3.tags.delall("TXXX")
        mp3.save()

        ffmpeg_normalize_call([str(track), "--replaygain"])

        tags = MP3(str(track), ID3=ID3).tags
        assert tags is not None
        assert "TXXX:REPLAYGAIN_TRACK_GAIN" in tags

    def test_replaygain_mp3_replaces_track_tags_regardless_of_case(self, tmp_path):
        from mutagen.id3 import ID3, TXXX

        track = tmp_path / "tagged.mp3"
        shutil.copy("tests/test.mp3", track)
        tags = ID3(str(track))
        tags.add(TXXX(desc="replaygain_track_gain", text=["+10.00 dB"]))
        tags.add(TXXX(desc="ReplayGain_Track_Peak", text=["0.123456"]))
        tags.add(TXXX(desc="REPLAYGAIN_TRACK_GAIN", text=["+20.00 dB"]))
        tags.add(TXXX(desc="replaygain_album_gain", text=["-4.00 dB"]))
        tags.add(TXXX(desc="comment", text=["Keep me"]))
        tags.save()

        ffmpeg_normalize_call([str(track), "--replaygain"])

        tags = ID3(str(track))
        track_keys = {
            key for key in tags if key.upper().startswith("TXXX:REPLAYGAIN_TRACK_")
        }
        assert track_keys == {
            "TXXX:REPLAYGAIN_TRACK_GAIN",
            "TXXX:REPLAYGAIN_TRACK_PEAK",
        }
        assert tags["TXXX:REPLAYGAIN_TRACK_GAIN"].text[0] not in {
            "+10.00 dB",
            "+20.00 dB",
        }
        assert tags["TXXX:REPLAYGAIN_TRACK_PEAK"].text != ["0.123456"]
        assert tags["TXXX:replaygain_album_gain"].text == ["-4.00 dB"]
        assert tags["TXXX:comment"].text == ["Keep me"]

    def test_replaygain_mp4_replaces_track_tags_regardless_of_case(self, tmp_path):
        from mutagen.mp4 import MP4

        prefix = "----:com.apple.iTunes:"
        track = tmp_path / "tagged.mp4"
        shutil.copy("tests/test.mp4", track)
        mp4 = MP4(str(track))
        if mp4.tags is None:
            mp4.add_tags()
        assert mp4.tags is not None
        mp4.tags[prefix + "replaygain_track_gain"] = [b"+10.00 dB"]
        mp4.tags[prefix + "ReplayGain_Track_Peak"] = [b"0.123456"]
        mp4.tags[prefix + "replaygain_album_gain"] = [b"-4.00 dB"]
        mp4.tags[prefix + "comment"] = [b"Keep me"]
        mp4.save()

        ffmpeg_normalize_call([str(track), "--replaygain"])

        tags = MP4(str(track)).tags
        assert tags is not None
        assert {key for key in tags if "REPLAYGAIN_TRACK_" in key.upper()} == {
            prefix + "REPLAYGAIN_TRACK_GAIN",
            prefix + "REPLAYGAIN_TRACK_PEAK",
        }
        assert tags[prefix + "REPLAYGAIN_TRACK_GAIN"] != [b"+10.00 dB"]
        assert tags[prefix + "REPLAYGAIN_TRACK_PEAK"] != [b"0.123456"]
        assert tags[prefix + "replaygain_album_gain"] == [b"-4.00 dB"]
        assert tags[prefix + "comment"] == [b"Keep me"]

    def test_replaygain_mp3_without_id3_tag(self, tmp_path):
        from mutagen.id3 import ID3
        from mutagen.mp3 import MP3

        track = tmp_path / "notag.mp3"
        subprocess.check_call(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=d=3",
                "-c:a",
                "libmp3lame",
                "-id3v2_version",
                "0",
                str(track),
            ]
        )
        assert MP3(str(track), ID3=ID3).tags is None

        ffmpeg_normalize_call([str(track), "--replaygain"])

        tags = MP3(str(track), ID3=ID3).tags
        assert tags is not None
        assert "TXXX:REPLAYGAIN_TRACK_GAIN" in tags

    @pytest.mark.parametrize("source", ["anullsrc=d=1", "sine=d=0.2"])
    def test_replaygain_leaves_unmeasurable_audio_untouched(self, tmp_path, source):
        track = tmp_path / "clip.mp3"
        subprocess.check_call(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, str(track)]
        )
        original = track.read_bytes()

        subprocess.check_call(
            [sys.executable, "-m", "ffmpeg_normalize", str(track), "--replaygain"]
        )

        assert track.read_bytes() == original

    def test_replaygain_opus_r128_ignores_target_level(self, tmp_path):
        from mutagen.oggopus import OggOpus

        gains = []
        for target in ("-23", "-16"):
            track = tmp_path / f"track{target}.opus"
            shutil.copy("tests/test.opus", track)
            ffmpeg_normalize_call([str(track), "--replaygain", "-t", target])
            gains.append(OggOpus(str(track))["R128_TRACK_GAIN"])

        # R128 gain is defined relative to -23 LUFS
        assert gains[0] == gains[1]

    def test_replaygain_opus_in_ogg(self, tmp_path):
        from mutagen.oggopus import OggOpus

        # the same file must get the same tag, whatever its extension
        gains = []
        for name in ("track.ogg", "track.opus"):
            track = tmp_path / name
            shutil.copy("tests/test.opus", track)
            OggOpus(str(track)).delete()
            ffmpeg_normalize_call([str(track), "--replaygain"])
            opus = OggOpus(str(track))
            assert "REPLAYGAIN_TRACK_GAIN" not in opus
            gains.append(opus["R128_TRACK_GAIN"])

        assert gains[0] == gains[1]

    def test_replaygain_flac_in_ogg(self, tmp_path):
        from mutagen.oggflac import OggFLAC

        track = tmp_path / "track.ogg"
        subprocess.check_call(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=3"]
            + ["-c:a", "flac", track]
        )

        ffmpeg_normalize_call([str(track), "--replaygain"])

        flac = OggFLAC(str(track))
        assert "REPLAYGAIN_TRACK_GAIN" in flac
        assert "REPLAYGAIN_TRACK_PEAK" in flac

    def test_replaygain_ogg_without_known_codec(self, tmp_path):
        track = tmp_path / "track.ogg"
        subprocess.check_call(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=3"]
            + ["-f", "wav", track]
        )
        original = track.read_bytes()

        _, stderr = ffmpeg_normalize_call([str(track), "--replaygain"])

        assert "No Vorbis, Opus or FLAC stream found" in stderr
        assert track.read_bytes() == original

    def test_audio_streams_single(self):
        """Test normalizing only a single audio stream"""
        ffmpeg_normalize_call(["tests/test.mp4", "-as", "1", "-nt", "ebu"])
        assert os.path.isfile("normalized/test.mkv")
        # Check that output has only 1 audio stream
        streams = _get_stream_info("normalized/test.mkv")
        audio_streams = [s for s in streams if s["codec_type"] == "audio"]
        assert len(audio_streams) == 1
        # Verify stats show only one stream was normalized
        stats = _get_stats("normalized/test.mkv", "ebu")
        assert len(stats) == 1
        assert stats[0]["stream_id"] == 1

    def test_selected_stream_for_single_stream_output(self, tmp_path):
        output = tmp_path / "selected.wav"
        # Stream 1 is stereo, stream 2 is 5.1.
        ffmpeg_normalize_call(["tests/test.mp4", "-as", "2", "-o", str(output)])
        streams = _get_stream_info(str(output))
        assert len(streams) == 1
        assert streams[0]["channels"] == 6

    def test_missing_stream_for_single_stream_output(self, tmp_path):
        output = tmp_path / "selected.wav"
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.mp4", "-as", "99", "-o", str(output)]
        )
        assert "No audio streams selected" in stderr
        assert not output.exists()

    def test_audio_streams_multiple(self):
        """Test normalizing multiple specific audio streams"""
        ffmpeg_normalize_call(["tests/test.mp4", "-as", "1,2", "-nt", "ebu"])
        assert os.path.isfile("normalized/test.mkv")
        # Check that output has 2 audio streams
        streams = _get_stream_info("normalized/test.mkv")
        audio_streams = [s for s in streams if s["codec_type"] == "audio"]
        assert len(audio_streams) == 2
        # Verify stats show both streams were normalized
        stats = _get_stats("normalized/test.mkv", "ebu")
        assert len(stats) == 2

    def test_audio_streams_with_keep_other(self):
        """Test normalizing one stream while keeping others as passthrough"""
        ffmpeg_normalize_call(
            ["tests/test.mp4", "-as", "1", "--keep-other-audio", "-nt", "ebu"]
        )
        assert os.path.isfile("normalized/test.mkv")
        # Check that output has 2 audio streams (1 normalized, 1 passthrough)
        streams = _get_stream_info("normalized/test.mkv")
        audio_streams = [s for s in streams if s["codec_type"] == "audio"]
        assert len(audio_streams) == 2
        # First audio stream should be normalized (PCM or similar)
        assert "pcm" in audio_streams[0]["codec_name"]
        # Second audio stream should be copied (ac3)
        assert audio_streams[1]["codec_name"] == "ac3"

    def test_audio_default_only(self):
        """Test normalizing only default audio streams"""
        # Note: test.mp4 has both audio streams marked as default
        ffmpeg_normalize_call(["tests/test.mp4", "--audio-default-only", "-nt", "ebu"])
        assert os.path.isfile("normalized/test.mkv")
        # Since both streams are default, both should be normalized
        streams = _get_stream_info("normalized/test.mkv")
        audio_streams = [s for s in streams if s["codec_type"] == "audio"]
        assert len(audio_streams) == 2
        # Verify stats show both streams were normalized
        stats = _get_stats("normalized/test.mkv", "ebu")
        assert len(stats) == 2

    def test_audio_streams_invalid_option_combination(self):
        """Test that using both --audio-streams and --audio-default-only fails"""
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.mp4", "-as", "1", "--audio-default-only"]
        )
        assert "Cannot use both" in stderr

    def test_keep_mtime(self, tmp_path):
        """The output file should inherit the input file's modification time."""
        input_file = tmp_path / "test.wav"
        output_file = tmp_path / "out.wav"
        # Create a small wav source and give it a known, old modification time
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-sample_fmt",
                "s16",
                str(input_file),
            ],
            check=True,
            capture_output=True,
        )
        old_mtime = 1577880000  # 2020-01-01 12:00:00 UTC
        os.utime(input_file, (old_mtime, old_mtime))

        ffmpeg_normalize_call(
            [
                str(input_file),
                "-o",
                str(output_file),
                "-nt",
                "peak",
                "-t",
                "0",
                "-f",
                "--keep-mtime",
            ]
        )
        assert output_file.is_file()
        assert abs(output_file.stat().st_mtime - old_mtime) < 1

    def test_keep_mtime_not_set_by_default(self, tmp_path):
        """Without --keep-mtime, the output file should have a fresh mtime."""
        input_file = tmp_path / "test.wav"
        output_file = tmp_path / "out.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-sample_fmt",
                "s16",
                str(input_file),
            ],
            check=True,
            capture_output=True,
        )
        old_mtime = 1577880000  # 2020-01-01 12:00:00 UTC
        os.utime(input_file, (old_mtime, old_mtime))

        ffmpeg_normalize_call(
            [str(input_file), "-o", str(output_file), "-nt", "peak", "-t", "0", "-f"]
        )
        assert output_file.is_file()
        assert output_file.stat().st_mtime > old_mtime

    @pytest.mark.skipif(not _has_encoder("flac"), reason="flac encoder not available")
    def test_keep_bit_depth_flac(self, tmp_path):
        """Bit depth is preserved by default; --no-keep-bit-depth opts out."""
        input_file = tmp_path / "in.flac"
        out_default = tmp_path / "out_default.flac"
        out_no_keep = tmp_path / "out_no_keep.flac"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-sample_fmt",
                "s16",
                "-c:a",
                "flac",
                str(input_file),
            ],
            check=True,
            capture_output=True,
        )
        assert _get_stream_info(str(input_file))[0]["sample_fmt"] == "s16"

        # By default, the 16-bit depth is preserved
        ffmpeg_normalize_call(
            [
                str(input_file),
                "-o",
                str(out_default),
                "-nt",
                "peak",
                "-t",
                "0",
                "-c:a",
                "flac",
                "-f",
            ]
        )
        assert _get_stream_info(str(out_default))[0]["sample_fmt"] == "s16"

        # With --no-keep-bit-depth, ffmpeg promotes the FLAC output to s32
        ffmpeg_normalize_call(
            [
                str(input_file),
                "-o",
                str(out_no_keep),
                "-nt",
                "peak",
                "-t",
                "0",
                "-c:a",
                "flac",
                "--no-keep-bit-depth",
                "-f",
            ]
        )
        assert _get_stream_info(str(out_no_keep))[0]["sample_fmt"] == "s32"

    @pytest.mark.skipif(not _has_encoder("flac"), reason="flac encoder not available")
    def test_keep_bit_depth_float_left_to_encoder(self, tmp_path):
        """A floating-point source is left to the encoder, not forced to integer."""
        input_file = tmp_path / "float.wav"
        output_file = tmp_path / "out.flac"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-c:a",
                "pcm_f32le",
                str(input_file),
            ],
            check=True,
            capture_output=True,
        )
        assert _get_stream_info(str(input_file))[0]["sample_fmt"] == "flt"

        # Default keep-bit-depth must not crash on a float source; the encoder
        # picks the format (FLAC stores float input as s32).
        ffmpeg_normalize_call(
            [
                str(input_file),
                "-o",
                str(output_file),
                "-nt",
                "peak",
                "-t",
                "0",
                "-c:a",
                "flac",
                "-f",
            ]
        )
        assert output_file.is_file()
        assert _get_stream_info(str(output_file))[0]["sample_fmt"] == "s32"

    def test_keep_other_and_keep_original_conflict(self):
        """Test that using both --keep-other-audio and --keep-original-audio fails"""
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test.mp4",
                "-as",
                "1",
                "--keep-other-audio",
                "--keep-original-audio",
            ]
        )
        assert "Cannot use both" in stderr

    def test_write_encoder_settings_ebu(self):
        ffmpeg_normalize_call(
            [
                "tests/test.mp3",
                "-o",
                "normalized/test.mkv",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "--write-encoder-settings",
            ]
        )
        assert os.path.isfile("normalized/test.mkv")
        tags = _get_stream_info("normalized/test.mkv")[0]["tags"]
        settings = tags.get("ENCODER_SETTINGS") or tags.get("encoder_settings")
        assert settings is not None
        assert settings.startswith("-c:a aac -b:a 128k")
        assert "-af loudnorm=" in settings
        assert "measured_i=" in settings
        # the diagnostic-only print_format option is stripped
        assert "print_format" not in settings

    def test_write_encoder_settings_peak(self):
        ffmpeg_normalize_call(
            [
                "tests/test.mp3",
                "-o",
                "normalized/test.mkv",
                "-nt",
                "peak",
                "-t",
                "-5",
                "--write-encoder-settings",
            ]
        )
        assert os.path.isfile("normalized/test.mkv")
        tags = _get_stream_info("normalized/test.mkv")[0]["tags"]
        settings = tags.get("ENCODER_SETTINGS") or tags.get("encoder_settings")
        assert settings is not None
        assert settings.startswith("-c:a ")
        assert "-af volume=" in settings

    def test_write_encoder_settings_extra_output_options(self):
        ffmpeg_normalize_call(
            [
                "tests/test.mp3",
                "-o",
                "normalized/test.mkv",
                "-c:a",
                "aac",
                "-e",
                '[ "-cutoff", "15000" ]',
                "--write-encoder-settings",
            ]
        )
        assert os.path.isfile("normalized/test.mkv")
        tags = _get_stream_info("normalized/test.mkv")[0]["tags"]
        settings = tags.get("ENCODER_SETTINGS") or tags.get("encoder_settings")
        assert settings is not None
        # extra output options are appended verbatim after the filter chain
        assert settings.endswith("-cutoff 15000")

    def test_write_encoder_settings_metadata_disable(self):
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test.mp3",
                "-o",
                "normalized/test.mkv",
                "-c:a",
                "aac",
                "--write-encoder-settings",
                "-mn",
            ]
        )
        assert os.path.isfile("normalized/test.mkv")
        assert "no effect" in stderr
        tags = _get_stream_info("normalized/test.mkv")[0].get("tags", {})
        assert "ENCODER_SETTINGS" not in tags
        assert "encoder_settings" not in tags


def _summary_table(stderr: str) -> List[List[str]]:
    """
    Return the data rows of the --print-summary table as lists of cells.
    """
    lines = stderr.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Summary ("))
    # Skip the title, empty line, headings and separator line, and stop at the
    # first line that is not a table row (e.g. error messages)
    rows = []
    for line in lines[start + 4 :]:
        if not line.startswith("tests/"):
            break
        rows.append(line.split())
    return rows


class TestPrintSummary:
    """Tests for the --print-summary table and the summary API."""

    def test_ebu_multiple_files(self, tmp_path):
        stdout, stderr = ffmpeg_normalize_call(
            [
                "tests/test_loud.m4a",
                "tests/test_quiet.m4a",
                "-of",
                str(tmp_path),
                "--print-summary",
                "--print-stats",
            ]
        )
        assert (
            "Summary (EBU R128 normalization, target: -23.0 LUFS, "
            "true peak: -2.0 dBTP)" in stderr
        )
        assert "Input (LUFS)" in stderr
        assert "True peak (dBTP)" in stderr

        # JSON on stdout is not affected by the summary
        stats = json.loads(stdout)
        assert len(stats) == 2

        rows = _summary_table(stderr)
        assert [row[0] for row in rows] == [
            "tests/test_loud.m4a",
            "tests/test_quiet.m4a",
        ]
        for row, stream_stats in zip(rows, stats):
            _, stream_id, input_i, output_i, output_tp, gain, status = row
            assert int(stream_id) == stream_stats["stream_id"]
            assert float(input_i) == pytest.approx(
                stream_stats["ebu_pass1"]["input_i"], abs=0.05
            )
            assert float(output_i) == pytest.approx(
                stream_stats["ebu_pass2"]["output_i"], abs=0.05
            )
            assert float(output_tp) == pytest.approx(
                stream_stats["ebu_pass2"]["output_tp"], abs=0.05
            )
            assert float(gain) == pytest.approx(
                stream_stats["ebu_pass2"]["output_i"]
                - stream_stats["ebu_pass2"]["input_i"],
                abs=0.05,
            )
            assert status == "normalized"

    def test_summary_not_printed_by_default(self, tmp_path):
        _, stderr = ffmpeg_normalize_call(["tests/test_loud.m4a", "-of", str(tmp_path)])
        assert "Summary (" not in stderr

    @pytest.mark.parametrize("normalization_type", ["rms", "peak"])
    def test_peak_rms_reach_target(self, tmp_path, normalization_type):
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test_loud.m4a",
                "tests/test_quiet.m4a",
                "-of",
                str(tmp_path),
                "-nt",
                normalization_type,
                "-t",
                "-20",
                "--print-summary",
            ]
        )
        rows = _summary_table(stderr)
        assert len(rows) == 2
        for row in rows:
            input_level, output_level = float(row[2]), float(row[3])
            gain = float(row[-2])
            assert output_level == pytest.approx(-20.0, abs=0.05)
            assert input_level + gain == pytest.approx(output_level, abs=0.15)
            assert row[-1] == "normalized"
        if normalization_type == "peak":
            # Peak normalization has no separate peak column
            assert "Peak (dBFS)" not in stderr
            assert all(len(row) == 6 for row in rows)
        else:
            assert "Peak (dBFS)" in stderr
            assert all(len(row) == 7 for row in rows)

    def test_batch_mode_uses_same_gain(self, tmp_path):
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test_loud.m4a",
                "tests/test_quiet.m4a",
                "tests/test_normal.m4a",
                "-of",
                str(tmp_path),
                "-nt",
                "rms",
                "--batch",
                "--print-summary",
            ]
        )
        assert "batch mode" in stderr
        gains = {row[-2] for row in _summary_table(stderr)}
        assert len(gains) == 1

    def test_batch_mode_refuses_existing_outputs(self, tmp_path):
        args = [
            "tests/test_loud.m4a",
            "tests/test_quiet.m4a",
            "-of",
            str(tmp_path),
            "-ext",
            "wav",
            "-nt",
            "peak",
            "--batch",
        ]
        ffmpeg_normalize_call(args)
        (tmp_path / "test_quiet.wav").unlink()
        loud_mtime = os.path.getmtime(tmp_path / "test_loud.wav")

        # re-running would compute the batch reference from the quiet file
        # alone, so it must refuse instead of skipping the existing output
        _, stderr = ffmpeg_normalize_call(args)

        assert "output files already exist" in stderr
        assert not (tmp_path / "test_quiet.wav").exists()
        assert os.path.getmtime(tmp_path / "test_loud.wav") == loud_mtime

    def test_lower_only_shows_zero_gain(self, tmp_path):
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test_quiet.m4a",
                "-of",
                str(tmp_path),
                "-nt",
                "peak",
                "-t",
                "0",
                "--lower-only",
                "--print-summary",
            ]
        )
        (row,) = _summary_table(stderr)
        assert row[2] == row[3]
        assert row[-2] == "+0.0"

    def test_dynamic_mode(self, tmp_path):
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test_loud.m4a",
                "-of",
                str(tmp_path),
                "--dynamic",
                "--print-summary",
            ]
        )
        assert "dynamic mode" in stderr
        (row,) = _summary_table(stderr)
        # Input level comes from the second pass, as there is no first pass
        assert row[2] != "-"
        assert float(row[3]) == pytest.approx(-23.0, abs=0.5)

    def test_dry_run_shows_missing_output_values(self, tmp_path):
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test_loud.m4a",
                "-of",
                str(tmp_path),
                "-n",
                "--print-summary",
            ]
        )
        assert "dry run" in stderr
        (row,) = _summary_table(stderr)
        assert row[2] != "-"
        assert row[3:6] == ["-", "-", "-"]

    def test_skipped_file(self, tmp_path):
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test.m4a",
                "-o",
                str(tmp_path / "out.m4a"),
                "-c:a",
                "aac",
                "--threshold",
                "0.5",
                "--print-summary",
            ]
        )
        rows = _summary_table(stderr)
        assert len(rows) > 0
        for row in rows:
            assert row[2] == row[3]
            assert row[-2] == "+0.0"
            assert row[-1] == "skipped"

    def test_error_file(self, tmp_path):
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test_loud.m4a",
                "-o",
                str(tmp_path / "out.mkv"),
                "-c:a",
                "definitelynotacodec",
                "--print-summary",
            ]
        )
        (row,) = _summary_table(stderr)
        assert row[2] != "-"
        assert row[3:] == ["-", "-", "-", "error"]

    def test_selected_streams_only(self, tmp_path):
        _, stderr = ffmpeg_normalize_call(
            [
                "tests/test.mp4",
                "-o",
                str(tmp_path / "out.mkv"),
                "--audio-streams",
                "2",
                "--print-summary",
            ]
        )
        rows = _summary_table(stderr)
        assert [row[1] for row in rows] == ["2"]

    def test_api_get_summary(self, tmp_path):
        from ffmpeg_normalize import FFmpegNormalize

        normalizer = FFmpegNormalize(normalization_type="rms", target_level=-20)
        normalizer.add_media_file("tests/test_quiet.m4a", str(tmp_path / "out.mkv"))
        normalizer.run_normalization()

        (row,) = normalizer.get_summary()
        assert row["input_file"] == "tests/test_quiet.m4a"
        assert row["status"] == "normalized"
        assert row["input_level"] is not None
        assert row["gain"] is not None
        assert row["output_level"] == pytest.approx(-20.0, abs=0.01)
        assert row["input_level"] + row["gain"] == pytest.approx(row["output_level"])
        assert "RMS normalization, target: -20.0 dBFS" in normalizer.format_summary()


class TestFileValidation:
    """Tests for pre-batch file validation."""

    def test_nonexistent_file(self):
        """Test that validation fails for non-existent files."""
        _, stderr = ffmpeg_normalize_call(["nonexistent_file.mp4"])
        assert "Validation failed" in stderr
        assert "does not exist" in stderr

    def test_multiple_invalid_files(self):
        """Test that validation reports all invalid files at once."""
        _, stderr = ffmpeg_normalize_call(
            ["nonexistent1.mp4", "nonexistent2.mp4", "nonexistent3.mp4"]
        )
        assert "Validation failed for 3 file(s)" in stderr
        assert "nonexistent1.mp4" in stderr
        assert "nonexistent2.mp4" in stderr
        assert "nonexistent3.mp4" in stderr

    def test_file_without_audio(self, tmp_path):
        """Test that validation fails for files without audio streams."""
        # Create a video-only file using ffmpeg
        video_only = tmp_path / "video_only.mp4"
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x240:d=1",
            "-an",  # no audio
            "-c:v",
            "libx264",
            str(video_only),
        ]
        subprocess.run(cmd, check=True, capture_output=True)

        _, stderr = ffmpeg_normalize_call([str(video_only)])
        assert "Validation failed" in stderr
        assert "does not contain any audio streams" in stderr

    def test_mixed_valid_invalid_files(self, tmp_path):
        """Test that validation fails when mix of valid and invalid files."""
        _, stderr = ffmpeg_normalize_call(
            ["tests/test.mp4", "nonexistent.mp4", "tests/test.m4a"]
        )
        # Should report the invalid file but not the valid ones
        assert "Validation failed for 1 file(s)" in stderr
        assert "nonexistent.mp4" in stderr
        # Valid files should not appear in error messages
        assert "test.mp4" not in stderr or "does not exist" not in stderr

    def test_valid_file_passes_validation(self):
        """Test that valid files pass validation."""
        # Should succeed (file exists and has audio)
        ffmpeg_normalize_call(["tests/test.mp4", "-n"])  # dry run
        # No assertion needed - if validation fails, the command will error

    @pytest.mark.parametrize("in_place", [False, True])
    def test_dry_run_preserves_existing_output(self, tmp_path, in_place):
        """A dry run must not remove tags from an existing destination."""
        from mutagen.id3 import TXXX
        from mutagen.mp3 import MP3

        output = tmp_path / "tagged.mp3"
        shutil.copy("tests/test.mp3", output)
        audio = MP3(output)
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        audio.tags.add(TXXX(desc="REPLAYGAIN_TRACK_GAIN", text=["-5.00 dB"]))
        audio.save()
        original = output.read_bytes()

        source = str(output) if in_place else "tests/test.mp3"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "ffmpeg_normalize",
                source,
                "-o",
                str(output),
                "-c:a",
                "libmp3lame",
                "-f",
                "--dry-run",
            ],
            check=True,
        )

        assert output.read_bytes() == original

    def test_replaygain_tags_stripped_after_normalization(self, tmp_path):
        """Test that ReplayGain tags are stripped after normalization."""
        import shutil

        from mutagen.id3 import ID3, TXXX
        from mutagen.mp3 import MP3

        temp_input = tmp_path / "test_with_replaygain.mp3"
        temp_output = tmp_path / "normalized_output.mp3"

        try:
            # Create a temporary copy of test.mp3 with ReplayGain tags
            shutil.copy("tests/test.mp3", temp_input)

            # Add ReplayGain tags to the input file
            mp3 = MP3(str(temp_input), ID3=ID3)
            if not mp3.tags:
                mp3.add_tags()
            assert mp3.tags is not None
            mp3.tags.add(TXXX(desc="REPLAYGAIN_TRACK_GAIN", text=["-5.00 dB"]))
            mp3.tags.add(TXXX(desc="REPLAYGAIN_TRACK_PEAK", text=["0.950000"]))
            mp3.save()

            # Verify tags were added
            mp3_check = MP3(str(temp_input), ID3=ID3)
            assert mp3_check.tags is not None
            assert "TXXX:REPLAYGAIN_TRACK_GAIN" in mp3_check.tags
            assert "TXXX:REPLAYGAIN_TRACK_PEAK" in mp3_check.tags

            # Normalize the file
            ffmpeg_normalize_call(
                [str(temp_input), "-o", str(temp_output), "-c:a", "libmp3lame"]
            )

            # Check that output file exists
            assert temp_output.exists()

            # Check that ReplayGain tags were stripped from the output
            mp3_output = MP3(str(temp_output), ID3=ID3)
            if mp3_output.tags:
                assert "TXXX:REPLAYGAIN_TRACK_GAIN" not in mp3_output.tags, (
                    "REPLAYGAIN_TRACK_GAIN tag should be stripped"
                )
                assert "TXXX:REPLAYGAIN_TRACK_PEAK" not in mp3_output.tags, (
                    "REPLAYGAIN_TRACK_PEAK tag should be stripped"
                )
        finally:
            # Clean up temp files even if test fails
            if temp_input.exists():
                temp_input.unlink()
            if temp_output.exists():
                temp_output.unlink()

    def test_replaygain_tags_stripped_m4a(self, tmp_path):
        """Test that ReplayGain tags are stripped from M4A files after normalization."""
        import shutil

        from mutagen.mp4 import MP4

        temp_input = tmp_path / "test_with_replaygain.m4a"
        temp_output = tmp_path / "normalized_output.m4a"

        try:
            # Create a temporary copy of test.m4a with ReplayGain tags
            shutil.copy("tests/test.m4a", temp_input)

            # Add ReplayGain tags to the input file
            mp4 = MP4(str(temp_input))
            if not mp4.tags:
                mp4.add_tags()
            assert mp4.tags is not None
            mp4.tags["----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN"] = [b"-5.00 dB"]
            mp4.tags["----:com.apple.iTunes:REPLAYGAIN_TRACK_PEAK"] = [b"0.950000"]
            mp4.save()

            # Verify tags were added
            mp4_check = MP4(str(temp_input))
            assert mp4_check.tags is not None
            assert "----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN" in mp4_check.tags
            assert "----:com.apple.iTunes:REPLAYGAIN_TRACK_PEAK" in mp4_check.tags

            # Normalize the file
            ffmpeg_normalize_call(
                [str(temp_input), "-o", str(temp_output), "-c:a", "aac"]
            )

            # Check that output file exists
            assert temp_output.exists()

            # Check that ReplayGain tags were stripped from the output
            mp4_output = MP4(str(temp_output))
            if mp4_output.tags:
                assert (
                    "----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN" not in mp4_output.tags
                ), "REPLAYGAIN_TRACK_GAIN tag should be stripped"
                assert (
                    "----:com.apple.iTunes:REPLAYGAIN_TRACK_PEAK" not in mp4_output.tags
                ), "REPLAYGAIN_TRACK_PEAK tag should be stripped"
        finally:
            # Clean up temp files even if test fails
            if temp_input.exists():
                temp_input.unlink()
            if temp_output.exists():
                temp_output.unlink()

    @pytest.mark.parametrize("extension", ["ogg", "oga"])
    def test_replaygain_tags_stripped_ogg(self, tmp_path, extension):
        """Test that ReplayGain tags are stripped from OGG files after normalization."""
        import shutil

        from mutagen.oggvorbis import OggVorbis

        temp_input = tmp_path / f"test_with_replaygain.{extension}"
        temp_output = tmp_path / f"normalized_output.{extension}"

        encoder = "libvorbis" if _has_encoder("libvorbis") else "vorbis"
        extra_args = (
            [] if encoder == "libvorbis" else ["-e", "-strict experimental -ac 2"]
        )

        try:
            # Create a temporary copy of test.ogg with ReplayGain tags
            shutil.copy("tests/test.ogg", temp_input)

            # Add ReplayGain tags to the input file
            ogg = OggVorbis(str(temp_input))
            ogg["REPLAYGAIN_TRACK_GAIN"] = ["-5.00 dB"]
            ogg["REPLAYGAIN_TRACK_PEAK"] = ["0.950000"]
            ogg.save()

            # Verify tags were added
            ogg_check = OggVorbis(str(temp_input))
            assert "REPLAYGAIN_TRACK_GAIN" in ogg_check
            assert "REPLAYGAIN_TRACK_PEAK" in ogg_check

            # Normalize the file
            ffmpeg_normalize_call(
                [str(temp_input), "-o", str(temp_output), "-c:a", encoder] + extra_args
            )

            # Check that output file exists
            assert temp_output.exists()

            # Check that ReplayGain tags were stripped from the output
            ogg_output = OggVorbis(str(temp_output))
            # OGG stores tags in lowercase
            assert "replaygain_track_gain" not in ogg_output, (
                "replaygain_track_gain tag should be stripped"
            )
            assert "replaygain_track_peak" not in ogg_output, (
                "replaygain_track_peak tag should be stripped"
            )
        finally:
            # Clean up temp files even if test fails
            if temp_input.exists():
                temp_input.unlink()
            if temp_output.exists():
                temp_output.unlink()

    def test_replaygain_tags_stripped_opus(self, tmp_path):
        """Test that R128 tags are stripped from OPUS files after normalization."""
        import shutil

        from mutagen.oggopus import OggOpus

        temp_input = tmp_path / "test_with_r128.opus"
        temp_output = tmp_path / "normalized_output.opus"

        try:
            # Create a temporary copy of test.opus with R128 tags
            shutil.copy("tests/test.opus", temp_input)

            # Add R128 tags to the input file (Opus uses R128 instead of REPLAYGAIN)
            opus = OggOpus(str(temp_input))
            opus["R128_TRACK_GAIN"] = ["-1280"]  # -5.00 dB * 256
            opus.save()

            # Verify tags were added
            opus_check = OggOpus(str(temp_input))
            assert "R128_TRACK_GAIN" in opus_check

            # Normalize the file
            ffmpeg_normalize_call(
                [str(temp_input), "-o", str(temp_output), "-c:a", "libopus"]
            )

            # Check that output file exists
            assert temp_output.exists()

            # Check that R128 tags were stripped from the output
            opus_output = OggOpus(str(temp_output))
            # OPUS stores tags in lowercase
            assert "r128_track_gain" not in opus_output, (
                "r128_track_gain tag should be stripped"
            )
        finally:
            # Clean up temp files even if test fails
            if temp_input.exists():
                temp_input.unlink()
            if temp_output.exists():
                temp_output.unlink()

    @pytest.mark.parametrize("codec", ["libopus", "flac"])
    def test_replaygain_tags_stripped_other_codecs_in_ogg(self, tmp_path, codec):
        """Test that tags are stripped from .ogg files that don't hold Vorbis."""
        from mutagen.oggflac import OggFLAC
        from mutagen.oggopus import OggOpus

        if not _has_encoder(codec):
            pytest.skip(f"{codec} encoder not available")

        track = tmp_path / "tagged.ogg"
        output = tmp_path / "normalized.ogg"
        shutil.copy("tests/test.opus", track)
        opus = OggOpus(str(track))
        opus["TITLE"] = ["Keep me"]
        opus["R128_TRACK_GAIN"] = ["-1280"]
        opus["REPLAYGAIN_TRACK_GAIN"] = ["-10.00 dB"]
        opus.save()

        ffmpeg_normalize_call([str(track), "-o", str(output), "-c:a", codec])

        tags = (OggOpus if codec == "libopus" else OggFLAC)(str(output))
        assert "R128_TRACK_GAIN" not in tags
        assert "REPLAYGAIN_TRACK_GAIN" not in tags
        assert tags["TITLE"] == ["Keep me"]

    @pytest.mark.parametrize("ext, codec", [("flac", "flac"), ("mp3", "libmp3lame")])
    @pytest.mark.parametrize("threshold", ["0", "99"])
    def test_lowercase_replaygain_tags_stripped(self, tmp_path, ext, codec, threshold):
        """Test that lowercase tags are stripped, also from a skipped file."""
        import mutagen

        track = tmp_path / f"tagged.{ext}"
        output = tmp_path / f"normalized.{ext}"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=3"]
            + ["-metadata", "title=Keep me"]
            + ["-metadata", "replaygain_track_gain=+10.00 dB", str(track)],
            check=True,
        )
        assert "replaygain" in mutagen.File(track).pprint().lower()

        ffmpeg_normalize_call(
            [str(track), "-o", str(output), "-c:a", codec, "--threshold", threshold]
        )

        tags = mutagen.File(output).pprint()
        assert "replaygain" not in tags.lower()
        assert "Keep me" in tags


def test_ffmpeg_env():
    """Verify that ffmpeg_env context manager sets environment correctly."""
    from ffmpeg_normalize._cmd_utils import CommandRunner, _get_ffmpeg_env, ffmpeg_env

    original_env = _get_ffmpeg_env()
    assert original_env is None

    test_env = os.environ.copy()
    test_env.update({"TEST_FFMPEG_ENV_VAR": "12345"})

    with ffmpeg_env(test_env):
        env_in_context = _get_ffmpeg_env()
        assert env_in_context == test_env
        # Check that commandrunner uses the env
        cmd = CommandRunner().run_command(
            [sys.executable, "-c", "import os; print(os.getenv('TEST_FFMPEG_ENV_VAR'))"]
        )
        assert cmd.get_output().strip() == "12345"

    # After context, environment should be reset
    env_after = _get_ffmpeg_env()
    assert env_after is None


def test_ffmpeg_popen_kwargs_hide_console_on_windows(monkeypatch):
    """Verify that ffmpeg subprocesses do not open consoles on Windows."""
    from ffmpeg_normalize import _cmd_utils

    monkeypatch.setattr(_cmd_utils.sys, "platform", "win32")
    monkeypatch.setattr(
        _cmd_utils.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False
    )

    assert _cmd_utils._get_ffmpeg_popen_kwargs()["creationflags"] == 0x08000000


def test_ffmpeg_popen_kwargs_are_empty_off_windows(monkeypatch):
    """Verify that non-Windows subprocess options remain unchanged."""
    from ffmpeg_normalize import _cmd_utils

    monkeypatch.setattr(_cmd_utils.sys, "platform", "linux")

    assert "creationflags" not in _cmd_utils._get_ffmpeg_popen_kwargs()
