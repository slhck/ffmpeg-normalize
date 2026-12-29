from __future__ import annotations

import json
import logging
import math
import os
import re
from typing import TYPE_CHECKING, Iterator, Literal, TypedDict, cast

from ._cmd_utils import (
    CommandRunner,
    dict_to_filter_opts,
    get_encoder_sample_formats,
)
from ._errors import FFmpegNormalizeError
from ._jobs import add_file_name

if TYPE_CHECKING:
    from ._ffmpeg_normalize import FFmpegNormalize
    from ._media_file import MediaFile

_logger = logging.getLogger(__name__)
_logger.addFilter(add_file_name)

_loudnorm_pattern = re.compile(r"\[Parsed_loudnorm_(\d+)")

# Maps ffmpeg sample formats to (bit size, is_float). Planar variants share the
# same characteristics as their packed counterparts.
_SAMPLE_FMT_INFO: dict[str, tuple[int, bool]] = {
    "u8": (8, False),
    "u8p": (8, False),
    "s16": (16, False),
    "s16p": (16, False),
    "s32": (32, False),
    "s32p": (32, False),
    "s64": (64, False),
    "s64p": (64, False),
    "flt": (32, True),
    "fltp": (32, True),
    "dbl": (64, True),
    "dblp": (64, True),
}


class EbuLoudnessStatistics(TypedDict):
    input_i: float
    input_tp: float
    input_lra: float
    input_thresh: float
    output_i: float
    output_tp: float
    output_lra: float
    output_thresh: float
    target_offset: float
    normalization_type: str


class LoudnessStatistics(TypedDict):
    ebu_pass1: EbuLoudnessStatistics | None
    ebu_pass2: EbuLoudnessStatistics | None
    mean: float | None
    max: float | None


class VerificationResult(TypedDict):
    output_stream_id: int
    output_level: float | None
    output_peak: float | None
    expected_level: float | None
    peak_limit: float
    loudness_tolerance: float
    peak_tolerance: float
    passed: bool
    errors: list[str]


class _OptionalVerification(TypedDict, total=False):
    verification: VerificationResult


class SummaryRow(_OptionalVerification):
    input_file: str
    output_file: str
    stream_id: int
    status: str
    input_level: float | None
    output_level: float | None
    output_peak: float | None
    gain: float | None
    output_source: str


class _OptionalStatisticsMetadata(_OptionalVerification, total=False):
    error: str


class LoudnessStatisticsWithMetadata(LoudnessStatistics, _OptionalStatisticsMetadata):
    input_file: str
    output_file: str
    stream_id: int
    status: str


class MediaStream:
    def __init__(
        self,
        ffmpeg_normalize: FFmpegNormalize,
        media_file: MediaFile,
        stream_type: Literal["audio", "video", "subtitle"],
        stream_id: int,
    ):
        """
        Create a MediaStream object.

        Args:
            ffmpeg_normalize (FFmpegNormalize): The FFmpegNormalize object.
            media_file (MediaFile): The MediaFile object.
            stream_type (Literal["audio", "video", "subtitle"]): The type of the stream.
            stream_id (int): The stream ID.
        """
        self.ffmpeg_normalize = ffmpeg_normalize
        self.media_file = media_file
        self.stream_type = stream_type
        self.stream_id = stream_id
        _logger.debug(
            f"Created MediaStream for {self.media_file.input_file}, {self.stream_type} stream {self.stream_id}"
        )

    def __repr__(self) -> str:
        return (
            f"<{os.path.basename(self.media_file.input_file)}, "
            f"{self.stream_type} stream {self.stream_id}>"
        )


class VideoStream(MediaStream):
    def __init__(
        self,
        ffmpeg_normalize: FFmpegNormalize,
        media_file: MediaFile,
        stream_id: int,
        attached_pic: bool = False,
    ):
        super().__init__(ffmpeg_normalize, media_file, "video", stream_id)
        # Cover art rather than a video track
        self.attached_pic = attached_pic


class SubtitleStream(MediaStream):
    def __init__(
        self, ffmpeg_normalize: FFmpegNormalize, media_file: MediaFile, stream_id: int
    ):
        super().__init__(ffmpeg_normalize, media_file, "subtitle", stream_id)


class AudioStream(MediaStream):
    def __init__(
        self,
        ffmpeg_normalize: FFmpegNormalize,
        media_file: MediaFile,
        stream_id: int,
        sample_rate: int | None,
        bit_depth: int | None,
        duration: float | None,
        is_default: bool = False,
        is_float: bool = False,
    ):
        """
        Create an AudioStream object.

        Args:
            ffmpeg_normalize (FFmpegNormalize): The FFmpegNormalize object.
            media_file (MediaFile): The MediaFile object.
            stream_id (int): The stream ID.
            sample_rate (int): sample rate in Hz
            bit_depth (int): bit depth in bits
            duration (float): duration in seconds
            is_default (bool): Whether this stream has the default disposition flag
            is_float (bool): Whether the stream uses a floating-point sample format
        """
        super().__init__(ffmpeg_normalize, media_file, "audio", stream_id)

        self.loudness_statistics: LoudnessStatistics = {
            "ebu_pass1": None,
            "ebu_pass2": None,
            "mean": None,
            "max": None,
        }

        # Gain in dB applied by the second pass volume filter (peak/RMS), or 0
        # when normalization is skipped for this stream (e.g. with lower_only).
        # Stays None for EBU, where the gain is derived from the second pass stats.
        self.applied_gain: float | None = None
        self.verification_target_level: float | None = None
        # loudness range target used for this stream in the second pass
        self.loudness_range_target: float | None = None
        self.verification: VerificationResult | None = None

        self.sample_rate = sample_rate
        self.bit_depth = bit_depth

        self.duration = duration
        self.is_default = is_default
        self.is_float = is_float

    @staticmethod
    def _constrain(
        number: float, min_range: float, max_range: float, name: str | None = None
    ) -> float:
        """
        Constrain a number between two values.

        Args:
            number (float): The number to constrain.
            min_range (float): The minimum value.
            max_range (float): The maximum value.
            name (str): The name of the number (for logging).

        Returns:
            float: The constrained number.

        Raises:
            ValueError: If min_range is greater than max_range.
        """
        if min_range > max_range:
            raise ValueError("min must be smaller than max")
        result = max(min(number, max_range), min_range)
        if result != number and name is not None:
            _logger.warning(
                f"Constraining {name} to range of [{min_range}, {max_range}]: {number} -> {result}"
            )
        return result

    def get_stats(self) -> LoudnessStatisticsWithMetadata:
        """
        Return loudness statistics for the stream.

        Returns:
            dict: A dictionary containing the loudness statistics.
        """
        stats: LoudnessStatisticsWithMetadata = {
            "input_file": self.media_file.input_file,
            "output_file": self.media_file.output_file,
            "stream_id": self.stream_id,
            "ebu_pass1": self.loudness_statistics["ebu_pass1"],
            "ebu_pass2": self.loudness_statistics["ebu_pass2"],
            "mean": self.loudness_statistics["mean"],
            "max": self.loudness_statistics["max"],
            "status": self.media_file.status,
        }
        if self.verification is not None:
            stats["verification"] = self.verification
        # Only present when the file failed to process, per the per-file outcome
        # reporting (status is "error").
        if self.media_file.error is not None:
            stats["error"] = self.media_file.error
        return stats

    def get_summary(self) -> SummaryRow:
        """
        Return the before/after levels and the applied gain for the stream.

        For EBU, the input level and true peak come from the first pass (or the
        second pass in dynamic mode), and the output level, output true peak and
        gain come from the second pass. For RMS and peak, the input level is the
        measured RMS or peak level, and the output values are computed from the
        applied gain. Values that are not available are None. The output_source
        field labels these values; verification, when present, contains separate
        measurements of the encoded output and the check results.

        With linear=True, EBU normalization also calculates output levels from the
        measured input and the applied gain.

        Returns:
            dict: A dictionary with the summary values.
        """
        normalization_type = self.ffmpeg_normalize.normalization_type
        status = self.media_file.status

        input_level: float | None = None
        input_peak: float | None = None
        output_level: float | None = None
        output_peak: float | None = None
        gain: float | None = None

        if normalization_type == "ebu":
            pass1 = self.loudness_statistics["ebu_pass1"]
            pass2 = self.loudness_statistics["ebu_pass2"]
            input_stats = pass1 if pass1 is not None else pass2
            if input_stats is not None:
                input_level = float(input_stats["input_i"])
                input_peak = float(input_stats["input_tp"])
            if pass2 is not None:
                output_level = float(pass2["output_i"])
                output_peak = float(pass2["output_tp"])
                # Input and output of the same pass, as the first pass input
                # measurement can differ slightly from the second pass one
                gain = output_level - float(pass2["input_i"])
        else:
            measured = (
                self.loudness_statistics["mean"]
                if normalization_type == "rms"
                else self.loudness_statistics["max"]
            )
            if measured is not None:
                input_level = float(measured)
            if self.loudness_statistics["max"] is not None:
                input_peak = float(self.loudness_statistics["max"])

        applied_gain = 0.0 if status == "skipped" else self.applied_gain
        if (
            status != "error"
            and output_level is None
            and applied_gain is not None
            and input_level is not None
        ):
            gain = applied_gain

            def add_gain(value: float) -> float:
                # We store loudnorm's -inf as -99. Peaks below -99 dBTP
                # are real measurements and still need the gain adjustment.
                if normalization_type == "ebu" and value == -99:
                    return value
                return value + applied_gain

            output_level = add_gain(input_level)
            if input_peak is not None:
                output_peak = add_gain(input_peak)

        if status == "error":
            output_level = output_peak = gain = None

        source = "unavailable"
        if output_level is not None:
            source = (
                "input"
                if status == "skipped"
                else (
                    "filter"
                    if normalization_type == "ebu"
                    and self.loudness_statistics["ebu_pass2"] is not None
                    else "calculated"
                )
            )
        summary: SummaryRow = {
            "input_file": self.media_file.input_file,
            "output_file": self.media_file.output_file,
            "stream_id": self.stream_id,
            "status": status,
            "input_level": input_level,
            "output_level": output_level,
            "output_peak": output_peak,
            "gain": gain,
            "output_source": source,
        }
        if self.verification is not None:
            summary["verification"] = self.verification
        return summary

    def set_second_pass_stats(self, stats: EbuLoudnessStatistics) -> None:
        """
        Set the EBU loudness statistics for the second pass.

        Args:
            stats (dict): The EBU loudness statistics.
        """
        _logger.debug(
            f"Setting second pass stats for stream {self.stream_id} from {stats}"
        )
        self.loudness_statistics["ebu_pass2"] = stats

    def get_pcm_codec(self) -> str:
        """
        Get the PCM codec string for the stream.

        Returns:
            str: The PCM codec string.
        """
        # AIFF only takes big-endian PCM (apart from 16-bit)
        output_format = self.media_file.ffmpeg_normalize.output_format
        big_endian = output_format == "aiff" or (
            output_format is None
            and self.media_file.output_ext.lower() in ("aif", "aiff", "aifc")
        )
        endian = "be" if big_endian else "le"

        if not self.bit_depth:
            return f"pcm_s16{endian}"
        elif self.is_float and self.bit_depth in [32, 64]:
            # keep float sources in float, so gain above 0 dBFS does not clip
            return f"pcm_f{self.bit_depth}{endian}"
        elif self.bit_depth <= 8:
            # unsigned, since WAV and Matroska cannot hold signed 8-bit PCM
            return "pcm_u8"
        elif self.bit_depth in [16, 24, 32, 64]:
            return f"pcm_s{self.bit_depth}{endian}"
        else:
            _logger.warning(
                f"{self.media_file.input_file}: Unsupported bit depth {self.bit_depth}, falling back to pcm_s16{endian}"
            )
            return f"pcm_s16{endian}"

    def get_output_sample_fmt(self, codec: str | None) -> str | None:
        """
        Choose an output sample format for the given encoder that preserves the
        detected input bit depth as closely as possible.

        Used by the ``keep_bit_depth`` option (enabled by default) so that
        encoders such as FLAC, which would otherwise pick their own default
        sample format, retain the input bit depth. Only integer formats are
        considered, and floating-point sources are left to the encoder, since
        keeping bit depth is only meaningful for integer PCM sources.

        Note that ffmpeg has no 24-bit sample format; 24-bit audio is carried in
        the 32-bit ``s32`` format, and the encoder stores it accordingly.

        Args:
            codec: The output audio codec name, or None for the PCM default.

        Returns:
            str | None: The chosen sample format, or None if none should be set
                (unknown bit depth, floating-point source, no explicit codec, no
                encoder info, or an encoder without integer sample formats). In
                all of these cases the encoder default is used.
        """
        if not self.bit_depth:
            _logger.debug(
                f"{self.media_file.input_file}: Could not determine input bit depth "
                f"for stream {self.stream_id}; leaving the sample format to the encoder."
            )
            return None

        if self.is_float:
            # Pinning an integer sample format would silently convert a
            # floating-point source to integer, so leave it to the encoder.
            _logger.debug(
                f"{self.media_file.input_file}: Stream {self.stream_id} is "
                "floating-point; leaving the sample format to the encoder."
            )
            return None

        if codec is None:
            # The PCM default path already derives the bit depth from the input
            # via get_pcm_codec(), so there is nothing to set here.
            _logger.debug(
                "keep_bit_depth has no effect for the default PCM output; the "
                "input bit depth is already preserved."
            )
            return None

        supported = get_encoder_sample_formats(codec)
        if not supported:
            _logger.debug(
                f"Could not determine supported sample formats for codec '{codec}'; "
                "not setting an explicit sample format."
            )
            return None

        # Only consider integer formats, since keeping bit depth is meaningful
        # for integer PCM sources (e.g. FLAC, ALAC).
        int_formats = [
            fmt
            for fmt in supported
            if fmt in _SAMPLE_FMT_INFO and not _SAMPLE_FMT_INFO[fmt][1]
        ]
        if not int_formats:
            _logger.debug(
                f"Encoder '{codec}' supports no integer sample formats; "
                "leaving the sample format to the encoder."
            )
            return None

        # Prefer the smallest integer format that holds at least the input bit
        # depth; fall back to the largest available if none is big enough.
        candidates = sorted(int_formats, key=lambda fmt: _SAMPLE_FMT_INFO[fmt][0])
        for fmt in candidates:
            if _SAMPLE_FMT_INFO[fmt][0] >= self.bit_depth:
                return fmt
        return candidates[-1]

    def _get_filter_str_with_pre_filter(self, current_filter: str) -> str:
        """
        Get a filter string for current_filter, with the pre-filter
        added before. Applies the input label before.

        If a target channel count is set via ``audio_channels``, a channel
        layout conversion is inserted before the analysis/normalization
        filter so that measurements reflect the downmixed signal.

        Args:
            current_filter (str): The current filter.

        Returns:
            str: The filter string.
        """
        input_label = f"[0:{self.stream_id}]"
        filter_chain = []
        if self.media_file.ffmpeg_normalize.pre_filter:
            filter_chain.append(self.media_file.ffmpeg_normalize.pre_filter)
        channel_conversion = self._get_channel_conversion_filter()
        if channel_conversion:
            filter_chain.append(channel_conversion)
        filter_chain.append(current_filter)
        filter_str = input_label + ",".join(filter_chain)
        return filter_str

    def _get_channel_conversion_filter(self) -> str | None:
        """
        Return an ``aformat`` filter string that downmixes/upmixes to the
        requested channel count, or None if no conversion is configured.

        The ``Nc`` channel-layout notation matches ffmpeg's default layout
        selection for ``-ac N``, so the analysis pass measures the same
        signal that the output will contain.

        A float planar sample format is requested so the downmix is not
        attenuated to fit an integer range. This is what the analysis
        measurement should reflect, since the volume gain is applied in
        the filter graph (where samples are also float) before being
        written to the output codec.
        """
        audio_channels = self.media_file.ffmpeg_normalize.audio_channels
        if not audio_channels:
            return None
        return f"aformat=sample_fmts=fltp:channel_layouts={audio_channels}c"

    def parse_astats(self) -> Iterator[float]:
        """
        Use ffmpeg with astats filter to get the mean (RMS) and max (peak) volume of the input file.

        Yields:
            float: The progress of the command.
        """
        _logger.info(f"Running first pass astats filter for stream {self.stream_id}")

        filter_str = self._get_filter_str_with_pre_filter(
            "astats=measure_overall=Peak_level+RMS_level:measure_perchannel=0"
        )

        cmd = [
            self.media_file.ffmpeg_normalize.ffmpeg_exe,
            "-hide_banner",
            "-y",
        ]

        # Add extra input options if specified
        if self.media_file.ffmpeg_normalize.extra_input_options:
            cmd.extend(self.media_file.ffmpeg_normalize.extra_input_options)

        cmd.extend(
            [
                "-i",
                self.media_file.input_file,
                "-filter_complex",
                filter_str,
                "-vn",
                "-sn",
                "-f",
                "null",
                os.devnull,
            ]
        )

        cmd_runner = CommandRunner()
        yield from cmd_runner.run_ffmpeg_command(cmd)
        output = cmd_runner.get_output()

        _logger.debug(
            f"astats command output: {CommandRunner.prune_ffmpeg_progress_from_output(output)}"
        )

        mean_volume_matches = re.findall(r"RMS level dB: ([\-\d\.]+)", output)
        if mean_volume_matches:
            if mean_volume_matches[0] == "-":
                self.loudness_statistics["mean"] = float("-inf")
            else:
                self.loudness_statistics["mean"] = float(mean_volume_matches[0])
        else:
            raise FFmpegNormalizeError(
                f"Could not get mean volume for {self.media_file.input_file}"
            )

        max_volume_matches = re.findall(r"Peak level dB: ([\-\d\.]+)", output)
        if max_volume_matches:
            if max_volume_matches[0] == "-":
                self.loudness_statistics["max"] = float("-inf")
            else:
                self.loudness_statistics["max"] = float(max_volume_matches[0])
        else:
            raise FFmpegNormalizeError(
                f"Could not get max volume for {self.media_file.input_file}"
            )

    def parse_loudnorm_stats(self) -> Iterator[float]:
        """
        Run a first pass loudnorm filter to get measured data.

        Yields:
            float: The progress of the command.
        """
        _logger.info(f"Running first pass loudnorm filter for stream {self.stream_id}")

        opts = {
            "i": self.media_file.ffmpeg_normalize.target_level,
            "lra": self.media_file.ffmpeg_normalize.loudness_range_target,
            "tp": self.media_file.ffmpeg_normalize.true_peak,
            "offset": self.media_file.ffmpeg_normalize.offset,
            "print_format": "json",
        }

        if self.media_file.ffmpeg_normalize.dual_mono:
            opts["dual_mono"] = "true"

        filter_str = self._get_filter_str_with_pre_filter(
            "loudnorm=" + dict_to_filter_opts(opts)
        )

        cmd = [
            self.media_file.ffmpeg_normalize.ffmpeg_exe,
            "-hide_banner",
            "-y",
        ]

        # Add extra input options if specified
        if self.media_file.ffmpeg_normalize.extra_input_options:
            cmd.extend(self.media_file.ffmpeg_normalize.extra_input_options)

        cmd.extend(
            [
                "-i",
                self.media_file.input_file,
                "-map",
                f"0:{self.stream_id}",
                "-filter_complex",
                filter_str,
                "-vn",
                "-sn",
                "-f",
                "null",
                os.devnull,
            ]
        )

        cmd_runner = CommandRunner()
        yield from cmd_runner.run_ffmpeg_command(cmd)
        output = cmd_runner.get_output()

        _logger.debug(
            f"Loudnorm first pass command output: {CommandRunner.prune_ffmpeg_progress_from_output(output)}"
        )

        # only one stream
        self.loudness_statistics["ebu_pass1"] = next(
            iter(AudioStream.prune_and_parse_loudnorm_output(output).values())
        )

    @staticmethod
    def prune_and_parse_loudnorm_output(
        output: str,
    ) -> dict[int, EbuLoudnessStatistics]:
        """
        Prune ffmpeg progress lines from output and parse the loudnorm filter output.
        There may be multiple outputs if multiple streams were processed.

        Args:
            output (str): The output from ffmpeg.

        Returns:
            dict[int, EbuLoudnessStatistics]: The EBU loudness statistics.
        """
        _logger.debug("Parsing loudnorm stats from output")
        pruned_output = CommandRunner.prune_ffmpeg_progress_from_output(output)
        output_lines = [line.strip() for line in pruned_output.split("\n")]
        return AudioStream._parse_loudnorm_output(output_lines)

    @staticmethod
    def _parse_loudnorm_output(
        output_lines: list[str],
    ) -> dict[int, EbuLoudnessStatistics]:
        """
        Parse the output of a loudnorm filter to get the EBU loudness statistics.

        Args:
            output_lines (list[str]): The output lines of the loudnorm filter.

        Raises:
            FFmpegNormalizeError: When the output could not be parsed.

        Returns:
            dict[int, EbuLoudnessStatistics]: stream index and the EBU loudness statistics, if found.
        """
        result = dict[int, EbuLoudnessStatistics]()
        stream_index = -1
        loudnorm_start = 0
        for index, line in enumerate(output_lines):
            if stream_index < 0:
                if m := _loudnorm_pattern.match(line):
                    loudnorm_start = index + 1
                    stream_index = int(m.group(1))
            else:
                if line.startswith("}"):
                    loudnorm_end = index + 1
                    loudnorm_data = "\n".join(output_lines[loudnorm_start:loudnorm_end])

                    try:
                        loudnorm_stats = json.loads(loudnorm_data)

                        _logger.debug(
                            f"Loudnorm stats for stream {stream_index} parsed: {loudnorm_data}"
                        )

                        for key in [
                            "input_i",
                            "input_tp",
                            "input_lra",
                            "input_thresh",
                            "output_i",
                            "output_tp",
                            "output_lra",
                            "output_thresh",
                            "target_offset",
                            "normalization_type",
                        ]:
                            if key not in loudnorm_stats:
                                continue
                            if key == "normalization_type":
                                loudnorm_stats[key] = loudnorm_stats[key].lower()
                            # handle infinite values
                            elif float(loudnorm_stats[key]) == -float("inf"):
                                loudnorm_stats[key] = -99
                            elif float(loudnorm_stats[key]) == float("inf"):
                                loudnorm_stats[key] = 0
                            else:
                                # convert to floats
                                loudnorm_stats[key] = float(loudnorm_stats[key])

                        result[stream_index] = cast(
                            EbuLoudnessStatistics, loudnorm_stats
                        )
                        stream_index = -1
                    except Exception as e:
                        raise FFmpegNormalizeError(
                            f"Could not parse loudnorm stats; wrong JSON format in string: {e}"
                        )
        return result

    def get_safe_target_level(self, stats: EbuLoudnessStatistics) -> float:
        """
        Calculate the highest loudness target for constant gain, leaving
        0.1 dB below the true peak limit.

        Args:
            stats (EbuLoudnessStatistics): Measurements from the first pass.

        Returns:
            float: The target level in LUFS.
        """
        return (
            stats["input_i"] - stats["input_tp"] + self.ffmpeg_normalize.true_peak - 0.1
        )

    def get_true_peak_advice(
        self, stats: EbuLoudnessStatistics, estimated_tp: float
    ) -> str:
        """
        Suggest ways to keep a constant gain when the predicted peak is too high.

        Args:
            stats (EbuLoudnessStatistics): Measurements from the first pass.
            estimated_tp (float): True peak in dBTP after linear normalization.

        Returns:
            str: Advice for this stream, including alternative limits when applicable.
        """
        if self.media_file.batch_reference is not None or stats["input_lra"] == 0:
            # The levels of a single file do not apply to the whole batch, and
            # loudnorm never uses linear mode for a loudness range of zero
            return (
                "To keep the difference between quiet and loud passages, use --linear."
            )
        # Round to the safe side, as loudnorm compares the exact values
        min_tp = math.ceil(estimated_tp * 10 + 0.1) / 10
        max_target = math.floor(self.get_safe_target_level(stats) * 10) / 10
        # the filter does not accept a true peak limit above 0
        raise_tp = (
            f"raise --true-peak (-tp) to at least {min_tp:.1f}, or "
            if min_tp <= 0
            else ""
        )
        return f"To avoid this, {raise_tp}lower the target level (-t) to at most {max_target:.1f}. For constant gain, use --linear."

    def _get_linear_gain_filter(
        self, stats: EbuLoudnessStatistics, batch_reference: float | None
    ) -> str:
        """
        Build a volume filter for the requested EBU target or a lower safe level.

        Use volume because loudnorm can switch to dynamic mode even when
        peaks are within the limit, for example on a steady tone.

        Args:
            stats (EbuLoudnessStatistics): Measurements from the first pass.
            batch_reference (float | None): Reference loudness for batch mode,
                which already accounts for the true peak limit.

        Returns:
            str: ffmpeg volume filter string
        """
        requested_level = self.ffmpeg_normalize.target_level
        if batch_reference is not None:
            # the same gain for all files
            gain = requested_level - batch_reference
        else:
            target_level = min(requested_level, self.get_safe_target_level(stats))
            gain = target_level - stats["input_i"]
            if target_level < requested_level:
                _logger.warning(
                    f"{self.media_file.input_file}: --linear set a target of {target_level:.2f} LUFS, "
                    f"{requested_level - target_level:.2f} LU below the requested {requested_level:.2f} LUFS. "
                    f"This keeps the estimated true peak below {self.ffmpeg_normalize.true_peak} dBTP."
                )

        self.applied_gain = gain
        # -99 stands for unmeasurable loudness
        self.verification_target_level = (
            stats["input_i"] + gain if stats["input_i"] > -99 else stats["input_i"]
        )
        _logger.info(
            f"Applying {gain:.2f} dB to stream {self.stream_id}. Estimated loudness: "
            f"{self.verification_target_level:.2f} LUFS."
        )
        return f"volume={gain}dB"

    def get_second_pass_opts_ebu(self, batch_reference: float | None = None) -> str:
        """
        Return second pass loudnorm filter options string for ffmpeg. Use volume for
        constant gain with linear=True.

        Args:
            batch_reference (float | None, optional): Reference loudness for batch mode.
                When provided, the target level is adjusted to preserve relative loudness.
                Defaults to None.
        """

        # In dynamic mode, we can do everything in one pass, and we do not have first pass stats
        if self.media_file.ffmpeg_normalize.dynamic:
            if not (
                self.ffmpeg_normalize.sample_rate or self.ffmpeg_normalize.match_source
            ):
                _logger.warning(
                    "In dynamic mode, the sample rate will automatically be set to 192 kHz by the loudnorm filter. "
                    "Specify -ar/--sample-rate to override it."
                )

            opts = {
                "i": self.media_file.ffmpeg_normalize.target_level,
                "lra": self.media_file.ffmpeg_normalize.loudness_range_target,
                "tp": self.media_file.ffmpeg_normalize.true_peak,
                "offset": self.media_file.ffmpeg_normalize.offset,
                "linear": "false",
                "print_format": "json",
            }

            if self.media_file.ffmpeg_normalize.dual_mono:
                opts["dual_mono"] = "true"

            self.verification_target_level = float(opts["i"])
            return "loudnorm=" + dict_to_filter_opts(opts)

        if not self.loudness_statistics["ebu_pass1"]:
            raise FFmpegNormalizeError(
                "First pass not run, you must call parse_loudnorm_stats first"
            )

        if self.ffmpeg_normalize.linear:
            return self._get_linear_gain_filter(
                self.loudness_statistics["ebu_pass1"], batch_reference
            )

        if float(self.loudness_statistics["ebu_pass1"]["input_i"]) > 0:
            _logger.warning(
                f"{self.media_file.input_file}: Input file had measured input loudness greater than zero "
                f"({self.loudness_statistics['ebu_pass1']['input_i']}), capping at 0"
            )
            self.loudness_statistics["ebu_pass1"]["input_i"] = 0

        will_use_dynamic_mode: bool = self.media_file.ffmpeg_normalize.dynamic
        # ReplayGain discards the audio of this pass, so its mode does not matter
        warn_about_fallback = not self.ffmpeg_normalize.replaygain

        # per stream, so a stream that keeps its own range does not change the
        # target for the streams and files processed after it
        loudness_range_target = self.media_file.ffmpeg_normalize.loudness_range_target

        if self.media_file.ffmpeg_normalize.keep_loudness_range_target:
            _logger.debug(
                "Keeping target loudness range in second pass loudnorm filter"
            )
            input_lra = self.loudness_statistics["ebu_pass1"]["input_lra"]
            if input_lra < 1 or input_lra > 50:
                _logger.warning(
                    f"{self.media_file.input_file}: Input file had measured loudness range outside of [1,50] "
                    f"({input_lra}), capping to allowed range"
                )

            loudness_range_target = self._constrain(
                self.loudness_statistics["ebu_pass1"]["input_lra"], 1, 50
            )

        if self.media_file.ffmpeg_normalize.keep_lra_above_loudness_range_target:
            if (
                self.loudness_statistics["ebu_pass1"]["input_lra"]
                <= loudness_range_target
            ):
                _logger.debug(
                    "Setting loudness range target in second pass loudnorm filter"
                )
            else:
                loudness_range_target = self._constrain(
                    self.loudness_statistics["ebu_pass1"]["input_lra"], 1, 50
                )
                _logger.debug(
                    "Keeping target loudness range in second pass loudnorm filter"
                )

        if (
            loudness_range_target < self.loudness_statistics["ebu_pass1"]["input_lra"]
            and not will_use_dynamic_mode
            and warn_about_fallback
        ):
            _logger.warning(
                f"{self.media_file.input_file}: Input file had loudness range of {self.loudness_statistics['ebu_pass1']['input_lra']}. "
                f"This is larger than the loudness range target ({loudness_range_target}). "
                "Normalization will revert to dynamic mode. Choose a higher target loudness range if you want linear normalization. "
                "Alternatively, use the --keep-loudness-range-target or --keep-lra-above-loudness-range-target option to keep the target loudness range from "
                "the input. For constant gain, use --linear."
            )
            will_use_dynamic_mode = True

        if will_use_dynamic_mode and not (
            self.ffmpeg_normalize.sample_rate or self.ffmpeg_normalize.match_source
        ):
            _logger.warning(
                "In dynamic mode, the sample rate will automatically be set to 192 kHz by the loudnorm filter. "
                "Specify -ar/--sample-rate to override it."
            )

        target_level = self.ffmpeg_normalize.target_level
        target_offset = self.loudness_statistics["ebu_pass1"]["target_offset"]
        if self.ffmpeg_normalize.auto_lower_loudness_target:
            safe_target = self.get_safe_target_level(
                self.loudness_statistics["ebu_pass1"]
            )
            if safe_target < self.ffmpeg_normalize.target_level:
                target_level = safe_target
                # The first-pass correction belongs to the original target.
                # Reusing it at the lowered target adds unwanted gain when
                # loudnorm falls back to dynamic mode (e.g. for zero LRA).
                target_offset = 0.0
                _logger.warning(
                    f"{self.media_file.input_file}: Using loudness target {target_level:.2f} because --auto-lower-loudness-target given.",
                )

        stats = self.loudness_statistics["ebu_pass1"]

        # Check if the true peak constraint will force dynamic mode.
        # In linear mode, a uniform gain of (target - input_i) is applied.
        # If that would leave the true peak above the TP limit, loudnorm
        # cannot satisfy both constraints linearly and will fall back to
        # dynamic processing.
        if not will_use_dynamic_mode and warn_about_fallback:
            linear_gain = target_level - stats["input_i"]
            estimated_tp = stats["input_tp"] + linear_gain
            if estimated_tp > self.media_file.ffmpeg_normalize.true_peak:
                _logger.warning(
                    f"{self.media_file.input_file}: Linear normalization would result in an estimated true peak of "
                    f"{estimated_tp:.2f} dBTP (input true peak {stats['input_tp']:.2f} dBTP + gain of {linear_gain:.2f} dB), "
                    f"which exceeds the target true peak of {self.media_file.ffmpeg_normalize.true_peak} dBTP. "
                    "The loudnorm filter will likely use dynamic mode instead. "
                    + self.get_true_peak_advice(stats, estimated_tp)
                )

        # Adjust target level for batch mode to preserve relative loudness
        if batch_reference is not None:
            input_i = float(stats["input_i"])
            # Formula: adjusted_target = target_level + (input_i - batch_reference)
            # If track is quieter than average (input_i < batch_ref), offset is negative → quieter target
            # If track is louder than average (input_i > batch_ref), offset is positive → louder target
            adjusted_target = target_level + (input_i - batch_reference)
            _logger.info(
                f"Batch mode: Adjusting target from {target_level:.2f} to {adjusted_target:.2f} LUFS "
                f"(input_i={input_i:.2f}, batch_ref={batch_reference:.2f}, offset={input_i - batch_reference:.2f})"
            )
            # ffmpeg rejects loudnorm targets outside of this range
            target_level = self._constrain(adjusted_target, -70, -5)
            if target_level != adjusted_target and warn_about_fallback:
                _logger.warning(
                    f"{self.media_file.input_file}: Batch mode needs a target of {adjusted_target:.2f} LUFS, "
                    f"but the loudnorm filter only accepts -70 to -5 LUFS. Using {target_level:.2f} LUFS, "
                    "so the loudness relative to the other files will change. "
                    "To apply the same gain to all files, use --linear."
                )

        opts = {
            "i": target_level,
            "lra": loudness_range_target,
            "tp": self.media_file.ffmpeg_normalize.true_peak,
            "offset": self._constrain(target_offset, -99, 99, name="target_offset"),
            "measured_i": self._constrain(stats["input_i"], -99, 0, name="input_i"),
            "measured_lra": self._constrain(
                stats["input_lra"], 0, 99, name="input_lra"
            ),
            "measured_tp": self._constrain(stats["input_tp"], -99, 99, name="input_tp"),
            "measured_thresh": self._constrain(
                stats["input_thresh"], -99, 0, name="input_thresh"
            ),
            "linear": "false" if self.media_file.ffmpeg_normalize.dynamic else "true",
            "print_format": "json",
        }

        if self.media_file.ffmpeg_normalize.dual_mono:
            opts["dual_mono"] = "true"

        self.verification_target_level = target_level
        self.loudness_range_target = loudness_range_target
        return "loudnorm=" + dict_to_filter_opts(opts)

    def get_second_pass_opts_peakrms(self, batch_reference: float | None = None) -> str:
        """
        Set the adjustment gain based on chosen option and mean/max volume,
        return the matching ffmpeg volume filter.

        Args:
            batch_reference (float | None, optional): Reference loudness for batch mode.
                When provided, the target level is adjusted to preserve relative loudness.
                Defaults to None.

        Returns:
            str: ffmpeg volume filter string
        """
        if (
            self.loudness_statistics["max"] is None
            or self.loudness_statistics["mean"] is None
        ):
            raise FFmpegNormalizeError(
                "First pass not run, no mean/max volume to normalize to"
            )

        normalization_type = self.media_file.ffmpeg_normalize.normalization_type
        target_level = self.media_file.ffmpeg_normalize.target_level

        # Adjust target level for batch mode to preserve relative loudness
        if batch_reference is not None:
            if normalization_type == "peak":
                measured_level = float(self.loudness_statistics["max"])
            elif normalization_type == "rms":
                measured_level = float(self.loudness_statistics["mean"])
            else:
                raise FFmpegNormalizeError(
                    "Can only set adjustment for peak and RMS normalization"
                )

            # Formula: adjusted_target = target_level + (measured_level - batch_reference)
            # If track is quieter than average (measured < batch_ref), offset is negative → quieter target
            # If track is louder than average (measured > batch_ref), offset is positive → louder target
            adjusted_target = target_level + (measured_level - batch_reference)
            _logger.info(
                f"Batch mode: Adjusting target from {target_level:.2f} to {adjusted_target:.2f} dB "
                f"(measured={measured_level:.2f}, batch_ref={batch_reference:.2f}, offset={measured_level - batch_reference:.2f})"
            )
            target_level = adjusted_target

        if normalization_type == "peak":
            adjustment = 0 + target_level - self.loudness_statistics["max"]
        elif normalization_type == "rms":
            adjustment = target_level - self.loudness_statistics["mean"]
        else:
            raise FFmpegNormalizeError(
                "Can only set adjustment for peak and RMS normalization"
            )

        # silent input measures as -inf dB, which would give an infinite gain
        # (or NaN in batch mode) and turn the output into NaN samples
        if not math.isfinite(adjustment):
            _logger.warning(
                f"{self.media_file.input_file}: Stream {self.stream_id} is silent, "
                "leaving its volume unchanged"
            )
            self.applied_gain = 0.0
            return "volume=0dB"

        _logger.info(
            f"Adjusting stream {self.stream_id} by {adjustment} dB to reach {target_level}"
        )

        self.applied_gain = float(adjustment)

        clip_amount = self.loudness_statistics["max"] + adjustment
        if clip_amount > 0:
            _logger.warning(
                f"{self.media_file.input_file}: Adjusting will lead to clipping of {clip_amount} dB"
            )

        return f"volume={adjustment}dB"
