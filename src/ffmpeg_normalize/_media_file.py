from __future__ import annotations

import logging
import math
from contextlib import suppress
from copy import copy
import os
import re
import shlex
from shutil import copyfile, copyfileobj, copymode
from tempfile import mkstemp
from typing import TYPE_CHECKING, Iterable, Iterator, Literal, TypedDict, Union

from mutagen.flac import FLAC
from mutagen.id3 import ID3, TXXX
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.ogg import error as OggError
from mutagen.oggflac import OggFLAC
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from ._cmd_utils import (
    DUR_REGEX,
    PCM_INCOMPATIBLE_EXTS,
    PCM_INCOMPATIBLE_FORMATS,
    CommandRunner,
    get_muxer_default_audio_encoder,
    get_muxer_name_for_extension,
)
from ._errors import FFmpegNormalizeError
from ._jobs import add_file_name
from ._match_source import StreamEncoding, get_source_encodings
from ._streams import (
    AudioStream,
    LoudnessStatisticsWithMetadata,
    SubtitleStream,
    SummaryRow,
    VideoStream,
    VerificationResult,
)

if TYPE_CHECKING:
    from ffmpeg_normalize import FFmpegNormalize

_logger = logging.getLogger(__name__)
_logger.addFilter(add_file_name)

# Note: this does not contain MP3, see https://github.com/slhck/ffmpeg-normalize/issues/246
# We may need to remove other formats as well, to be checked.
AUDIO_ONLY_FORMATS = {"aac", "adts", "ast", "mka", "oga", "ogg", "opus", "wav"}
ONE_STREAM = {
    "aac",
    "ac3",
    "adts",
    "aif",
    "aifc",
    "aiff",
    "ast",
    "caf",
    "eac3",
    "flac",
    "mp2",
    "mp3",
    "tta",
    "w64",
    "wav",
    "wv",
}
# Members of ONE_STREAM that can also hold cover art
ONE_STREAM_WITH_PICTURES = {"aif", "aifc", "aiff", "flac", "mp3"}
# Input files that _write_replaygain_tags() can write to
REPLAYGAIN_EXTS = {".mp3", ".mp4", ".m4a", ".m4v", ".mov", ".ogg", ".opus"}

# Stream dispositions that make sense for audio, as named by ffmpeg's
# -disposition option. When printing a stream, ffmpeg writes "hearing impaired"
# or "non-diegetic" instead.
DISPOSITIONS = (
    "default",
    "dub",
    "original",
    "comment",
    "lyrics",
    "karaoke",
    "forced",
    "hearing_impaired",
    "visual_impaired",
    "clean_effects",
    "non_diegetic",
    "captions",
    "descriptions",
    "metadata",
    "dependent",
)


def _is_same_file(path: str, other: str) -> bool:
    """Check if two paths refer to the same file, e.g. via a symlink or hard link."""
    try:
        return os.path.samefile(path, other)
    except OSError:
        return os.path.realpath(path) == os.path.realpath(other)


def _open_ogg(path: str) -> OggFLAC | OggOpus | OggVorbis:
    """
    Open an Ogg file to edit its tags. A file called .ogg can hold Vorbis, Opus
    or FLAC, so try each of them.

    Args:
        path (str): Path to the file

    Returns:
        OggFLAC | OggOpus | OggVorbis: The opened file

    Raises:
        FFmpegNormalizeError: If the file has no stream in one of these codecs
    """
    for kind in (OggVorbis, OggOpus, OggFLAC):
        with suppress(OggError):
            return kind(path)
    raise FFmpegNormalizeError(f"No Vorbis, Opus or FLAC stream found in {path}")


def _parse_dispositions(line: str) -> list[str]:
    """
    Get the dispositions from a "Stream #..." line printed by ffmpeg.

    Read only the parenthesized flags at the end of the line. A language
    tag earlier in the line can also be called "dub".

    Args:
        line (str): The stream line

    Returns:
        list[str]: Dispositions, as named by ffmpeg's -disposition option
    """
    match = re.search(r"(?: \([a-z -]+\))+$", line)
    if match is None:
        return []
    printed = re.findall(r"\(([a-z -]+)\)", match.group())
    names = [name.replace(" ", "_").replace("-", "_") for name in printed]
    return [name for name in names if name in DISPOSITIONS]


def _needs_encoder_tag_reset(input_info: list[str]) -> bool:
    """Before FFmpeg 8, a mapped encoder tag wins over the new encoder.

    Since FFmpeg 8 (libavcodec 62), clearing it deletes the new tag instead.
    Read the version from the existing input probe, including for git builds.
    """
    for line in input_info:
        if match := re.match(r"libavcodec\s+(\d+)\.", line):
            return int(match.group(1)) < 62
    return False


def _get_statistics_tags(input_info: list[str], stream_id: int) -> list[str]:
    """
    Get the names of the statistics tags that mkvmerge wrote for a stream.

    They describe the encoded stream (e.g. BPS, NUMBER_OF_BYTES), so they are
    wrong once it is re-encoded (see
    https://github.com/slhck/ffmpeg-normalize/issues/272).

    Args:
        input_info (list[str]): The stripped output lines about the input
        stream_id (int): The stream ID

    Returns:
        list[str]: Tag names, with the language suffix used by ffmpeg, if any
    """
    tags: dict[str, str] = {}
    in_stream = False
    for line in input_info:
        if line.startswith("Stream #"):
            in_stream = re.match(rf"Stream #0:{stream_id}\D", line) is not None
        elif in_stream and (match := re.match(r"([\w-]+?)\s*: (.*)", line)):
            tags[match.group(1)] = match.group(2).strip()

    names: list[str] = []
    for key, value in tags.items():
        if match := re.fullmatch(r"_STATISTICS_TAGS(-[a-z]{3})?", key):
            suffix = match.group(1) or ""
            for name in value.split() + [
                "_STATISTICS_TAGS",
                "_STATISTICS_WRITING_APP",
                "_STATISTICS_WRITING_DATE_UTC",
            ]:
                if name + suffix in tags:
                    names.append(name + suffix)
    return names


def _to_ms(**kwargs: str) -> int:
    hour = int(kwargs.get("hour", 0))
    minute = int(kwargs.get("min", 0))
    sec = int(kwargs.get("sec", 0))
    cs = int(kwargs.get("cs", 0))

    return (hour * 60 * 60 * 1000) + (minute * 60 * 1000) + (sec * 1000) + (cs * 10)


class StreamDict(TypedDict):
    audio: dict[int, AudioStream]
    video: dict[int, VideoStream]
    subtitle: dict[int, SubtitleStream]


class MediaFile:
    """
    Class that holds a file, its streams and adjustments
    """

    def __init__(
        self, ffmpeg_normalize: FFmpegNormalize, input_file: str, output_file: str
    ):
        """
        Initialize a media file for later normalization by parsing the streams.

        Args:
            ffmpeg_normalize (FFmpegNormalize): reference to overall settings
            input_file (str): Path to input file
            output_file (str): Path to output file
        """
        self.ffmpeg_normalize = ffmpeg_normalize
        self.skip = False
        # Per-file outcome, reported in the --print-stats output: "normalized"
        # (default), "skipped" (already within threshold of target), or "error".
        # "error" is set by FFmpegNormalize.run_normalization when processing
        # fails; on failure, self.error holds the error message.
        self.status: str = "normalized"
        self.error: str | None = None
        self.input_file = input_file
        self.output_file = output_file
        current_ext = os.path.splitext(output_file)[1][1:]
        # we need to check if it's empty, e.g. /dev/null or NUL
        if current_ext == "" or self.output_file == os.devnull:
            _logger.debug(
                f"Current extension is unset, or output file is a null device, using extension: {self.ffmpeg_normalize.extension}"
            )
            self.output_ext = self.ffmpeg_normalize.extension
        else:
            _logger.debug(
                f"Current extension is set from output file, using extension: {current_ext}"
            )
            self.output_ext = current_ext
        self.streams: StreamDict = {"audio": {}, "video": {}, "subtitle": {}}
        # stream ids of attachments, e.g. fonts used by styled subtitles
        self.attachment_streams: list[int] = []
        # disposition flags (e.g. default, comment) per stream id
        self.stream_dispositions: dict[int, list[str]] = {}
        # ffmpeg's description of the input, set by parse_streams()
        self.input_info: list[str] = []
        self.batch_reference: float | None = None
        # Second-pass filter chain per normalized audio stream, keyed by stream
        # id. Populated by _get_audio_filter_cmd() and reused by
        # _get_encoder_settings() so the normalization filter is not built twice.
        self._stream_filter_chains: dict[int, list[str]] = {}
        # Encoder settings per normalized audio stream, keyed by stream id. Only
        # set in the second pass if the match_source option is enabled.
        self._source_encodings: dict[int, StreamEncoding] = {}
        # Input (access, modification) times captured before processing, used
        # when the keep_mtime option is enabled.
        self.input_timestamps: tuple[float, float] | None = None

        self.parse_streams()

    @property
    def _output_container(self) -> str:
        """Return the explicit muxer name or the extension used to infer it."""
        return (self.ffmpeg_normalize.output_format or self.output_ext).lower()

    def _stream_ids(self) -> list[int]:
        """
        Get all stream IDs of this file.

        Returns:
            list: List of stream IDs
        """
        return (
            list(self.streams["audio"].keys())
            + list(self.streams["video"].keys())
            + list(self.streams["subtitle"].keys())
        )

    def __repr__(self) -> str:
        return os.path.basename(self.input_file)

    def parse_streams(self) -> None:
        """
        Try to parse all input streams from file and set them in self.streams.

        Raises:
            FFmpegNormalizeError: If no audio streams are found
        """
        _logger.debug(f"Parsing streams of {self.input_file}")

        cmd = [
            self.ffmpeg_normalize.ffmpeg_exe,
            "-i",
            self.input_file,
            "-c",
            "copy",
            "-t",
            "0",
            "-map",
            "0",
            "-f",
            "null",
            os.devnull,
        ]

        output = CommandRunner().run_command(cmd).get_output()

        _logger.debug("Stream parsing command output:")
        _logger.debug(output)

        output_lines = [line.strip() for line in output.split("\n")]
        # only look at the input streams: in the output section, ffmpeg marks
        # the first stream of each type as default if no input stream is
        for index, line in enumerate(output_lines):
            if line.startswith(("Stream mapping:", "Output #")):
                output_lines = output_lines[:index]
                break
        self.input_info = output_lines

        # First pass: parse disposition flags for each stream
        for line in output_lines:
            if line.startswith("Stream"):
                if stream_id_match := re.search(r"#0:([\d]+)", line):
                    stream_id = int(stream_id_match.group(1))
                    self.stream_dispositions[stream_id] = _parse_dispositions(line)

        # Second pass: parse stream information
        duration = None
        for line in output_lines:
            if "Duration" in line:
                if duration_search := DUR_REGEX.search(line):
                    duration = _to_ms(**duration_search.groupdict()) / 1000
                    _logger.debug(f"Found duration: {duration} s")
                else:
                    _logger.warning("Could not extract duration from input file!")

            if not line.startswith("Stream"):
                continue

            if stream_id_match := re.search(r"#0:([\d]+)", line):
                stream_id = int(stream_id_match.group(1))
                if stream_id in self._stream_ids():
                    continue
            else:
                continue

            is_default = "default" in self.stream_dispositions.get(stream_id, [])

            if "Audio" in line:
                _logger.debug(
                    f"Found audio stream at index {stream_id} (default: {is_default})"
                )
                sample_rate_match = re.search(r"(\d+) Hz", line)
                sample_rate = (
                    int(sample_rate_match.group(1)) if sample_rate_match else None
                )
                # the stream ID (e.g. "[0x1f4]") and the codec name "s302m" can
                # look like a sample format, too
                bit_depth_match = re.search(r"(?:pcm_|, )([sfu])(\d+)", line)
                bit_depth = int(bit_depth_match.group(2)) if bit_depth_match else None
                is_float = bit_depth_match.group(1) == "f" if bit_depth_match else False
                self.streams["audio"][stream_id] = AudioStream(
                    self.ffmpeg_normalize,
                    self,
                    stream_id,
                    sample_rate,
                    bit_depth,
                    duration,
                    is_default,
                    is_float,
                )

            elif "Video" in line:
                _logger.debug(f"Found video stream at index {stream_id}")
                self.streams["video"][stream_id] = VideoStream(
                    self.ffmpeg_normalize,
                    self,
                    stream_id,
                    attached_pic="(attached pic)" in line,
                )

            elif "Subtitle" in line:
                _logger.debug(f"Found subtitle stream at index {stream_id}")
                self.streams["subtitle"][stream_id] = SubtitleStream(
                    self.ffmpeg_normalize, self, stream_id
                )

            elif "Attachment" in line and stream_id not in self.attachment_streams:
                _logger.debug(f"Found attachment stream at index {stream_id}")
                self.attachment_streams.append(stream_id)

        if not self.streams["audio"]:
            raise FFmpegNormalizeError(
                f"Input file {self.input_file} does not contain any audio streams"
            )

        if self.ffmpeg_normalize.replaygain:
            if not self._get_streams_to_normalize():
                raise FFmpegNormalizeError(
                    f"No audio streams selected for {self.input_file}"
                )
            return

        output_container = self._output_container
        if output_container not in ONE_STREAM:
            return

        if len(self.streams["audio"]) > 1:
            selected = self._get_streams_to_normalize()
            if not selected:
                raise FFmpegNormalizeError(
                    f"No audio streams selected for {self.input_file}"
                )
            if len(selected) > 1:
                _logger.warning(
                    "Output file only supports one stream. Keeping only the first selected audio stream."
                )
            first_stream = selected[0]
            self.streams["audio"] = {first_stream.stream_id: first_stream}

        # Some formats only take one audio stream but can keep cover art.
        self.streams["video"] = {
            stream_id: stream
            for stream_id, stream in self.streams["video"].items()
            if output_container in ONE_STREAM_WITH_PICTURES and stream.attached_pic
        }
        self.streams["subtitle"] = {}
        self.attachment_streams = []

    def _get_streams_to_normalize(self) -> list[AudioStream]:
        """
        Determine which audio streams to normalize based on configuration.

        Returns:
            list[AudioStream]: List of audio streams to normalize
        """
        all_audio_streams = list(self.streams["audio"].values())

        if self.ffmpeg_normalize.audio_streams is not None:
            # User specified specific stream indices
            selected_streams = [
                stream
                for stream in all_audio_streams
                if stream.stream_id in self.ffmpeg_normalize.audio_streams
            ]
            if not selected_streams:
                _logger.warning(
                    f"No audio streams found matching indices {self.ffmpeg_normalize.audio_streams}. "
                    f"Available streams: {[s.stream_id for s in all_audio_streams]}"
                )
            else:
                _logger.info(
                    f"Normalizing selected audio streams: {[s.stream_id for s in selected_streams]}"
                )
            return selected_streams

        elif self.ffmpeg_normalize.audio_default_only:
            # Only normalize streams with default disposition
            default_streams = [
                stream for stream in all_audio_streams if stream.is_default
            ]
            if not default_streams:
                _logger.warning(
                    "No audio streams with 'default' disposition found. "
                    f"Available streams: {[s.stream_id for s in all_audio_streams]}"
                )
            else:
                _logger.info(
                    f"Normalizing default audio streams: {[s.stream_id for s in default_streams]}"
                )
            return default_streams

        else:
            # Normalize all streams (default behavior)
            return all_audio_streams

    def run_normalization(self, batch_reference: float | None = None) -> None:
        """
        Run the normalization process for this file.

        Args:
            batch_reference (float | None, optional): Reference loudness for batch mode.
                If provided, the first pass is skipped (assumed already done) and this
                reference is used to calculate relative adjustments. Defaults to None.
        """
        _logger.debug(f"Running normalization for {self.input_file}")

        # Store batch reference for use in second pass
        self.batch_reference = batch_reference

        # Capture the input file's timestamps before processing, since an
        # in-place overwrite would otherwise lose the original modification time.
        if self.ffmpeg_normalize.keep_mtime:
            try:
                stat = os.stat(self.input_file)
                self.input_timestamps = (stat.st_atime, stat.st_mtime)
            except OSError as e:
                _logger.warning(
                    f"Could not read timestamps from {self.input_file}: {e}"
                )

        # run the first pass to get loudness stats, unless in dynamic EBU mode or batch mode
        # (in batch mode, first pass is already done in FFmpegNormalize.run_normalization)
        if batch_reference is None:
            if not (
                self.ffmpeg_normalize.dynamic
                and self.ffmpeg_normalize.normalization_type == "ebu"
            ):
                self._first_pass()
            else:
                _logger.debug(
                    "Dynamic EBU mode: First pass will not run, as it is not needed."
                )
        else:
            _logger.debug(
                f"Batch mode: Skipping first pass (already completed), using batch reference = {batch_reference:.2f}"
            )

        # If the file is already within the configured threshold of the target
        # level, skip normalization entirely and copy the input through to the
        # output unchanged. This avoids needless re-encoding of files that are
        # already at the target level.
        if self._is_within_threshold():
            self._handle_skip()
            return

        # run the second pass as a whole.
        with self.ffmpeg_normalize.progress_display.task("Second pass") as update:
            for progress in self._second_pass():
                update(progress)

        # This will use stats from ebu_pass2 if available (from the main second pass),
        # or fall back to ebu_pass1.
        if self.ffmpeg_normalize.replaygain:
            _logger.debug(
                "ReplayGain tagging is enabled. Proceeding with tag calculation/application."
            )
            self._run_replaygain()
        elif not self.ffmpeg_normalize.dry_run:
            # Strip any existing ReplayGain tags from the output file
            # since they are no longer accurate after normalization
            self._strip_replaygain_tags(self.output_file)
            # Copy input timestamps last, after any tag modifications, so the
            # output ends up with the original modification time.
            if self.ffmpeg_normalize.keep_mtime:
                self._apply_input_timestamps()
            _logger.info(f"Normalized file written to {self.output_file}")

    def verify_output(self) -> None:
        """Verify encoded audio, restoring requested timestamps after reading it."""
        try:
            self._verify_output()
        finally:
            if self.ffmpeg_normalize.keep_mtime:
                self._apply_input_timestamps()

    def _verify_output(self) -> None:
        """Measure encoded audio without reapplying filters or input options.

        Only normalized streams are checked. They precede passthrough and
        original audio in encoded outputs; skipped files retain input indices.
        Verification keeps the encoded file even if a check fails.
        """
        config = copy(self.ffmpeg_normalize)
        config.pre_filter = config.post_filter = None
        config.extra_input_options = None
        config.audio_channels = None
        measured_file = MediaFile(config, self.output_file, os.devnull)
        selected = self._get_streams_to_normalize()
        output_streams = list(measured_file.streams["audio"].values())
        if self.status == "skipped":
            output_streams = [
                measured_file.streams["audio"][stream.stream_id] for stream in selected
            ]
        if not selected or len(output_streams) < len(selected):
            raise FFmpegNormalizeError(
                "Cannot verify output: selected audio streams are missing"
            )

        failures: list[str] = []
        for source, measured in zip(selected, output_streams):
            summary = source.get_summary()
            expected = summary["output_level"]
            if config.normalization_type == "ebu":
                for _ in measured.parse_loudnorm_stats():
                    pass
                stats = measured.loudness_statistics["ebu_pass1"]
                if stats is None:
                    raise FFmpegNormalizeError(
                        "Cannot verify output: loudness measurement is missing"
                    )
                level, peak = float(stats["input_i"]), float(stats["input_tp"])
                if self.status != "skipped":
                    expected = source.verification_target_level
                    if expected is None:
                        expected = summary["input_level"]
                peak_limit = config.true_peak
            else:
                for _ in measured.parse_astats():
                    pass
                level = measured.loudness_statistics[
                    "mean" if config.normalization_type == "rms" else "max"
                ]
                peak = measured.loudness_statistics["max"]
                peak_limit = (
                    config.target_level if config.normalization_type == "peak" else 0.0
                )

            if self.status == "skipped" and summary["output_peak"] is not None:
                peak_limit = summary["output_peak"]

            def finite(value: float | None) -> float | None:
                return value if value is not None and math.isfinite(value) else None

            level, peak, expected = finite(level), finite(peak), finite(expected)
            input_stats = source.loudness_statistics["ebu_pass1"]
            errors: list[str] = []
            if level is None or expected is None:
                errors.append("output level or expected level is not finite")
            elif (
                # An EBU level of -99 means the input was too quiet or short
                # to measure. Album gain can make it measurable.
                not (input_stats is not None and input_stats["input_i"] == -99)
                and abs(level - expected) > config.verify_loudness_tolerance
            ):
                errors.append(
                    f"level {level:.2f} differs from expected {expected:.2f} "
                    f"by more than {config.verify_loudness_tolerance:g} dB/LU"
                )
            if peak is None:
                errors.append("output peak is not finite")
            elif peak > peak_limit + config.verify_peak_tolerance:
                errors.append(
                    f"peak {peak:.2f} exceeds ceiling {peak_limit:.2f} "
                    f"plus {config.verify_peak_tolerance:g} dB tolerance"
                )
            result: VerificationResult = {
                "output_stream_id": measured.stream_id,
                "output_level": level,
                "output_peak": peak,
                "expected_level": expected,
                "peak_limit": peak_limit,
                "loudness_tolerance": config.verify_loudness_tolerance,
                "peak_tolerance": config.verify_peak_tolerance,
                "passed": not errors,
                "errors": errors,
            }
            source.verification = result
            if errors:
                failures.append(f"stream {source.stream_id}: " + "; ".join(errors))
        if failures:
            raise FFmpegNormalizeError(
                "Encoded-output verification failed: " + "; ".join(failures)
            )
        _logger.info(f"Encoded-output verification passed for {self.output_file}")

    def _is_within_threshold(self) -> bool:
        """
        Return whether every stream selected for normalization is already
        within the configured threshold of the target level, meaning the file
        can be copied through unchanged instead of being re-normalized.

        The check compares the measured level against the absolute target level
        (integrated loudness for EBU, peak/RMS level otherwise). It is disabled
        when the threshold is zero or less, in batch mode (where files are
        adjusted relative to a shared reference rather than an absolute target),
        in ReplayGain mode (which only writes tags), when a pre/post filter or
        channel downmix is requested (since these change the audio), and when
        the extension changes or the requested muxer differs from the input.

        Returns:
            bool: True if the file should be skipped, False otherwise.
        """
        threshold = self.ffmpeg_normalize.threshold
        if threshold <= 0:
            return False

        if self.ffmpeg_normalize.batch or self.ffmpeg_normalize.replaygain:
            return False

        if (
            self.ffmpeg_normalize.pre_filter
            or self.ffmpeg_normalize.post_filter
            or self.ffmpeg_normalize.audio_channels
        ):
            return False

        # A skipped file is copied verbatim, which only yields a valid file when
        # the container stays the same. If the output extension differs, fall
        # back to normal normalization so the requested format is produced.
        # An explicit muxer also takes precedence over the filename extension.
        input_ext = os.path.splitext(self.input_file)[1][1:].lower()
        if input_ext != self.output_ext.lower():
            return False

        output_format = self.ffmpeg_normalize.output_format
        if output_format:
            if output_format != get_muxer_name_for_extension(input_ext):
                return False
            # The input may itself have been written with a different muxer.
            # FFmpeg lists demuxer aliases together, e.g. "matroska,webm".
            for line in self.input_info:
                if match := re.match(r"Input #0, (\S+), from ", line):
                    if not {input_ext, output_format}.intersection(match[1].split(",")):
                        return False
                    break
            else:
                return False

        norm_type = self.ffmpeg_normalize.normalization_type
        target = self.ffmpeg_normalize.target_level
        streams = self._get_streams_to_normalize()
        if not streams:
            return False

        for stream in streams:
            measured: float | None
            if norm_type == "ebu":
                ebu_stats = stream.loudness_statistics["ebu_pass1"]
                if ebu_stats is None:
                    return False
                measured = ebu_stats["input_i"]
            elif norm_type == "peak":
                measured = stream.loudness_statistics["max"]
            else:  # rms
                measured = stream.loudness_statistics["mean"]

            if measured is None:
                return False
            if abs(target - float(measured)) > threshold:
                return False

        return True

    def _handle_skip(self) -> None:
        """
        Mark this file as skipped (already at target) and copy the input
        through to the output unchanged.

        The input is copied verbatim (codec and other output options are not
        applied to skipped files; use a threshold of 0 to always re-encode).
        Stale ReplayGain tags are still stripped from the output, and the input
        modification time is preserved if requested.
        """
        self.status = "skipped"
        _logger.info(
            f"{self.input_file}: already within {self.ffmpeg_normalize.threshold} "
            f"of target level {self.ffmpeg_normalize.target_level}, "
            "skipping normalization"
        )

        if self.ffmpeg_normalize.dry_run:
            _logger.warning("Dry run used, not actually copying the file")
            return

        if self.output_file == os.devnull:
            return

        if os.path.realpath(self.input_file) != os.path.realpath(self.output_file):
            try:
                if _is_same_file(self.input_file, self.output_file):
                    # a hard link: only the output may lose its tags below
                    self._replace_link_by_copy()
                elif os.path.lexists(self.output_file):
                    copyfile(self.input_file, self.output_file)
                else:
                    self._copy_to_new_file()
            except OSError as e:
                raise FFmpegNormalizeError(
                    f"Could not copy {self.input_file} to {self.output_file}: {e}"
                )
        else:
            _logger.debug(
                "Output file is the same as the input file, leaving it unchanged"
            )

        # Remove any existing ReplayGain tags from the output, matching the
        # behavior of a normal run.
        self._strip_replaygain_tags(self.output_file)

        if self.ffmpeg_normalize.keep_mtime:
            self._apply_input_timestamps()

        _logger.info(f"Skipped file copied to {self.output_file}")

    def _copy_to_new_file(self) -> None:
        """
        Copy the input to a new file. If the copy fails, remove the partial
        file so the next run can retry.
        """
        # Fail if another process created the file after the existence check.
        output = open(self.output_file, "xb")
        try:
            with output, open(self.input_file, "rb") as source:
                copyfileobj(source, output)
        except BaseException:
            with suppress(OSError):
                os.remove(self.output_file)
            raise

    def _replace_link_by_copy(self) -> None:
        """
        Replace the hard link with a copy before stripping tags from the output.
        """
        fd, temp_file = mkstemp(dir=os.path.dirname(self.output_file) or ".")
        os.close(fd)
        try:
            copyfile(self.input_file, temp_file)
            copymode(self.input_file, temp_file)
            os.replace(temp_file, self.output_file)
        except BaseException:
            with suppress(OSError):
                os.remove(temp_file)
            raise

    def _apply_input_timestamps(self) -> None:
        """
        Copy the input file's access and modification times to the output file.

        Used when the ``keep_mtime`` option is enabled. Only the access and
        modification times are copied; a file's creation time (which some
        operating systems such as Windows track separately) is not affected.
        """
        if self.input_timestamps is None:
            return
        atime, mtime = self.input_timestamps
        try:
            os.utime(self.output_file, (atime, mtime))
            _logger.debug(
                f"Copied input timestamps to {self.output_file} "
                f"(atime={atime}, mtime={mtime})"
            )
        except OSError as e:
            _logger.warning(f"Could not copy timestamps to {self.output_file}: {e}")

    def _run_replaygain(self) -> None:
        """
        Run the replaygain process for this file.
        """
        _logger.debug(f"Running replaygain for {self.input_file}")

        audio_streams = self._get_streams_to_normalize()

        # Attempt to use EBU pass 2 statistics, which account for pre-filters.
        # These are populated by the main second pass if it runs (not a dry run)
        # and normalization_type is 'ebu'.
        loudness_stats_source = "ebu_pass2"
        loudnorm_stats = audio_streams[0].loudness_statistics.get("ebu_pass2")

        if loudnorm_stats is None:
            _logger.warning(
                "ReplayGain: Second pass EBU statistics (ebu_pass2) not found. "
                "Falling back to first pass EBU statistics (ebu_pass1). "
                "This may not account for pre-filters if any are used."
            )
            loudness_stats_source = "ebu_pass1"
            loudnorm_stats = audio_streams[0].loudness_statistics.get("ebu_pass1")

        if loudnorm_stats is None:
            _logger.error(
                f"ReplayGain: No loudness statistics available for stream {audio_streams[0].stream_id}. "
                "Cannot calculate ReplayGain tags."
            )
            return

        _logger.debug(
            f"Using statistics from {loudness_stats_source} for ReplayGain calculation."
        )

        # A file has one set of tags, even when several streams were measured.
        if len(audio_streams) > 1:
            _logger.warning(
                f"Using the first of {len(audio_streams)} selected audio streams "
                "for the file's ReplayGain tags."
            )

        target_level = self.ffmpeg_normalize.target_level
        # Use 'input_i' and 'input_tp' from the chosen stats.
        # For ebu_pass2, these are measurements *after* pre-filter but *before* loudnorm adjustment.
        input_i = loudnorm_stats.get("input_i")
        input_tp = loudnorm_stats.get("input_tp")

        if input_i is None or input_tp is None:
            _logger.error(
                f"ReplayGain: 'input_i' or 'input_tp' missing from {loudness_stats_source} statistics. "
                "Cannot calculate ReplayGain tags."
            )
            return

        # The loudnorm parser stores -inf as -99, not a usable gain reference.
        if input_i <= -99:
            _logger.warning(
                f"{self.input_file}: No measurable loudness, skipping ReplayGain tags."
            )
            return

        track_gain = -(input_i - target_level)  # dB
        track_peak = 10 ** (input_tp / 20)  # linear scale

        _logger.debug(f"Calculated Track gain: {track_gain:.2f} dB")
        _logger.debug(f"Calculated Track peak: {track_peak:.2f}")

        if not self.ffmpeg_normalize.dry_run:  # This uses the overall dry_run state
            self._write_replaygain_tags(track_gain, track_peak)
        else:
            _logger.warning(
                "Overall dry_run is enabled, not actually writing ReplayGain tags to the file. "
                "Tag calculation based on available stats was performed."
            )

    def _write_replaygain_tags(self, track_gain: float, track_peak: float) -> None:
        """
        Write the replaygain tags to the input file.

        This is based on the code from bohning/usdb_syncer, licensed under the MIT license.
        See: https://github.com/bohning/usdb_syncer/blob/2fa638c4f487dffe9f5364f91e156ba54cb20233/src/usdb_syncer/resource_dl.py
        """
        _logger.debug(f"Writing ReplayGain tags to {self.input_file}")

        input_file_ext = os.path.splitext(self.input_file)[1].lower()
        if input_file_ext == ".mp3":
            mp3 = MP3(self.input_file, ID3=ID3)
            # files without an ID3 tag need one before tags can be written
            if mp3.tags is None:
                mp3.add_tags()
            if mp3.tags is None:
                return
            # ID3 frame descriptions are case-sensitive. Remove previous track
            # values without discarding album gain or unrelated user text.
            for key in list(mp3.tags):
                if key.upper() in (
                    "TXXX:REPLAYGAIN_TRACK_GAIN",
                    "TXXX:REPLAYGAIN_TRACK_PEAK",
                ):
                    del mp3.tags[key]
            mp3.tags.add(
                TXXX(desc="REPLAYGAIN_TRACK_GAIN", text=[f"{track_gain:.2f} dB"])
            )
            mp3.tags.add(TXXX(desc="REPLAYGAIN_TRACK_PEAK", text=[f"{track_peak:.6f}"]))
            mp3.save()
        elif input_file_ext in [".mp4", ".m4a", ".m4v", ".mov"]:
            mp4 = MP4(self.input_file)
            # an existing but empty tag is falsy, and add_tags() would reject it
            if mp4.tags is None:
                mp4.add_tags()
            if mp4.tags is None:
                return
            # freeform names are case-sensitive, so remove any other casing first
            for key in list(mp4.tags):
                if key.upper() in (
                    "----:COM.APPLE.ITUNES:REPLAYGAIN_TRACK_GAIN",
                    "----:COM.APPLE.ITUNES:REPLAYGAIN_TRACK_PEAK",
                ):
                    del mp4.tags[key]
            mp4.tags["----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN"] = [
                f"{track_gain:.2f} dB".encode()
            ]
            mp4.tags["----:com.apple.iTunes:REPLAYGAIN_TRACK_PEAK"] = [
                f"{track_peak:.6f}".encode()
            ]
            mp4.save()
        elif input_file_ext in [".ogg", ".opus"]:
            ogg = _open_ogg(self.input_file)
            if isinstance(ogg, OggOpus):
                # See https://datatracker.ietf.org/doc/html/rfc7845#section-5.2.1:
                # the gain is relative to -23 LUFS, whatever the target level
                r128_gain = track_gain - (self.ffmpeg_normalize.target_level + 23)
                ogg["R128_TRACK_GAIN"] = [str(round(256 * r128_gain))]
            else:
                ogg["REPLAYGAIN_TRACK_GAIN"] = [f"{track_gain:.2f} dB"]
                ogg["REPLAYGAIN_TRACK_PEAK"] = [f"{track_peak:.6f}"]
            ogg.save()
        else:
            _logger.error(
                f"Unsupported input file extension: {input_file_ext} for writing replaygain tags. "
                f"Supported extensions: {', '.join(sorted(REPLAYGAIN_EXTS))}. "
                "If you think this should support more formats, please let me know at "
                "https://github.com/slhck/ffmpeg-normalize/issues"
            )
            return

        _logger.info(
            f"Successfully wrote replaygain tags to input file {self.input_file}"
        )

    def _strip_replaygain_tags(self, output_file: str) -> None:
        """
        Strip ReplayGain tags from the output file after normalization.

        This ensures that old ReplayGain tags from the input are removed,
        since they are no longer accurate after normalization.

        Args:
            output_file (str): Path to the output file to strip tags from
        """
        _logger.debug(f"Stripping ReplayGain tags from {output_file}")

        output_file_ext = os.path.splitext(output_file)[1].lower()
        if output_file_ext == ".mp3":
            try:
                mp3 = MP3(output_file, ID3=ID3)
                if not mp3.tags:
                    return
                # Remove REPLAYGAIN_* tags, case-insensitive
                tags_to_remove = [
                    key
                    for key in mp3.tags
                    if key.upper().startswith("TXXX:REPLAYGAIN_")
                ]
                for tag in tags_to_remove:
                    del mp3.tags[tag]
                if tags_to_remove:
                    mp3.save()
                    _logger.debug(
                        f"Stripped {len(tags_to_remove)} ReplayGain tag(s) from {output_file}"
                    )
            except Exception as e:
                _logger.warning(
                    f"Could not strip ReplayGain tags from {output_file}: {e}"
                )
        elif output_file_ext in [".mp4", ".m4a", ".m4v", ".mov"]:
            try:
                mp4 = MP4(output_file)
                if not mp4.tags:
                    return
                # Remove REPLAYGAIN_* tags
                tags_to_remove = [
                    key
                    for key in mp4.tags
                    if "REPLAYGAIN_" in key.upper() or "REPLAYGAIN" in key.upper()
                ]
                for tag in tags_to_remove:
                    del mp4.tags[tag]
                if tags_to_remove:
                    mp4.save()
                    _logger.debug(
                        f"Stripped {len(tags_to_remove)} ReplayGain tag(s) from {output_file}"
                    )
            except Exception as e:
                _logger.warning(
                    f"Could not strip ReplayGain tags from {output_file}: {e}"
                )
        elif output_file_ext in [".flac", ".ogg", ".oga", ".opus"]:
            try:
                audio = (
                    FLAC(output_file)
                    if output_file_ext == ".flac"
                    else _open_ogg(output_file)
                )
                # Remove REPLAYGAIN_* and R128_* tags (Opus uses the latter),
                # case-insensitive
                tags_to_remove = [
                    key
                    for key in audio.keys()
                    if key.upper().startswith(("REPLAYGAIN_", "R128_"))
                ]
                for tag in tags_to_remove:
                    del audio[tag]
                if tags_to_remove:
                    audio.save()
                    _logger.debug(
                        f"Stripped {len(tags_to_remove)} ReplayGain tag(s) from {output_file}"
                    )
            except Exception as e:
                _logger.warning(
                    f"Could not strip ReplayGain tags from {output_file}: {e}"
                )
        else:
            # For other formats, we don't need to strip tags
            _logger.debug(
                f"Skipping ReplayGain tag stripping for {output_file_ext} (not supported/needed)"
            )

    def _can_write_output_video(self) -> bool:
        """
        Determine whether the output file can contain video at all.

        Returns:
            bool: True if the output file can contain video, False otherwise
        """
        if self._output_container in AUDIO_ONLY_FORMATS:
            return False

        # FLAC holds pictures (cover art), not video
        if self._output_container == "flac" and not all(
            stream.attached_pic for stream in self.streams["video"].values()
        ):
            return False

        return not self.ffmpeg_normalize.video_disable

    def _first_pass(self) -> None:
        """
        Run the first pass of the normalization process.
        """
        _logger.debug(f"Parsing normalization info for {self.input_file}")

        streams_to_normalize = self._get_streams_to_normalize()

        for index, audio_stream in enumerate(streams_to_normalize):
            if self.ffmpeg_normalize.normalization_type == "ebu":
                fun = getattr(audio_stream, "parse_loudnorm_stats")
            else:
                fun = getattr(audio_stream, "parse_astats")

            description = f"First pass, stream {index + 1}/{len(streams_to_normalize)}"
            with self.ffmpeg_normalize.progress_display.task(description) as update:
                for progress in fun():
                    update(progress)

    def _get_stream_filter_chain(self, audio_stream: AudioStream) -> list[str]:
        """
        Return the ordered list of ffmpeg audio filters applied to a single
        stream in the second pass: the optional pre-filter, channel conversion,
        the normalization filter itself (loudnorm for EBU, or the volume /
        dynaudnorm filter for peak / RMS), and the optional post-filter.

        Returns:
            list[str]: the filters, in application order
        """
        skip_normalization = False
        if self.ffmpeg_normalize.lower_only and not (
            self.batch_reference is not None
            and (
                self.ffmpeg_normalize.normalization_type in ("peak", "rms")
                or self.ffmpeg_normalize.linear
            )
        ):
            if self.ffmpeg_normalize.normalization_type == "ebu":
                if (
                    audio_stream.loudness_statistics["ebu_pass1"] is not None
                    and audio_stream.loudness_statistics["ebu_pass1"]["input_i"]
                    < self.ffmpeg_normalize.target_level
                    # a constant gain can still lower a peak above the limit
                    and not (
                        self.ffmpeg_normalize.linear
                        and audio_stream.loudness_statistics["ebu_pass1"]["input_tp"]
                        > self.ffmpeg_normalize.true_peak
                    )
                ):
                    skip_normalization = True
            elif self.ffmpeg_normalize.normalization_type == "peak":
                if (
                    audio_stream.loudness_statistics["max"] is not None
                    and audio_stream.loudness_statistics["max"]
                    < self.ffmpeg_normalize.target_level
                ):
                    skip_normalization = True
            elif self.ffmpeg_normalize.normalization_type == "rms":
                if (
                    audio_stream.loudness_statistics["mean"] is not None
                    and audio_stream.loudness_statistics["mean"]
                    < self.ffmpeg_normalize.target_level
                ):
                    skip_normalization = True

        # loudnorm reports -inf (stored as -99) when nothing passes its gate,
        # e.g. for silence or input shorter than one 400 ms block. Only a
        # shared album gain can be applied without an individual measurement.
        unmeasurable = (
            self.ffmpeg_normalize.normalization_type == "ebu"
            and not self.ffmpeg_normalize.dynamic
            and not (self.ffmpeg_normalize.linear and self.batch_reference is not None)
            and audio_stream.loudness_statistics["ebu_pass1"] is not None
            and audio_stream.loudness_statistics["ebu_pass1"]["input_i"] <= -99
        )

        if unmeasurable:
            _logger.warning(
                f"{self.input_file}: Stream {audio_stream.stream_id} has no measurable "
                "loudness (silent, or shorter than 0.4 s), leaving it unchanged."
            )
            normalization_filter = "acopy"
            audio_stream.applied_gain = 0.0
        elif skip_normalization:
            _logger.warning(
                f"Stream {audio_stream.stream_id} had measured input loudness lower than target, skipping normalization."
            )
            normalization_filter = "acopy"
            audio_stream.applied_gain = 0.0
        else:
            if self.ffmpeg_normalize.normalization_type == "ebu":
                normalization_filter = audio_stream.get_second_pass_opts_ebu(
                    batch_reference=self.batch_reference
                )
            else:
                normalization_filter = audio_stream.get_second_pass_opts_peakrms(
                    batch_reference=self.batch_reference
                )

        filter_chain = []

        if self.ffmpeg_normalize.pre_filter:
            filter_chain.append(self.ffmpeg_normalize.pre_filter)

        # Apply channel conversion before normalization so that the
        # normalization filter operates on the same channel layout that
        # was measured in the first pass. See issue #316.
        if self.ffmpeg_normalize.audio_channels:
            filter_chain.append(
                f"aformat=sample_fmts=fltp:channel_layouts={self.ffmpeg_normalize.audio_channels}c"
            )

        filter_chain.append(normalization_filter)

        # loudnorm can emit a clip under 3 seconds as one frame. Split it
        # so timed filters can change mid-clip and encoders get smaller frames.
        # Allow an extra second because the container can outlast the audio.
        if normalization_filter.startswith("loudnorm") and (
            audio_stream.duration is None or audio_stream.duration < 4
        ):
            filter_chain.append("asetnsamples=4096:pad=0")

        if self.ffmpeg_normalize.post_filter:
            filter_chain.append(self.ffmpeg_normalize.post_filter)

        return filter_chain

    def _get_audio_filter_cmd(self) -> tuple[str, list[str]]:
        """
        Return the audio filter command and output labels needed.

        Returns:
            tuple[str, list[str]]: filter_complex command and the required output labels
        """
        filter_chains = []
        output_labels = []

        self._stream_filter_chains = {}

        for audio_stream in self._get_streams_to_normalize():
            filter_chain = self._get_stream_filter_chain(audio_stream)
            encoding = self._source_encodings.get(audio_stream.stream_id)
            if encoding is not None and encoding.layout_filter:
                filter_chain.append(encoding.layout_filter)
            codec = self._get_audio_codec() if encoding is None else encoding.codec
            if codec == "flac" and self.ffmpeg_normalize.normalization_type == "ebu":
                # Limit the frame size for FLAC even in long files. The audio
                # may end early or a filter may trim it.
                filter_chain.append("asetnsamples=4096:pad=0")
            self._stream_filter_chains[audio_stream.stream_id] = filter_chain

            input_label = f"[0:{audio_stream.stream_id}]"
            output_label = f"[norm{audio_stream.stream_id}]"
            output_labels.append(output_label)

            filter_chains.append(input_label + ",".join(filter_chain) + output_label)

        filter_complex_cmd = ";".join(filter_chains)

        return filter_complex_cmd, output_labels

    def _get_encoder_settings(
        self, audio_stream: AudioStream, encoding: StreamEncoding
    ) -> str:
        """
        Return an ffmpeg-command-equivalent description of how a single audio
        stream is encoded in the second pass: the codec, then the bitrate,
        sample rate and channel count when set, followed by the effective
        filter chain (which includes the loudnorm measured values) and finally
        any ``--extra-output-options``.

        Written as the ``ENCODER_SETTINGS`` stream tag when
        ``write_encoder_settings`` is enabled. The filter chain comes from the
        cache populated by :meth:`_get_audio_filter_cmd`, which must run first.
        The loudnorm ``print_format`` option is dropped, as it only controls
        first-pass diagnostics and not the normalization itself. Extra output
        options are appended verbatim: they commonly carry encoder tuning
        (``-q:a``, ``-compression_level``, ``-application`` ...), but are not
        audio-scoped, so an unrelated option passed there will also appear here.
        Extra *input* options are demuxer settings and are deliberately omitted.

        Returns:
            str: e.g. ``-c:a libopus -b:a 128000 -af loudnorm=i=-23.0:...``
        """
        codec = encoding.codec if encoding.codec else audio_stream.get_pcm_codec()
        args = ["-c:a", codec]
        if encoding.bitrate:
            args += ["-b:a", encoding.bitrate]
        if encoding.sample_rate:
            args += ["-ar", str(encoding.sample_rate)]
        if self.ffmpeg_normalize.audio_channels:
            args += ["-ac", str(self.ffmpeg_normalize.audio_channels)]
        filter_chain = self._stream_filter_chains.get(audio_stream.stream_id, [])
        if filter_chain:
            af = re.sub(r":print_format=\w+", "", ",".join(filter_chain))
            args += ["-af", af]
        if self.ffmpeg_normalize.extra_output_options:
            args += self.ffmpeg_normalize.extra_output_options
        return shlex.join(args)

    def _get_audio_codec(self) -> str | None:
        """
        Return the audio encoder to use for normalized streams, or None to use
        the bit-depth-aware PCM default.

        An explicit ``--audio-codec`` (``-c:a``) always takes precedence.
        Otherwise, for a container that cannot store PCM (e.g. FLAC, MP3, Opus),
        fall back to the codec ffmpeg itself would default to for that container,
        so audio-only outputs work without requiring ``-c:a``. PCM-friendly
        containers (e.g. WAV, Matroska) keep the lossless PCM default regardless
        of their own muxer default.

        Returns:
            str | None: The encoder name, or None to use the PCM default.
        """
        if self.ffmpeg_normalize.replaygain:
            return None
        if self.ffmpeg_normalize.audio_codec:
            return self.ffmpeg_normalize.audio_codec

        output_format = self.ffmpeg_normalize.output_format
        if output_format in PCM_INCOMPATIBLE_FORMATS:
            container = output_format
        elif not output_format and self.output_ext.lower() in PCM_INCOMPATIBLE_EXTS:
            container = self.output_ext
        else:
            return None

        encoder = get_muxer_default_audio_encoder(container)
        if encoder is not None:
            _logger.debug(
                f"No audio codec set; using ffmpeg's default '{encoder}' for "
                f"container '{container}'"
            )
        return encoder

    def _get_disposition_options(
        self,
        streams_to_normalize: list[AudioStream],
        streams_to_passthrough: list[AudioStream],
    ) -> list[str]:
        """
        Return the options that carry the input's disposition flags (default,
        comment, visual_impaired, ...) over to the normalized streams.

        Filter outputs have no disposition of their own. Copied streams keep
        theirs without any option.

        Returns:
            list[str]: ffmpeg options, empty if there is nothing to carry over
        """
        flags = [
            list(self.stream_dispositions[stream.stream_id])
            for stream in streams_to_normalize
        ]
        has_default = any(s.is_default for s in self.streams["audio"].values())
        if not has_default and not any(flags):
            return []

        # ffmpeg normally marks the first of several streams of the same type
        # as default if none has that flag. Any -disposition disables this
        # for all types. Restore the defaults when our flags would disable it.
        options: list[str] = []
        if not (
            has_default
            or self.ffmpeg_normalize.keep_original_audio
            or any(
                option.startswith("-disposition")
                for option in self.ffmpeg_normalize.extra_output_options or []
            )
        ):
            if len(streams_to_normalize) + len(streams_to_passthrough) > 1:
                flags[0].insert(0, "default")

            other_streams: dict[str, list[int]] = {}
            if self._can_write_output_video():
                other_streams["v"] = list(self.streams["video"])
            if not self.ffmpeg_normalize.subtitle_disable:
                other_streams["s"] = list(self.streams["subtitle"])
            for stream_key, stream_ids in other_streams.items():
                if len(stream_ids) < 2 or any(
                    "default" in self.stream_dispositions[stream_id]
                    for stream_id in stream_ids
                ):
                    continue
                for idx, stream_id in enumerate(stream_ids):
                    video_stream = self.streams["video"].get(stream_id)
                    if video_stream is None or not video_stream.attached_pic:
                        options.extend([f"-disposition:{stream_key}:{idx}", "+default"])
                        break

        for idx, names in enumerate(flags):
            options.extend([f"-disposition:a:{idx}", "+".join(names) or "0"])
        return options

    def _get_stream_encodings(
        self, audio_streams: list[AudioStream]
    ) -> list[StreamEncoding]:
        """
        Return the encoder settings of each normalized stream.

        With match_source, use the settings chosen for each input stream.
        Otherwise, use the common settings and resolve PCM bit depth later.

        Returns:
            list[StreamEncoding]: The settings, in the order of the streams
        """
        if self.ffmpeg_normalize.match_source:
            return [self._source_encodings[s.stream_id] for s in audio_streams]

        # an explicit --audio-codec wins, otherwise fall back to ffmpeg's own
        # default codec for the output container (None means use the
        # bit-depth-aware PCM default)
        audio_codec = self._get_audio_codec()
        bitrate = self.ffmpeg_normalize.audio_bitrate
        return [
            StreamEncoding(
                codec=audio_codec,
                bitrate=str(bitrate) if bitrate else None,
                sample_rate=self.ffmpeg_normalize.sample_rate,
            )
            for _ in audio_streams
        ]

    def _second_pass(self) -> Iterator[float]:
        """
        Construct the second pass command and run it.

        FIXME: make this method simpler
        """
        _logger.info(f"Running second pass for {self.input_file}")

        # base command, here we will add all other options
        cmd = [self.ffmpeg_normalize.ffmpeg_exe, "-hide_banner", "-y"]

        # extra options (if any)
        if self.ffmpeg_normalize.extra_input_options:
            cmd.extend(self.ffmpeg_normalize.extra_input_options)

        if self.ffmpeg_normalize.match_source:
            self._source_encodings = get_source_encodings(
                self, self._get_streams_to_normalize()
            )

        # get complex filter command
        audio_filter_cmd, output_labels = self._get_audio_filter_cmd()

        # add input file and basic filter
        cmd.extend(["-i", self.input_file, "-filter_complex", audio_filter_cmd])

        streams_to_normalize = self._get_streams_to_normalize()
        if self.ffmpeg_normalize.replaygain:
            # Only the filter measurements are needed. Never encode a
            # temporary file or apply output container restrictions.
            for label in output_labels:
                cmd.extend(["-map", label])
            cmd.extend(["-f", "null", "-"])
            runner = CommandRunner(dry=self.ffmpeg_normalize.dry_run)
            yield from runner.run_ffmpeg_command(cmd)
            if not self.ffmpeg_normalize.dry_run:
                self._set_second_pass_stats(runner.get_output(), streams_to_normalize)
            return

        # get the target output stream types depending on the options
        output_stream_types: list[Literal["audio", "video", "subtitle"]] = ["audio"]
        if self._can_write_output_video():
            output_stream_types.append("video")
        if not self.ffmpeg_normalize.subtitle_disable:
            output_stream_types.append("subtitle")

        all_audio_streams = list(self.streams["audio"].values())

        # Determine which streams to passthrough
        if self.ffmpeg_normalize.keep_other_audio and (
            self.ffmpeg_normalize.audio_streams is not None
            or self.ffmpeg_normalize.audio_default_only
        ):
            streams_to_passthrough = [
                s for s in all_audio_streams if s not in streams_to_normalize
            ]
        else:
            streams_to_passthrough = []

        # map metadata, only if needed
        if self.ffmpeg_normalize.metadata_disable:
            cmd.extend(["-map_metadata", "-1"])
        else:
            # map global metadata
            cmd.extend(["-map_metadata", "0"])
            # map per-stream metadata (e.g. language tags)
            for stream_type in output_stream_types:
                stream_key = stream_type[0]
                if stream_type not in self.streams:
                    continue
                if stream_type == "audio":
                    # output audio is the normalized streams, then the
                    # passthrough ones, which need not be the first input
                    # streams, so take the tags from the stream itself
                    for idx, audio_stream in enumerate(
                        streams_to_normalize + streams_to_passthrough
                    ):
                        cmd.extend(
                            [
                                f"-map_metadata:s:a:{idx}",
                                f"0:s:{audio_stream.stream_id}",
                            ]
                        )
                    reset_encoder = _needs_encoder_tag_reset(self.input_info)
                    for idx, audio_stream in enumerate(streams_to_normalize):
                        if reset_encoder:
                            cmd.extend([f"-metadata:s:a:{idx}", "encoder="])
                        # A re-encoded stream no longer matches its old statistics.
                        for tag in _get_statistics_tags(
                            self.input_info, audio_stream.stream_id
                        ):
                            cmd.extend([f"-metadata:s:a:{idx}", f"{tag}="])
                    continue
                for idx, _ in enumerate(self.streams[stream_type].items()):
                    cmd.extend(
                        [
                            f"-map_metadata:s:{stream_key}:{idx}",
                            f"0:s:{stream_key}:{idx}",
                        ]
                    )

        # map chapters if needed
        if self.ffmpeg_normalize.chapters_disable:
            cmd.extend(["-map_chapters", "-1"])
        else:
            cmd.extend(["-map_chapters", "0"])

        # collect all '-map' and codecs needed for output video based on input video
        if self.streams["video"]:
            if self._can_write_output_video():
                for s in self.streams["video"].keys():
                    cmd.extend(["-map", f"0:{s}"])
                # set codec (copy by default)
                cmd.extend(["-c:v", self.ffmpeg_normalize.video_codec])
            else:
                if not self.ffmpeg_normalize.video_disable:
                    _logger.warning(
                        f"The chosen output format {self._output_container} does not support video/cover art. It will be disabled."
                    )

        # ... and map the output of the normalization filters
        for ol in output_labels:
            cmd.extend(["-map", ol])

        # ... and map passthrough audio streams (copy without normalization)
        for stream in streams_to_passthrough:
            cmd.extend(["-map", f"0:{stream.stream_id}"])

        # Track output audio stream index for codec assignment
        output_audio_idx = 0

        encodings = self._get_stream_encodings(streams_to_normalize)

        # set audio codec for normalized streams
        for audio_stream, encoding in zip(streams_to_normalize, encodings):
            codec = encoding.codec if encoding.codec else audio_stream.get_pcm_codec()
            cmd.extend([f"-c:a:{output_audio_idx}", codec])
            output_audio_idx += 1

        # set audio codec for passthrough streams (always copy)
        for _ in streams_to_passthrough:
            cmd.extend([f"-c:a:{output_audio_idx}", "copy"])
            output_audio_idx += 1

        cmd.extend(
            self._get_disposition_options(streams_to_normalize, streams_to_passthrough)
        )

        # other audio options (if any) - only apply to normalized streams
        if (
            not self.ffmpeg_normalize.match_source
            and self.ffmpeg_normalize.audio_bitrate
            and any(encoding.codec == "libvorbis" for encoding in encodings)
        ):
            # libvorbis takes just a "-b" option, for some reason
            # https://github.com/slhck/ffmpeg-normalize/issues/277
            cmd.extend(["-b", str(self.ffmpeg_normalize.audio_bitrate)])
        else:
            # Only apply to normalized streams
            for idx, encoding in enumerate(encodings):
                if encoding.bitrate:
                    cmd.extend([f"-b:a:{idx}", encoding.bitrate])
        # Only apply to normalized streams
        for idx, encoding in enumerate(encodings):
            if encoding.sample_rate:
                cmd.extend([f"-ar:a:{idx}", str(encoding.sample_rate)])
        if self.ffmpeg_normalize.audio_channels:
            # Only apply to normalized streams
            for idx in range(len(streams_to_normalize)):
                cmd.extend([f"-ac:a:{idx}", str(self.ffmpeg_normalize.audio_channels)])

        # record how each normalized stream was encoded as an ENCODER_SETTINGS
        # tag (a Matroska/WebM convention), so the output documents itself
        if (
            self.ffmpeg_normalize.write_encoder_settings
            and not self.ffmpeg_normalize.metadata_disable
        ):
            for idx, audio_stream in enumerate(streams_to_normalize):
                cmd.extend(
                    [
                        f"-metadata:s:a:{idx}",
                        "ENCODER_SETTINGS="
                        + self._get_encoder_settings(audio_stream, encodings[idx]),
                    ]
                )

        # carry the input bit depth through to the output encoder, if requested
        if self.ffmpeg_normalize.keep_bit_depth:
            for idx, audio_stream in enumerate(streams_to_normalize):
                sample_fmt = audio_stream.get_output_sample_fmt(encodings[idx].codec)
                if sample_fmt is not None:
                    cmd.extend([f"-sample_fmt:a:{idx}", sample_fmt])

        # ... and subtitles
        if not self.ffmpeg_normalize.subtitle_disable:
            for s in self.streams["subtitle"].keys():
                cmd.extend(["-map", f"0:{s}"])
            # copy subtitles
            cmd.extend(["-c:s", "copy"])

        # ... and attachments, which only Matroska can hold
        if self.attachment_streams and self._output_container in (
            "mkv",
            "mka",
            "matroska",
        ):
            for idx, s in enumerate(self.attachment_streams):
                # the muxer needs each attachment's filename and mimetype tags
                cmd.extend(
                    ["-map", f"0:{s}", f"-map_metadata:s:t:{idx}", f"0:s:t:{idx}"]
                )
            cmd.extend(["-c:t", "copy"])

        if self.ffmpeg_normalize.keep_original_audio:
            # Map all original audio streams after normalized and passthrough streams
            for index, _ in enumerate(self.streams["audio"].items()):
                cmd.extend(["-map", f"0:a:{index}"])
                cmd.extend([f"-c:a:{output_audio_idx}", "copy"])
                # the normalized stream already carries the default flag, so
                # drop it from the copy (keeping any other flags, e.g. comment)
                # to avoid players picking the un-normalized original
                cmd.extend([f"-disposition:a:{output_audio_idx}", "-default"])
                # per-stream metadata mapping above turns off ffmpeg's automatic
                # copying of stream tags, so map the copy's tags explicitly
                if not self.ffmpeg_normalize.metadata_disable:
                    cmd.extend(
                        [
                            f"-map_metadata:s:a:{output_audio_idx}",
                            f"0:s:a:{index}",
                        ]
                    )
                output_audio_idx += 1

        # extra options (if any)
        if self.ffmpeg_normalize.extra_output_options:
            cmd.extend(self.ffmpeg_normalize.extra_output_options)

        # output format (if any)
        if self.ffmpeg_normalize.output_format:
            cmd.extend(["-f", self.ffmpeg_normalize.output_format])

        # if dry run, only show sample command
        if self.ffmpeg_normalize.dry_run:
            cmd.append(self.output_file)
            _logger.warning("Dry run used, not actually running second-pass command")
            CommandRunner(dry=True).run_command(cmd)
            yield 100
            return

        is_in_place_overwrite = _is_same_file(self.input_file, self.output_file)
        # an unfinished file must not be left behind, as the next run would skip it
        unfinished_file = (
            None if os.path.lexists(self.output_file) else self.output_file
        )

        temp_file: Union[str, None] = None
        if is_in_place_overwrite:
            # need to create a temporary file because we cannot override
            # the same input file
            output_dir = os.path.dirname(self.output_file) or "."
            fd, temp_file = mkstemp(
                suffix=f".{self.output_ext}",
                prefix=f".{os.path.splitext(os.path.basename(self.output_file))[0]}.",
                dir=output_dir,
            )
            os.close(fd)
            # mkstemp creates the file with mode 0600; keep the input's mode
            copymode(self.input_file, temp_file)
            _logger.debug(
                f"Output file is the same as the input file, "
                f"encoding to temporary file {temp_file} first"
            )
            cmd.append(temp_file)
            unfinished_file = temp_file
        else:
            cmd.append(self.output_file)

        cmd_runner = CommandRunner()
        try:
            yield from cmd_runner.run_ffmpeg_command(cmd)
        except BaseException:  # including Ctrl-C
            if unfinished_file and os.path.isfile(unfinished_file):
                with suppress(OSError):
                    os.remove(unfinished_file)
            raise
        else:
            # for in-place normalization, move the finished temp file over the input
            if temp_file:
                _logger.debug(
                    f"Moving temporary file from {temp_file} to {self.output_file}"
                )
                os.replace(temp_file, self.output_file)

        self._set_second_pass_stats(cmd_runner.get_output(), streams_to_normalize)

    def _set_second_pass_stats(
        self, output: str, streams_to_normalize: list[AudioStream]
    ) -> None:
        """Assign the combined loudnorm output to the measured streams."""
        if self.ffmpeg_normalize.normalization_type == "ebu":
            # ffmpeg does not print the loudnorm stats in filter order, so sort
            # them by filter index, which follows the order of the streams
            parsed_stats = AudioStream.prune_and_parse_loudnorm_output(output)
            ebu_pass_2_stats = [parsed_stats[key] for key in sorted(parsed_stats)]
            # Streams passed through with acopy (e.g. --lower-only or silence)
            # have a known zero gain and produce no loudnorm statistics.
            loudnorm_streams = [
                stream for stream in streams_to_normalize if stream.applied_gain is None
            ]
            if len(ebu_pass_2_stats) == len(loudnorm_streams):
                for audio_stream, stats in zip(loudnorm_streams, ebu_pass_2_stats):
                    audio_stream.set_second_pass_stats(stats)
            else:
                _logger.debug(
                    f"Expected {len(loudnorm_streams)} EBU pass 2 statistics but got {len(ebu_pass_2_stats)}."
                )

        # warn if dynamic == False and any of the second pass stats contain "normalization_type" == "dynamic"
        # (ReplayGain discards the audio of this pass, so its mode does not matter)
        if (
            self.ffmpeg_normalize.dynamic is False
            and not self.ffmpeg_normalize.replaygain
        ):
            for audio_stream in self.streams["audio"].values():
                pass2_stats = audio_stream.get_stats()["ebu_pass2"]
                if pass2_stats is None:
                    continue
                if pass2_stats["normalization_type"] == "dynamic":
                    pass1_stats = audio_stream.get_stats()["ebu_pass1"]

                    reason = ""
                    if pass1_stats is not None:
                        target_level = audio_stream.verification_target_level
                        if target_level is None:
                            target_level = self.ffmpeg_normalize.target_level
                        linear_gain = target_level - pass1_stats["input_i"]
                        estimated_tp = pass1_stats["input_tp"] + linear_gain
                        if pass1_stats["input_lra"] > (
                            lra_target := audio_stream.loudness_range_target
                            or self.ffmpeg_normalize.loudness_range_target
                        ):
                            reason = (
                                f" Reason: the input loudness range ({pass1_stats['input_lra']:.2f} LU) "
                                f"exceeds the target ({lra_target:.2f} LU). "
                                "Consider raising the target loudness range or using "
                                "--keep-loudness-range-target / --keep-lra-above-loudness-range-target."
                            )
                        elif estimated_tp > self.ffmpeg_normalize.true_peak:
                            reason = (
                                f" Reason: the input true peak ({pass1_stats['input_tp']:.2f} dBTP) is too high — "
                                f"after linear gain of {linear_gain:.2f} dB, "
                                f"the estimated true peak would be {estimated_tp:.2f} dBTP, "
                                f"exceeding the target of {self.ffmpeg_normalize.true_peak} dBTP. "
                                + audio_stream.get_true_peak_advice(
                                    pass1_stats, estimated_tp
                                )
                            )
                        elif pass1_stats["input_lra"] == 0:
                            reason = (
                                " Reason: the measured input loudness range is zero; "
                                "the loudnorm filter requires a nonzero measured range for linear normalization. For constant gain, use --linear."
                            )

                    _logger.warning(
                        f"{self.input_file}: You specified linear normalization, but the loudnorm filter "
                        f"reverted to dynamic normalization.{reason}"
                    )

        _logger.debug("Normalization finished")

    def get_stats(self) -> Iterable[LoudnessStatisticsWithMetadata]:
        return (
            audio_stream.get_stats() for audio_stream in self.streams["audio"].values()
        )

    def get_summary(self) -> list[SummaryRow]:
        """
        Return the before/after summary for each analyzed audio stream.

        Streams without any measurement (e.g. streams not selected for
        normalization) are left out, unless the file failed to process.

        Returns:
            list[SummaryRow]: One summary entry per audio stream
        """
        rows = [
            audio_stream.get_summary()
            for audio_stream in self.streams["audio"].values()
        ]
        return [
            row
            for row in rows
            if row["status"] == "error" or row["input_level"] is not None
        ]
