"""Select audio encoders and rates for ``match_source``."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from ._cmd_utils import (
    PCM_INCOMPATIBLE_EXTS,
    PCM_INCOMPATIBLE_FORMATS,
    CommandRunner,
    _resolve_encoder_for_codec,
    get_muxer_default_audio_encoder,
    supports_pcm_codec,
)
from ._errors import FFmpegNormalizeError
from ._jobs import add_file_name

if TYPE_CHECKING:
    from ._media_file import MediaFile
    from ._streams import AudioStream

_logger = logging.getLogger(__name__)
_logger.addFilter(add_file_name)

# Codecs that store audio without loss. The PCM variants are handled separately.
_LOSSLESS_CODECS = {
    "alac",
    "ape",
    "dsd_lsbf",
    "dsd_lsbf_planar",
    "dsd_msbf",
    "dsd_msbf_planar",
    "flac",
    "mlp",
    "mp4als",
    "shorten",
    "tak",
    "truehd",
    "tta",
    "wavpack",
    "wmalossless",
}
_LOSSY_PCM_CODECS = {"pcm_alaw", "pcm_mulaw", "pcm_vidc"}

# Output formats meant for PCM. ffmpeg would also put e.g. MP3 into a WAV file,
# but few programs can play that.
_PCM_CONTAINERS = {"aif", "aifc", "aiff", "au", "caf", "rf64", "w64", "wav"}
_WMA_CONTAINERS = {"asf", "wma", "wmv"}

# Try AC-3 before AAC for these home theater codecs.
_RECEIVER_CODECS = {"dts", "eac3", "mlp", "truehd"}

# Codecs whose frame headers state the actual bitrate. For others, ffmpeg may
# print a nominal rate (Vorbis) or that of the first frame (MP3 in Matroska).
_CONSTANT_BITRATE_CODECS = {"ac3", "dts", "eac3", "mp2"}

# Bitrate per channel if a lossless stream has to be stored in a lossy codec
_LOSSY_FALLBACK_BITRATE = 160_000

_MPEG1_BITRATES = [32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
_MPEG2_BITRATES = [8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
_MP2_BITRATES = [32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384]
_AC3_BITRATES = [
    *(32, 40, 48, 56, 64, 80, 96, 112, 128, 160),
    *(192, 224, 256, 320, 384, 448, 512, 576, 640),
]

_LAYOUT_CHANNELS = {
    "mono": 1,
    "stereo": 2,
    "downmix": 2,
    "binaural": 2,
    "quad": 4,
    "hexagonal": 6,
    "octagonal": 8,
    "cube": 8,
    "hexadecagonal": 16,
}

_AUDIO_FORMAT_REGEX = re.compile(r"(\d+) Hz, ([^,]+)")


@dataclass
class StreamEncoding:
    """Describe how to encode one normalized audio stream."""

    # None stands for PCM in the input bit depth
    codec: str | None
    bitrate: str | None = None
    sample_rate: int | None = None
    # filter that converts to a channel layout the encoder accepts
    layout_filter: str | None = None


@dataclass
class _SourceInfo:
    """What ffmpeg reports about an input audio stream."""

    codec: str
    description: str
    channels: int | None
    layout: str | None
    lossless: bool
    # Average bitrate in bits/s when the reported value is reliable
    bitrate: int | None
    # Reported bitrate in bits/s, which may be nominal
    nominal_bitrate: int | None


@dataclass
class _TrialResult:
    """Output format of a trial encode."""

    sample_rate: int
    channels: int | None


def _count_channels(layout: str) -> int | None:
    """Return the number of channels of a layout as printed by ffmpeg."""
    name = layout.split("(")[0].strip()
    if name in _LAYOUT_CHANNELS:
        return _LAYOUT_CHANNELS[name]
    if match := re.match(r"(\d+) channels", name):
        return int(match.group(1))
    if re.fullmatch(r"\d+(\.\d+)+", name):
        return sum(int(part) for part in name.split("."))
    return None


def _is_lossless(codec: str) -> bool:
    return codec in _LOSSLESS_CODECS or (
        codec.startswith("pcm_") and codec not in _LOSSY_PCM_CODECS
    )


def _uses_bitrate(encoder: str) -> bool:
    return not _is_lossless(encoder) and not encoder.startswith(("pcm_", "adpcm_"))


def _parse_tags(lines: list[str]) -> dict[str, str]:
    """Parse metadata lines, without the language suffix of Matroska tags."""
    tags: dict[str, str] = {}
    for line in lines:
        if match := re.match(r"([\w-]+?)(?:-[a-z]{3})?\s*: (.*)", line):
            tags.setdefault(match.group(1), match.group(2).strip())
    return tags


def _parse_mkvmerge_bitrate(
    file_tags: dict[str, str], stream_tags: dict[str, str]
) -> int | None:
    """
    Return the bitrate from the statistics tags of mkvmerge, if they are current.

    Other tools copy these tags even if they re-encode the stream (see
    https://github.com/slhck/ffmpeg-normalize/issues/272). They are only used if
    mkvmerge wrote the file itself, at the time given in the tags.
    """

    def digits(value: str) -> str:
        return re.sub(r"\D", "", value)[:14]

    created = digits(file_tags.get("creation_time", ""))
    written = digits(stream_tags.get("_STATISTICS_WRITING_DATE_UTC", ""))
    bitrate = stream_tags.get("BPS", "")
    if (
        "libmatroska" in file_tags.get("encoder", "")
        and created
        and created == written
        and bitrate.isdigit()
        and int(bitrate) > 0
    ):
        return int(bitrate)
    return None


def _parse_source_info(input_info: list[str], stream_id: int) -> _SourceInfo:
    """
    Get the properties of an audio stream from the output of ``ffmpeg -i``.

    Args:
        input_info (list[str]): The stripped output lines about the input
        stream_id (int): The stream ID

    Raises:
        FFmpegNormalizeError: If the codec cannot be determined
    """
    start = None
    for index, line in enumerate(input_info):
        if re.match(rf"Stream #0:{stream_id}\D.*?Audio: \w", line):
            start = index
            break
    if start is None:
        raise FFmpegNormalizeError(
            f"--match-source: Cannot identify the codec for audio stream {stream_id}. Try again without --match-source."
        )

    stream_lines = [input_info[start]]
    for line in input_info[start + 1 :]:
        if line.startswith("Stream #"):
            break
        stream_lines.append(line)
    file_lines = []
    for line in input_info:
        if line.startswith(("Duration:", "Stream #")):
            break
        file_lines.append(line)

    audio = stream_lines[0].split("Audio: ", 1)[1]
    codec = re.split(r"\W", audio, maxsplit=1)[0]
    description = audio.split(", ")[0]
    format_match = _AUDIO_FORMAT_REGEX.search(audio)
    layout = format_match.group(2).strip() if format_match else None
    bitrate_match = re.search(r"(\d+) kb/s", audio)
    reported = int(bitrate_match.group(1)) * 1000 if bitrate_match else None

    accurate = _parse_mkvmerge_bitrate(
        _parse_tags(file_lines), _parse_tags(stream_lines[1:])
    )
    # MP4 packet sizes let ffmpeg report an average, rounded to kb/s.
    is_mp4 = any(re.match(r"Input #0, mov,", line) for line in input_info)
    if reported and (is_mp4 or codec in _CONSTANT_BITRATE_CODECS):
        accurate = reported

    return _SourceInfo(
        codec=codec,
        description=description,
        channels=_count_channels(layout) if layout else None,
        layout=layout,
        lossless=_is_lossless(codec) or "DTS-HD MA" in description,
        bitrate=accurate,
        nominal_bitrate=reported,
    )


def _measure_bitrates(media_file: MediaFile, stream_ids: list[int]) -> dict[int, int]:
    """
    Measure the average bitrate of audio streams by adding up their packet sizes.

    This reads the whole file once, but does not decode it. It is skipped if the
    input options repeat the input, possibly forever, or slow down reading.

    Returns:
        dict[int, int]: Bitrate in bits/s by stream ID, where it could be measured
    """
    settings = media_file.ffmpeg_normalize
    if {"-stream_loop", "-re", "-readrate"} & set(settings.extra_input_options or []):
        return {}
    _logger.info(
        f"{media_file.input_file}: Measuring average audio bitrate for stream IDs {stream_ids}."
    )
    cmd = [settings.ffmpeg_exe, "-hide_banner", "-v", "error"]
    cmd.extend(settings.extra_input_options or [])
    cmd.extend(["-i", media_file.input_file])
    for stream_id in stream_ids:
        cmd.extend(["-map", f"0:{stream_id}"])
    cmd.extend(["-c", "copy", "-f", "framecrc", "-"])
    time_bases: dict[int, float] = {}
    sizes: dict[int, int] = {}
    durations: dict[int, int] = {}
    first: dict[int, int] = {}
    last: dict[int, int] = {}
    try:
        for line in CommandRunner().iterate_output(cmd):
            if match := re.match(r"#tb (\d+): (\d+)/(\d+)", line):
                index, num, den = (int(value) for value in match.groups())
                time_bases[index] = num / den
            # stream index, dts, pts, duration, size, checksum
            elif match := re.match(
                r"(\d+),\s*(-?\d+),\s*-?\w+,\s*(\d+),\s*(\d+),\s*0x", line
            ):
                index, dts, duration, size = (int(value) for value in match.groups())
                sizes[index] = sizes.get(index, 0) + size
                durations[index] = durations.get(index, 0) + duration
                first.setdefault(index, dts)
                last[index] = dts + duration
    except RuntimeError as e:
        _logger.debug(f"Bitrate measurement failed. {e}")
        return {}

    bitrates: dict[int, int] = {}
    for index, stream_id in enumerate(stream_ids):
        if index not in sizes or index not in time_bases:
            continue
        # Packet durations are rounded in Matroska, so prefer the time from the
        # first to the last packet, unless there are gaps or timestamp jumps.
        span = last[index] - first[index]
        total = durations[index]
        if total and abs(span - total) > 0.1 * total:
            span = total
        seconds = span * time_bases[index]
        if seconds > 0 and sizes[index] > 0:
            bitrates[stream_id] = round(sizes[index] * 8 / seconds)
    return bitrates


def _limit_bitrate(
    encoder: str, bitrate: int, sample_rate: int, channels: int | None
) -> int:
    """
    Fit the bitrate to known encoder limits. For other encoders, keep the
    requested bitrate and let the trial encode test it.

    Args:
        encoder (str): The encoder name
        bitrate (int): The bitrate in bits/s
        sample_rate (int): The output sample rate in Hz
        channels (int | None): The number of output channels, if known
    """
    channels = channels or 2
    table: list[int] | None = None
    lowest, highest = 0, bitrate

    if encoder.startswith(("libmp3lame", "libshine", "mp3")):
        table = _MPEG1_BITRATES if sample_rate >= 32000 else _MPEG2_BITRATES
        if sample_rate < 16000:
            table = [rate for rate in table if rate <= 64]
    elif encoder.startswith(("mp2", "libtwolame")):
        table = _MP2_BITRATES if sample_rate >= 32000 else _MPEG2_BITRATES
    elif encoder.startswith("ac3"):
        table = _AC3_BITRATES
    elif encoder == "libopus":
        lowest, highest = 6000, 256_000 * channels
    elif "aac" in encoder:
        # 6144 bits per channel in a frame of 1024 samples
        highest = 6 * sample_rate * channels
    elif encoder == "libvorbis":
        # ranges that the encoder accepts for all channel counts
        if sample_rate < 16000:
            lowest, highest = 8000, 40_000
        elif sample_rate < 32000:
            lowest, highest = 16_000, 80_000
        elif sample_rate < 44100:
            lowest, highest = 32_000, 160_000
        else:
            lowest, highest = 32_000, 240_000
        lowest, highest = lowest * channels, highest * channels

    if table is not None:
        closest = min(table, key=lambda rate: (abs(rate * 1000 - bitrate), -rate))
        return closest * 1000
    return max(lowest, min(bitrate, highest))


def _try_encoder(
    media_file: MediaFile,
    stream_id: int,
    index: int,
    encoder: str,
    bitrate: int | str | None = None,
    layout_filter: str | None = None,
) -> _TrialResult | None:
    """
    Encode a few frames of a stream to a temporary file.

    This shows whether ffmpeg has the encoder, whether it takes this input, and
    whether the output container can hold the codec. The result has the sample
    rate and channels that ffmpeg picks for the encoder.

    Returns:
        _TrialResult | None: The output format, or None if encoding failed
    """
    settings = media_file.ffmpeg_normalize
    filters = [
        settings.pre_filter,
        f"aformat=channel_layouts={settings.audio_channels}c"
        if settings.audio_channels
        else None,
        # Skip post-filters that could write files during a dry run.
        None if settings.dry_run else settings.post_filter,
        layout_filter,
    ]
    chain = ",".join(item for item in filters if item) or "anull"

    cmd = [settings.ffmpeg_exe, "-hide_banner", "-y"]
    cmd.extend(settings.extra_input_options or [])
    cmd.extend(["-i", media_file.input_file])
    cmd.extend(["-filter_complex", f"[0:{stream_id}]{chain}[out]", "-map", "[out]"])
    cmd.extend(["-map_metadata", "-1", "-map_chapters", "-1", "-frames:a", "5"])
    cmd.extend(["-c:a:0", encoder])
    if bitrate:
        cmd.extend(["-b:a:0", str(bitrate)])
    if settings.sample_rate:
        cmd.extend(["-ar:a:0", str(settings.sample_rate)])
    if settings.output_format:
        cmd.extend(["-f", settings.output_format])
    # Match the final muxer mode and allow experimental encoders.
    output_options = settings.extra_output_options or []
    for option, value in zip(output_options, output_options[1:]):
        if option in ("-strict", "-strict:a", f"-strict:a:{index}"):
            cmd.extend(["-strict", value])
        elif option == "-mpegts_m2ts_mode":
            cmd.extend([option, value])

    with TemporaryDirectory() as temp_dir:
        cmd.append(os.path.join(temp_dir, f"trial.{media_file.output_ext}"))
        try:
            output = CommandRunner().run_command(cmd).get_output()
        except RuntimeError as e:
            _logger.debug(f"Could not encode the test clip with '{encoder}'. {e}")
            return None

    # Players may ignore audio stored as private data in MPEG-TS.
    if "is muxed as a private data stream" in output:
        _logger.debug(
            f"Skipping '{encoder}' because players may not recognize the audio in this format."
        )
        return None

    lines = [line.strip() for line in output.splitlines()]
    for index, line in enumerate(lines):
        if line.startswith("Output #0"):
            lines = lines[index:]
            break
    else:
        return None
    for line in lines:
        if line.startswith("Stream #0:0") and "Audio: " in line:
            if match := _AUDIO_FORMAT_REGEX.search(line):
                return _TrialResult(
                    int(match.group(1)), _count_channels(match.group(2))
                )
    return None


def _get_candidates(
    media_file: MediaFile, stream: AudioStream, info: _SourceInfo
) -> list[str]:
    """List candidate encoders in order of preference for this output format."""
    settings = media_file.ffmpeg_normalize
    if settings.audio_codec:
        return [settings.audio_codec]

    container = (settings.output_format or media_file.output_ext).lower()
    input_ext = os.path.splitext(media_file.input_file)[1][1:].lower()
    same_container = not settings.output_format and container == input_ext
    source_encoder = _resolve_encoder_for_codec(info.codec)

    if container in _PCM_CONTAINERS:
        candidates = [source_encoder] if same_container else []
        return list(dict.fromkeys([*candidates, stream.get_pcm_codec()]))

    takes_pcm = container not in PCM_INCOMPATIBLE_FORMATS | PCM_INCOMPATIBLE_EXTS
    is_pcm = info.codec.startswith("pcm_")
    candidates = []
    if not is_pcm or same_container or supports_pcm_codec(container, info.codec):
        candidates.append(source_encoder)
    if container in _WMA_CONTAINERS:
        candidates.append("wmav2")
    if info.lossless:
        if is_pcm and takes_pcm:
            candidates.append(stream.get_pcm_codec())
        candidates.extend(["flac", "alac"])
    if info.codec in _RECEIVER_CODECS:
        candidates.append("ac3")
    candidates.extend(["aac", "libopus", "libmp3lame", "ac3"])
    if default := get_muxer_default_audio_encoder(container):
        candidates.append(default)
    return list(dict.fromkeys(candidates))


def _choose_encoder(
    media_file: MediaFile, stream: AudioStream, index: int, info: _SourceInfo
) -> tuple[str, str | None, _TrialResult | None]:
    """
    Prefer the first working encoder that preserves the channel count.
    If all reduce it, use the first one that works.

    Returns:
        tuple: The encoder, the channel layout filter it needs, and the format
            of the trial encode. The format is None if an encoder given by the
            user failed, so that the actual run reports the error.

    Raises:
        FFmpegNormalizeError: If no encoder works
    """
    settings = media_file.ffmpeg_normalize
    candidates = _get_candidates(media_file, stream, info)
    channels = settings.audio_channels or info.channels
    # libopus rejects e.g. 5.1(side), which only differs from 5.1 in the names
    # of the surround channels
    base_layout = (info.layout or "").split("(")[0]
    layout_filters: list[str | None] = [None]
    if (
        base_layout != info.layout
        and " " not in base_layout
        and not settings.audio_channels
    ):
        layout_filters.append(f"aformat=channel_layouts={base_layout}")

    best: tuple[str, str | None, _TrialResult] | None = None
    for encoder in candidates:
        for layout_filter in layout_filters:
            result = _try_encoder(
                media_file,
                stream.stream_id,
                index,
                encoder,
                layout_filter=layout_filter,
            )
            if result is not None:
                break
        else:
            continue
        if not channels or not result.channels or result.channels >= channels:
            return encoder, layout_filter, result
        if best is None:
            best = encoder, layout_filter, result

    if best is not None:
        return best
    if settings.audio_codec:
        return settings.audio_codec, None, None
    raise FFmpegNormalizeError(
        f"--match-source: Could not encode audio stream {stream.stream_id} "
        f"({info.description}) in format "
        f"'{settings.output_format or media_file.output_ext}'. "
        "Try another output format, for example -ext mkv or -o output.mkv."
    )


def get_source_encodings(
    media_file: MediaFile, streams: list[AudioStream]
) -> dict[int, StreamEncoding]:
    """
    Choose an encoder, sample rate and bitrate for each selected track.

    Prefer the input codec when the output format supports it.
    Test compatible alternatives when needed. Explicit bitrate and sample
    rate settings take precedence over values inferred from the input.

    Args:
        media_file (MediaFile): The file to normalize
        streams (list[AudioStream]): The streams that will be encoded

    Returns:
        dict[int, StreamEncoding]: Output settings keyed by input stream ID.

    Raises:
        FFmpegNormalizeError: If the input codec is unknown or no automatic
            encoder choice works for the output format.
    """
    settings = media_file.ffmpeg_normalize
    infos: dict[int, _SourceInfo] = {}
    choices: dict[int, tuple[str, str | None, _TrialResult | None]] = {}
    to_measure: list[int] = []
    for index, stream in enumerate(streams):
        stream_id = stream.stream_id
        info = _parse_source_info(media_file.input_info, stream_id)
        infos[stream_id] = info
        choices[stream_id] = _choose_encoder(media_file, stream, index, info)
        if info.codec == "vorbis" and choices[stream_id][0] == "libvorbis":
            # libvorbis maps the nominal bitrate stored in the stream to a quality
            # level. Reuse it to aim for similar quality.
            info.bitrate = info.nominal_bitrate
        if (
            not settings.audio_bitrate
            and not info.lossless
            and info.bitrate is None
            and _uses_bitrate(choices[stream_id][0])
        ):
            to_measure.append(stream_id)
    measured = _measure_bitrates(media_file, to_measure) if to_measure else {}

    encodings: dict[int, StreamEncoding] = {}
    for index, stream in enumerate(streams):
        stream_id = stream.stream_id
        info = infos[stream_id]
        encoder, layout_filter, trial = choices[stream_id]
        channels = trial.channels if trial else settings.audio_channels
        sample_rate = trial.sample_rate if trial else stream.sample_rate

        bitrate: int | None = None
        if not _uses_bitrate(encoder) or settings.audio_bitrate:
            pass
        elif info.lossless:
            if not settings.audio_codec:
                bitrate = _LOSSY_FALLBACK_BITRATE * (channels or 2)
        else:
            bitrate = info.bitrate or measured.get(stream_id) or info.nominal_bitrate
            if bitrate and channels and info.channels:
                bitrate = round(bitrate * channels / info.channels)
        if bitrate:
            bitrate = _limit_bitrate(encoder, bitrate, sample_rate or 48000, channels)
            if trial and not _try_encoder(
                media_file, stream_id, index, encoder, bitrate, layout_filter
            ):
                _logger.warning(
                    f"{media_file.input_file}: --match-source could not encode stream {stream_id} "
                    f"with '{encoder}' at {bitrate} bit/s. Using its default bitrate. Set another rate with -b:a."
                )
                bitrate = None

        encoding = StreamEncoding(
            codec=encoder,
            bitrate=str(bitrate) if bitrate else None,
            sample_rate=settings.sample_rate or sample_rate,
            layout_filter=layout_filter,
        )
        if settings.audio_bitrate and _uses_bitrate(encoder):
            encoding.bitrate = str(settings.audio_bitrate)
        encodings[stream_id] = encoding
        _log_encoding(media_file, stream_id, info, encoding, channels)
    return encodings


def _log_encoding(
    media_file: MediaFile,
    stream_id: int,
    info: _SourceInfo,
    encoding: StreamEncoding,
    channels: int | None,
) -> None:
    """Report the chosen settings, and warn if they differ from the source."""
    settings = media_file.ffmpeg_normalize
    name = f"{media_file.input_file}: Stream {stream_id}, {info.description}"
    chosen = f"'{encoding.codec}'"
    if encoding.bitrate:
        chosen += f" at {encoding.bitrate} bit/s"
    _logger.info(f"{name}: Encoding with {chosen}.")

    same_codec = encoding.codec == _resolve_encoder_for_codec(info.codec) or (
        info.codec.startswith("pcm_") and (encoding.codec or "").startswith("pcm_")
    )
    if not settings.audio_codec and not same_codec:
        output_format = settings.output_format or media_file.output_ext
        _logger.warning(
            f"{name}: --match-source chose {chosen} for '{output_format}'. "
            "To keep the original codec, try a different output format (-ext or -o)."
        )
    if (
        channels
        and info.channels
        and channels < info.channels
        and not settings.audio_channels
        and not settings.pre_filter
        and not settings.post_filter
    ):
        _logger.warning(
            f"{name}: With --match-source, '{encoding.codec}' reduces the channel count from "
            f"{info.channels} to {channels}. Choose another encoder with -c:a to keep more channels."
        )
    if (
        "HE-AAC" in info.description
        and "aac" in (encoding.codec or "")
        and not settings.audio_bitrate
    ):
        _logger.warning(
            f"{name}: With --match-source, encoding HE-AAC as AAC-LC at the same bitrate "
            "can reduce quality. Use -b:a to set a higher bitrate."
        )
