from __future__ import annotations

import argparse
import codecs

# Import version from package
import importlib.metadata
import json
import locale
import logging
import os
import shlex
import stat
import sys
import textwrap
from io import StringIO
from json.decoder import JSONDecodeError
from typing import NoReturn

from rich.console import Console
from rich.markup import escape
from rich_argparse import RawTextRichHelpFormatter

from ._console import get_console
from ._errors import FFmpegNormalizeError
from ._ffmpeg_normalize import NORMALIZATION_TYPES, FFmpegNormalize
from ._logger import setup_cli_logger
from ._media_file import REPLAYGAIN_EXTS
from ._presets import PresetManager

__version__ = importlib.metadata.version("ffmpeg-normalize")

_logger = logging.getLogger("ffmpeg_normalize.__main__")

# Extensions of the files that --recursive looks for
MEDIA_EXTS = frozenset(
    # audio
    "aac ac3 aif aifc aiff amr ape au caf dff dsf dts eac3 flac m4a m4b mka mp2 "
    "mp3 mpc mpga oga ogg opus ra spx tak tta w64 wav wma wv "
    # video
    "3g2 3gp asf avi divx f4v flv m2ts m4v mkv mov mp4 mpeg mpg mts mxf ogm ogv "
    "rm rmvb ts vob webm wmv wtv".split()
)


def _read_input_list(path: str) -> list[str]:
    """
    Read the input file names listed one per line in a text file.

    Lists made on Windows are often not in the locale encoding: Windows
    PowerShell 5.1 writes UTF-16 with a BOM, and PowerShell 7 and most
    editors write UTF-8. Detect those first and fall back to the locale
    encoding, which is what the file was read as before.
    """
    with open(path, "rb") as f:
        data = f.read()
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode(locale.getpreferredencoding(False))
    with StringIO(text, newline=None) as lines:
        return [line.strip() for line in lines if line.strip()]


def _is_hidden_or_junction(path: str) -> bool:
    """
    Skip hidden entries and Windows junctions. Before Python 3.12, os.walk()
    could follow a junction back to a parent folder.
    """
    if os.path.basename(path).startswith("."):
        return True
    try:
        info = os.lstat(path)
    except OSError:
        return False
    # these attributes only exist on Windows
    hidden = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN
    # stat.IO_REPARSE_TAG_MOUNT_POINT, which is only defined on Windows
    return bool(hidden) or getattr(info, "st_reparse_tag", 0) == 0xA0000003


def _is_same_folder(path: str, other: str) -> bool:
    try:
        return os.path.samefile(path, other)
    except OSError:
        return False


def find_media_files(folder: str, output_folder: str) -> list[str]:
    """
    List files with known media extensions, sorting names within each folder.

    Include links to files. Skip hidden entries, links to folders, Windows
    junctions and the output folder when descending into subfolders.

    Args:
        folder: The folder to search
        output_folder: Destination to exclude from the search

    Returns:
        list: File paths relative to the current directory if folder is relative,
            or absolute paths if folder is absolute
    """

    def warn(e: OSError) -> None:
        _logger.warning(
            f"Skipping a folder that could not be read. {e}. Check the path and permissions."
        )

    media_files = []
    for parent, folders, files in os.walk(folder, onerror=warn):
        # os.walk() only descends into the folders left in this list
        folders[:] = sorted(
            name
            for name in folders
            if not _is_hidden_or_junction(os.path.join(parent, name))
            and not _is_same_folder(os.path.join(parent, name), output_folder)
        )
        media_files.extend(
            os.path.join(parent, name)
            for name in sorted(files)
            if os.path.splitext(name)[1][1:].lower() in MEDIA_EXTS
            and not _is_hidden_or_junction(os.path.join(parent, name))
        )
    return media_files


def _expand_folders(
    inputs: list[str], output_folder: str, replaygain: bool
) -> tuple[list[str], dict[str, str]]:
    """
    Expand input folders into lists of media files.

    Args:
        inputs: Paths of files and folders
        output_folder: The output folder, which is not searched unless it is
            the only input
        replaygain: Only use files that ReplayGain tags can be written to

    Returns:
        tuple: Input paths and a mapping from each discovered file to the
            input folder used to find it. Explicit file paths have no mapping.
    """

    def key(path: str) -> str:
        return os.path.normcase(os.path.abspath(path))

    output_folder = output_folder or os.curdir
    input_files: list[str] = []
    found_in: dict[str, str] = {}
    seen = {key(path) for path in inputs if not os.path.isdir(path)}
    unsupported = 0
    for path in inputs:
        if not os.path.isdir(path):
            input_files.append(path)
            continue
        # the shell expands "*" to the output folder of an earlier run, too
        if len(inputs) > 1 and _is_same_folder(path, output_folder):
            _logger.warning(
                f"Skipping '{path}' because it is the output folder. Use -of to select a different destination."
            )
            continue
        media_files = find_media_files(path, output_folder)
        _logger.info(
            f"{path}: Found {len(media_files)} files with recognized media extensions."
        )
        if not media_files:
            _logger.warning(
                f"No files with recognized media extensions in '{path}'. Try naming a file directly."
            )
        for media_file in media_files:
            ext = os.path.splitext(media_file)[1].lower()
            if replaygain and ext not in REPLAYGAIN_EXTS:
                unsupported += 1
            elif key(media_file) not in seen:
                seen.add(key(media_file))
                input_files.append(media_file)
                found_in[media_file] = path
    if unsupported:
        _logger.warning(
            f"Files skipped because --replaygain cannot tag their format: {unsupported}."
        )
    return input_files, found_in


def _default_output_path(
    input_file: str, output_folder: str, extension: str, input_folder: str | None = None
) -> str:
    """
    Get the output path of an input file without an explicit output name.

    Args:
        input_file: Path to the input file
        output_folder: Folder to write to
        extension: Extension of the output file, without the dot
        input_folder: Root of the folder search, if any. Preserve the path
            relative to this folder.
    """
    if input_folder is None:
        name = os.path.basename(input_file)
    else:
        name = os.path.relpath(input_file, input_folder)
    return os.path.join(output_folder, f"{os.path.splitext(name)[0]}.{extension}")


class HelpFormatter(RawTextRichHelpFormatter):
    """Colored help output that keeps the manual line breaks of the help texts."""

    group_name_formatter = str
    styles = {
        **RawTextRichHelpFormatter.styles,
        "argparse.groups": "bold yellow",
        "argparse.args": "cyan",
        "argparse.metavar": "dark_cyan",
        "argparse.prog": "bold green",
        "argparse.syntax": "bold",
        "argparse.text": "default",
    }


def create_parser(suppress_defaults: bool = False) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ffmpeg-normalize",
        description=textwrap.dedent(
            """\
            ffmpeg-normalize v{} -- command line tool for normalizing audio files
            """.format(__version__)
        ),
        # manually overridden because argparse generates the wrong order of arguments, see:
        # https://github.com/slhck/ffmpeg-normalize/issues/132#issuecomment-662516535
        usage="%(prog)s INPUT [INPUT ...] [-o OUTPUT [OUTPUT ...]] [options]",
        formatter_class=HelpFormatter,
        epilog=textwrap.dedent(
            """\
            The program additionally respects environment variables:

              - `TMP` / `TEMP` / `TMPDIR`
                    Sets the path to the temporary directory in which files are
                    stored before being moved to the final output directory.
                    Only valid for trial encodes with --match-source
                    and when the input file == output file.
                    Note: You need to use full paths.

              - `FFMPEG_PATH`
                    Sets the full path to an `ffmpeg` executable other than
                    the system default.


            Author: Werner Robitza
            License: MIT
            Website / Issues: https://github.com/slhck/ffmpeg-normalize
            """
        ),
    )

    group_io = parser.add_argument_group("File Input/output")
    group_io.add_argument(
        "input",
        nargs="*",
        help="Input media file(s)",
    )
    group_io.add_argument(
        "--input-list",
        type=str,
        help="Path to a text file containing a line-separated list of input files",
    )
    group_io.add_argument(
        "--recursive",
        action="store_true",
        help=textwrap.dedent(
            """\
        Search folders and subfolders for audio and video files. Keep the same
        subfolders under normalized or choose another output folder with -of.
        You can't use -o with a folder.

        The search uses file extensions. It skips hidden files and folders,
        links to folders and the output subfolder. If a file fails the input
        checks, the program warns you and skips it.

        --batch treats all inputs as one album. --replaygain writes tags to the
        original files in all folders searched.
        """
        ),
    )
    group_io.add_argument(
        "-o",
        "--output",
        nargs="+",
        help=textwrap.dedent(
            """\
        Output file names. Will be applied per input file.

        If no output file name is specified for an input file, the output files
        will be written to the default output folder with the name `<input>.<ext>`,
        where `<ext>` is the output extension (see `-ext` option).

        Output paths must be distinct and cannot overwrite another input in the same run,
        even with --force. Normalizing a file in place is allowed.

        Example: ffmpeg-normalize 1.wav 2.wav -o 1n.wav 2n.wav
        """
        ),
    )
    group_io.add_argument(
        "-of",
        "--output-folder",
        type=str,
        help=textwrap.dedent(
            """\
            Output folder (default: `normalized`)

            This folder will be used for input files that have no explicit output
            name specified.
        """
        ),
        default=FFmpegNormalize.DEFAULTS["output_folder"],
    )
    group_io.add_argument(
        "--keep-mtime",
        action="store_true",
        help=textwrap.dedent(
            """\
            Copy the input file's modification time to the output file.

            Only the access and modification times are copied; a file's creation
            time (tracked separately on some operating systems) is not affected.
        """
        ),
    )

    group_general = parser.add_argument_group("General Options")
    group_general.add_argument(
        "-f", "--force", action="store_true", help="Force overwrite existing files"
    )
    group_general.add_argument(
        "-d", "--debug", action="store_true", help="Print debugging output"
    )
    group_general.add_argument(
        "-v", "--verbose", action="store_true", help="Print verbose output"
    )
    group_general.add_argument(
        "-q", "--quiet", action="store_true", help="Only print errors in output"
    )
    group_general.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Do not run normalization, only print what would be done",
    )
    group_general.add_argument(
        "-j",
        "--jobs",
        type=int,
        metavar="N",
        help="Process up to N files at once. N must be a positive integer (default: 1).",
        default=FFmpegNormalize.DEFAULTS["jobs"],
    )
    group_general.add_argument(
        "-pr",
        "--progress",
        action="store_const",
        const=True,
        dest="progress",
        default=None,
        help=textwrap.dedent(
            """\
        Show progress bars for files and streams.

        Enabled by default when stderr is an interactive terminal and
        `--quiet` is not set; disabled otherwise (e.g. in scripts or when
        output is redirected). Use this option to force progress output.
        """
        ),
    )
    group_general.add_argument(
        "--no-progress",
        action="store_const",
        const=False,
        dest="progress",
        help="Do not show progress bars, even in an interactive terminal",
    )
    group_general.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s v{__version__}",
        help="Print version and exit",
    )
    group_general.add_argument(
        "--preset",
        type=str,
        help=textwrap.dedent(
            """\
        Load options from a preset file.

        Preset files are JSON files located in the presets directory.
        The directory location depends on your OS:
        - Linux/macOS: ~/.config/ffmpeg-normalize/presets/
        - Windows: %%APPDATA%%/ffmpeg-normalize/presets/

        Use --list-presets to see available presets.
        CLI options specified on the command line take precedence over preset values.
        """
        ),
    )
    group_general.add_argument(
        "--list-presets",
        action="store_true",
        help="List all available presets and exit",
    )

    group_normalization = parser.add_argument_group("Normalization")
    group_normalization.add_argument(
        "-nt",
        "--normalization-type",
        type=str,
        choices=NORMALIZATION_TYPES,
        help=textwrap.dedent(
            """\
        Normalization type (default: `ebu`).

        EBU normalization performs two passes and normalizes according to EBU
        R128.

        RMS-based normalization brings the input file to the specified RMS
        level.

        Peak normalization brings the signal to the specified peak level.
        """
        ),
        default=FFmpegNormalize.DEFAULTS["normalization_type"],
    )
    group_normalization.add_argument(
        "-t",
        "--target-level",
        type=float,
        help=textwrap.dedent(
            f"""\
        Normalization target level in dB/LUFS (default: {FFmpegNormalize.DEFAULTS["target_level"]}).

        For EBU normalization, it corresponds to Integrated Loudness Target
        in LUFS. The range is -70.0 - -5.0.

        Otherwise, the range is -99 to 0.
        """
        ),
        default=FFmpegNormalize.DEFAULTS["target_level"],
    )
    group_normalization.add_argument(
        "-p",
        "--print-stats",
        action="store_true",
        help="Print loudness statistics for both passes formatted as JSON to stdout. With --linear, ebu_pass2 is null.",
    )
    group_normalization.add_argument(
        "--print-summary",
        action="store_true",
        help=textwrap.dedent(
            """\
        Print a before/after summary table to stderr after processing.

        For each file and audio stream, the table lists the input level, the
        output level, the output peak, the applied gain, and the status. The
        level is the integrated loudness for EBU, the RMS level for RMS, and the
        peak level for peak normalization. Values that are not available are
        shown as `-`. Output values are filter statistics (EBU) or calculated
        from gain (--linear/RMS/peak). Use --verify for separate encoded-output measurements.

        Can be combined with `--print-stats`, which writes JSON to stdout.
        """
        ),
    )
    group_normalization.add_argument(
        "--verify",
        action="store_true",
        help="Measure the encoded output and fail if level or peak checks exceed tolerance. "
        "Skipped during dry runs; incompatible with --replaygain.",
    )
    group_normalization.add_argument(
        "--verify-loudness-tolerance",
        type=float,
        default=FFmpegNormalize.DEFAULTS["verify_loudness_tolerance"],
        help="Allowed deviation from the effective output level in dB/LU (default: 0.5).",
    )
    group_normalization.add_argument(
        "--verify-peak-tolerance",
        type=float,
        default=FFmpegNormalize.DEFAULTS["verify_peak_tolerance"],
        help="Allowed overshoot above the output peak ceiling in dB (default: 0.1).",
    )
    group_normalization.add_argument(
        "--replaygain",
        action="store_true",
        help=textwrap.dedent(
            f"""\
        Write ReplayGain tags to the original file without normalizing.
        This mode updates tags in place. For MP3, it replaces track gain and peak
        regardless of capitalization and preserves album tags.
        Requires EBU normalization. Supports {", ".join(sorted(REPLAYGAIN_EXTS))}.
        Unsupported explicit inputs stop the run before any tags are written.
        Folder searches skip unsupported files.
        """
        ),
    )
    group_normalization.add_argument(
        "--batch",
        action="store_true",
        help=textwrap.dedent(
            """\
        Preserve relative loudness between files (album mode).

        When operating on a group of unrelated files, you usually want all of them at the same
        level. However, a group of music files all from the same album is generally meant to be
        listened to at the relative volumes they were recorded at. In batch mode, all the specified
        files are considered to be part of a single album and their relative volumes are preserved.
        RMS mode targets the average level, reducing the shared gain if needed to avoid sample
        clipping. Peak mode sets the loudest sample across the album to the target level.
        With --lower-only, the shared gain cannot be positive.

        Batch mode works with all normalization types (EBU, RMS, peak).

        For EBU normalization, add --linear to turn every track up or down by
        the same amount.
        """
        ),
    )

    group_normalization.add_argument(
        "--threshold",
        type=float,
        help=textwrap.dedent(
            f"""\
        Skip normalization when a file is already within this many dB/LU of the
        target level (default: {FFmpegNormalize.DEFAULTS["threshold"]}, i.e. disabled).

        When set to a positive value, a file whose measured level is within the
        threshold of the target is considered already normalized and copied
        through unchanged instead of being re-encoded. Its status is reported as
        "skipped" in the `--print-stats` output.

        For EBU normalization, the measured integrated loudness is compared to
        the target level; for peak and RMS, the measured peak/RMS level is used.

        The default of 0 always normalizes. Has no effect in batch or ReplayGain
        mode, or when a pre/post filter or channel downmix is used.
        """
        ),
        default=FFmpegNormalize.DEFAULTS["threshold"],
    )

    group_ebu = parser.add_argument_group("EBU R128 Normalization")
    group_ebu.add_argument(
        "-lrt",
        "--loudness-range-target",
        type=float,
        help=textwrap.dedent(
            f"""\
        EBU Loudness Range Target in LUFS (default: {FFmpegNormalize.DEFAULTS["loudness_range_target"]}).
        Range is 1.0 - 50.0.
        """
        ),
        default=FFmpegNormalize.DEFAULTS["loudness_range_target"],
    )

    group_ebu.add_argument(
        "--keep-loudness-range-target",
        action="store_true",
        help=textwrap.dedent(
            """\
        Keep the input loudness range target to allow for linear normalization.
        """
        ),
    )

    group_ebu.add_argument(
        "--keep-lra-above-loudness-range-target",
        action="store_true",
        help=textwrap.dedent(
            """\
        Keep input loudness range above loudness range target.
        Can be used as an alternative to `--keep-loudness-range-target` to allow for linear normalization.
        """
        ),
    )

    group_ebu.add_argument(
        "-tp",
        "--true-peak",
        type=float,
        help=textwrap.dedent(
            f"""\
        EBU Maximum True Peak in dBTP (default: {FFmpegNormalize.DEFAULTS["true_peak"]}).
        Range is -9.0 - +0.0.
        """
        ),
        default=FFmpegNormalize.DEFAULTS["true_peak"],
    )

    group_ebu.add_argument(
        "--offset",
        type=float,
        help=textwrap.dedent(
            f"""\
        EBU Offset Gain (default: {FFmpegNormalize.DEFAULTS["offset"]}).
        The gain is applied before the true-peak limiter in the first pass only.
        The offset for the second pass will be automatically determined based on the first pass statistics.
        Range is -99.0 - +99.0.
        """
        ),
        default=FFmpegNormalize.DEFAULTS["offset"],
    )

    group_ebu.add_argument(
        "--lower-only",
        action="store_true",
        help=textwrap.dedent(
            """\
        Whether the audio should not increase in loudness.

        If the measured loudness from the first pass is lower than the target
        loudness then normalization will be skipped for the audio source.
        With --linear, the program still lowers a track if its true peak exceeds the limit.

        For EBU normalization, this compares input integrated loudness to the target level.
        For peak normalization, this compares the input peak level to the target level.
        For RMS normalization, this compares the input RMS level to the target level.
        """
        ),
    )

    group_ebu.add_argument(
        "--auto-lower-loudness-target",
        action="store_true",
        help=textwrap.dedent(
            """\
        Automatically lower EBU Integrated Loudness Target to prevent falling
        back to dynamic filtering.

        Makes sure target loudness is lower than measured loudness minus peak
        loudness (input_i - input_tp) by a small amount (0.1 LUFS).
        """
        ),
    )

    group_ebu.add_argument(
        "--dual-mono",
        action="store_true",
        help=textwrap.dedent(
            """\
        Treat mono input files as "dual-mono".

        If a mono file is intended for playback on a stereo system, its EBU R128
        measurement will be perceptually incorrect. If set, this option will
        compensate for this effect. Multi-channel input files are not affected
        by this option.
        """
        ),
    )

    group_ebu.add_argument(
        "--linear",
        action="store_true",
        help=textwrap.dedent(
            """\
        Turn the whole track up or down by the same amount (constant gain). This
        preserves the difference between quiet and loud passages. With --batch,
        the same gain applies to every track.

        If the peaks would be too high, the program lowers the target and tells
        you by how much. It leaves 0.1 dB below the --true-peak limit.

        You can't combine --linear with --dynamic. --linear has no effect with RMS,
        peak or --replaygain. The loudness range options, --offset and
        --auto-lower-loudness-target do not affect the gain.
        """
        ),
    )

    group_ebu.add_argument(
        "--dynamic",
        action="store_true",
        help=textwrap.dedent(
            """\
        Force dynamic normalization mode.

        Instead of applying linear EBU R128 normalization, choose a dynamic
        normalization. This is not usually recommended.

        Dynamic mode will automatically change the sample rate to 192 kHz. Use
        -ar/--sample-rate to specify a different output sample rate.
        """
        ),
    )

    group_stream_selection = parser.add_argument_group("Audio Stream Selection")
    group_stream_selection.add_argument(
        "-as",
        "--audio-streams",
        type=str,
        help=textwrap.dedent(
            """\
        Select specific audio streams to normalize by stream index (comma-separated).
        Example: --audio-streams 0,2 will normalize only streams 0 and 2.

        By default, all audio streams are normalized.
        """
        ),
    )
    group_stream_selection.add_argument(
        "--audio-default-only",
        action="store_true",
        help=textwrap.dedent(
            """\
        Only normalize audio streams with the 'default' disposition flag.
        This is useful for files with multiple audio tracks where only the main track
        should be normalized (e.g., keeping commentary tracks unchanged).
        """
        ),
    )
    group_stream_selection.add_argument(
        "--keep-other-audio",
        action="store_true",
        help=textwrap.dedent(
            """\
        Keep non-selected audio streams in the output file (copy without normalization).
        Only applies when --audio-streams or --audio-default-only is used.

        By default, only selected streams are included in the output.
        """
        ),
    )

    group_acodec = parser.add_argument_group("Audio Encoding")
    group_acodec.add_argument(
        "-c:a",
        "--audio-codec",
        type=str,
        help=textwrap.dedent(
            """\
        Audio codec to use for output files.
        See `ffmpeg -encoders` for a list.

        Will use PCM audio with input stream bit depth by default. For output
        containers that cannot store PCM (e.g. MP3, FLAC, Opus), the codec that
        ffmpeg uses by default for that container is chosen automatically, so
        you usually do not need to set this.
        """
        ),
    )
    group_acodec.add_argument(
        "-b:a",
        "--audio-bitrate",
        type=str,
        help=textwrap.dedent(
            """\
        Audio bitrate in bits/s, or with K suffix.

        If not specified, will use codec default.
        """
        ),
    )
    group_acodec.add_argument(
        "--match-source",
        action="store_true",
        help=textwrap.dedent(
            """\
        Keep the input extension and try to match each track's codec, sample
        rate and bitrate. Re-encoding audio such as MP3 or AAC can reduce
        quality. If the program chooses a different codec, it warns you.

        Options you set on the command line or in a preset take priority (-c:a,
        -b:a, -ar, -ext, -o and -ofmt). With --replaygain, this option has no
        effect.
        """
        ),
    )
    group_acodec.add_argument(
        "-ar",
        "--sample-rate",
        type=str,
        help=textwrap.dedent(
            """\
        Audio sample rate to use for output files in Hz.

        Will use input sample rate by default, except for EBU normalization,
        which will change the input sample rate to 192 kHz.
        """
        ),
    )
    group_acodec.add_argument(
        "-ac",
        "--audio-channels",
        type=int,
        help=textwrap.dedent(
            """\
        Set the number of audio channels.
        If not specified, the input channel layout will be used.
        """
        ),
    )
    group_acodec.add_argument(
        "-koa",
        "--keep-original-audio",
        action="store_true",
        help="Copy original, non-normalized audio streams to output file",
    )
    group_acodec.add_argument(
        "--keep-bit-depth",
        action=argparse.BooleanOptionalAction,
        help=textwrap.dedent(
            """\
        Carry the detected input bit depth through to the output encoder
        (default: enabled).

        By default, the matching output sample format is set for the chosen
        encoder (e.g. FLAC), so you do not need to pass it via
        `-e`/`--extra-output-options` yourself. Use `--no-keep-bit-depth` to let
        the encoder pick its own sample format instead.

        The chosen sample format is constrained to what the encoder supports.
        ffmpeg has no 24-bit sample format, so 24-bit audio is carried in the
        32-bit `s32` format. Floating-point sources are left to the encoder.
        """
        ),
        default=FFmpegNormalize.DEFAULTS["keep_bit_depth"],
    )
    group_acodec.add_argument(
        "-prf",
        "--pre-filter",
        type=str,
        help=textwrap.dedent(
            """\
        Add an audio filter chain before applying normalization.
        Multiple filters can be specified by comma-separating them.
        """
        ),
    )
    group_acodec.add_argument(
        "-pof",
        "--post-filter",
        type=str,
        help=textwrap.dedent(
            """\
        Add an audio filter chain after applying normalization.
        Multiple filters can be specified by comma-separating them.

        For EBU, the filter will be applied during the second pass.
        """
        ),
    )

    group_vcodec = parser.add_argument_group("Other Encoding Options")
    group_vcodec.add_argument(
        "-vn",
        "--video-disable",
        action="store_true",
        help="Do not write video streams to output",
    )
    group_vcodec.add_argument(
        "-c:v",
        "--video-codec",
        type=str,
        help=textwrap.dedent(
            """\
        Video codec to use for output files (default: 'copy').
        See `ffmpeg -encoders` for a list.

        Will attempt to copy video codec by default.
        """
        ),
        default=FFmpegNormalize.DEFAULTS["video_codec"],
    )
    group_vcodec.add_argument(
        "-sn",
        "--subtitle-disable",
        action="store_true",
        help="Do not write subtitle streams to output",
    )
    group_vcodec.add_argument(
        "-mn",
        "--metadata-disable",
        action="store_true",
        help="Do not write metadata to output",
    )
    group_vcodec.add_argument(
        "-cn",
        "--chapters-disable",
        action="store_true",
        help="Do not write chapters to output",
    )
    group_vcodec.add_argument(
        "--write-encoder-settings",
        action="store_true",
        help=textwrap.dedent(
            """\
        Write the effective encoder settings as an ENCODER_SETTINGS tag on each
        normalized audio stream.

        The tag holds an ffmpeg-command-equivalent string with the audio codec,
        the bitrate, sample rate and channel count (when set), the normalization
        filter including the measured loudnorm values, and any
        `-e`/`--extra-output-options` appended verbatim (these are not
        audio-scoped, so an unrelated option passed there also ends up in the
        tag). Extra input options are demuxer settings and are not included.

        This is a Matroska/WebM tag convention; other containers may store it
        differently. Has no effect together with `--metadata-disable`.
        """
        ),
    )

    group_format = parser.add_argument_group("Input/Output options")
    group_format.add_argument(
        "-ei",
        "--extra-input-options",
        type=str,
        help=textwrap.dedent(
            """\
        Extra input options list.

        A list of extra ffmpeg command line arguments valid for the input,
        applied before ffmpeg's `-i`.

        You can either use a JSON-formatted list (i.e., a list of
        comma-separated, quoted elements within square brackets), or a simple
        string of space-separated arguments.

        If JSON is used, you need to wrap the whole argument in quotes to
        prevent shell expansion and to preserve literal quotes inside the
        string. If a simple string is used, you need to specify the argument
        with `-e=`.

        Examples: `-e '[ "-f", "mpegts" ]'` or `-e="-f mpegts"`
        """
        ),
    )
    group_format.add_argument(
        "-e",
        "--extra-output-options",
        type=str,
        help=textwrap.dedent(
            """\
        Extra output options list.

        A list of extra ffmpeg command line arguments.

        You can either use a JSON-formatted list (i.e., a list of
        comma-separated, quoted elements within square brackets), or a simple
        string of space-separated arguments.

        If JSON is used, you need to wrap the whole argument in quotes to
        prevent shell expansion and to preserve literal quotes inside the
        string. If a simple string is used, you need to specify the argument
        with `-e=`.

        Examples: `-e '[ "-vbr", "3" ]'` or `-e="-vbr 3"`
        """
        ),
    )
    group_format.add_argument(
        "-ofmt",
        "--output-format",
        type=str,
        help=textwrap.dedent(
            """\
        Media format to use for output file(s).
        See 'ffmpeg -formats' for a list.

        If not specified, the format will be inferred by ffmpeg from the output
        file name. If the output file name is not explicitly specified, the
        extension will govern the format (see '--extension' option).
        """
        ),
    )
    group_format.add_argument(
        "-ext",
        "--extension",
        type=str,
        help=textwrap.dedent(
            """\
        Output file extension to use for output files that were not explicitly
        specified. (Default: `mkv`, or the input extension with --match-source)
        """
        ),
        default=FFmpegNormalize.DEFAULTS["extension"],
    )
    if suppress_defaults:
        for action in parser._actions:
            action.default = argparse.SUPPRESS
    return parser


def main() -> None:
    parser = create_parser(suppress_defaults=True)
    explicit_args = parser.parse_args()
    cli_args = create_parser().parse_args([])
    vars(cli_args).update(vars(explicit_args))
    setup_cli_logger(arguments=cli_args)

    def error(message: object) -> NoReturn:
        if _logger.getEffectiveLevel() == logging.DEBUG:
            _logger.error(f"FFmpegNormalizeError: {message}")
        else:
            _logger.error(message)
        sys.exit(1)

    # Handle --list-presets
    preset_manager = PresetManager()
    if cli_args.list_presets:
        console = Console(highlight=False)
        presets_with_source = preset_manager.get_presets_with_source()
        if presets_with_source:
            console.print("[bold]Available presets:[/bold]")
            for preset_name, source in presets_with_source:
                source_label = (
                    "[cyan](user)[/cyan]"
                    if source == "user"
                    else "[dim](builtin)[/dim]"
                )
                console.print(
                    f"  - [green]{escape(preset_name)}[/green] {source_label}"
                )
        else:
            console.print("No presets found.")
        console.print()
        console.print(
            f"User presets directory: [bold]{escape(str(preset_manager.presets_dir))}[/bold]",
            soft_wrap=True,
        )
        console.print("Place custom .json preset files in this directory.")
        sys.exit(0)

    extension_given = "extension" in vars(explicit_args)

    # Load and apply preset if specified
    if cli_args.preset:
        try:
            preset_data = preset_manager.load_preset(cli_args.preset)
            _logger.debug(f"Loaded preset '{cli_args.preset}': {preset_data}")
            preset_manager.merge_preset_with_args(
                preset_data, cli_args, set(vars(explicit_args)), parser
            )
            extension_given = extension_given or "extension" in preset_data
            # the preset may set verbose, quiet or debug
            setup_cli_logger(arguments=cli_args)
            _logger.info(f"Applied preset '{cli_args.preset}'")
        except (FileNotFoundError, json.JSONDecodeError, ValueError) as e:
            error(str(e))

    def _split_options(opts: str) -> list[str]:
        """
        Parse extra options (input or output) into a list.

        Args:
            opts: String of options

        Returns:
            list: List of options
        """
        if not opts:
            return []
        try:
            if opts.startswith("["):
                try:
                    ret = [str(s) for s in json.loads(opts)]
                except JSONDecodeError:
                    ret = shlex.split(opts)
            else:
                ret = shlex.split(opts)
        except Exception as e:
            error(f"Could not parse extra_options: {e}")
        return ret

    # accept "-ext .flac" as well as "-ext flac"
    cli_args.extension = cli_args.extension.lstrip(".")

    # parse extra options
    extra_input_options = _split_options(cli_args.extra_input_options)
    extra_output_options = _split_options(cli_args.extra_output_options)

    # parse audio streams selection
    audio_streams = None
    if cli_args.audio_streams:
        try:
            audio_streams = [int(s.strip()) for s in cli_args.audio_streams.split(",")]
        except ValueError:
            error("Invalid audio stream indices. Must be comma-separated integers.")

    # validate stream selection options
    if cli_args.audio_default_only and cli_args.audio_streams:
        error("Cannot use both --audio-default-only and --audio-streams together.")

    # Show progress bars by default only in interactive terminals, so that
    # scripts and redirected output are not cluttered with them.
    # A preset may enable them too, but only --progress on the command line
    # forces them for non-interactive or quiet runs.
    progress = cli_args.progress
    if progress is None or (progress and "progress" not in vars(explicit_args)):
        progress = sys.stderr.isatty() and not cli_args.quiet

    try:
        ffmpeg_normalize = FFmpegNormalize(
            normalization_type=cli_args.normalization_type,
            target_level=cli_args.target_level,
            print_stats=cli_args.print_stats,
            print_summary=cli_args.print_summary,
            threshold=cli_args.threshold,
            loudness_range_target=cli_args.loudness_range_target,
            keep_loudness_range_target=cli_args.keep_loudness_range_target,
            keep_lra_above_loudness_range_target=cli_args.keep_lra_above_loudness_range_target,
            true_peak=cli_args.true_peak,
            offset=cli_args.offset,
            lower_only=cli_args.lower_only,
            auto_lower_loudness_target=cli_args.auto_lower_loudness_target,
            dual_mono=cli_args.dual_mono,
            dynamic=cli_args.dynamic,
            audio_codec=cli_args.audio_codec,
            audio_bitrate=cli_args.audio_bitrate,
            sample_rate=cli_args.sample_rate,
            audio_channels=cli_args.audio_channels,
            keep_original_audio=cli_args.keep_original_audio,
            pre_filter=cli_args.pre_filter,
            post_filter=cli_args.post_filter,
            video_codec=cli_args.video_codec,
            video_disable=cli_args.video_disable,
            subtitle_disable=cli_args.subtitle_disable,
            metadata_disable=cli_args.metadata_disable,
            chapters_disable=cli_args.chapters_disable,
            write_encoder_settings=cli_args.write_encoder_settings,
            extra_input_options=extra_input_options,
            extra_output_options=extra_output_options,
            output_format=cli_args.output_format,
            extension=cli_args.extension,
            dry_run=cli_args.dry_run,
            progress=progress,
            replaygain=cli_args.replaygain,
            batch=cli_args.batch,
            audio_streams=audio_streams,
            audio_default_only=cli_args.audio_default_only,
            keep_other_audio=cli_args.keep_other_audio,
            keep_mtime=cli_args.keep_mtime,
            keep_bit_depth=cli_args.keep_bit_depth,
            verify=cli_args.verify,
            verify_loudness_tolerance=cli_args.verify_loudness_tolerance,
            verify_peak_tolerance=cli_args.verify_peak_tolerance,
            linear=cli_args.linear,
            match_source=cli_args.match_source,
            jobs=cli_args.jobs,
        )
    except FFmpegNormalizeError as e:
        error(e)

    # Collect input files from positional args and --input-list
    input_files = list(cli_args.input) if cli_args.input else []
    if cli_args.input_list:
        try:
            input_files.extend(_read_input_list(cli_args.input_list))
        except FileNotFoundError:
            error(f"Input list file '{cli_args.input_list}' does not exist")
        except OSError as e:
            error(f"Could not read input list '{cli_args.input_list}': {e.strerror}")
        except UnicodeDecodeError:
            error(
                f"Could not decode input list '{cli_args.input_list}'. "
                "Save the file as UTF-8 or UTF-16 with a byte order mark."
            )

    if not input_files:
        parser.print_usage(sys.stderr)
        _logger.error(
            "No input files specified. Use positional arguments or --input-list."
        )
        get_console().print(
            "Run [bold cyan]ffmpeg-normalize --help[/bold cyan] to see all options."
        )
        sys.exit(1)

    # Expand folder inputs before assigning output paths.
    found_in: dict[str, str] = {}
    folders = [path for path in input_files if os.path.isdir(path)]
    if folders:
        names = ", ".join(f"'{folder}'" for folder in folders)
        if not cli_args.recursive:
            error(f"Use --recursive to search these folders: {names}.")
        if cli_args.output:
            error(
                f"Cannot use -o/--output with a folder ({names}). "
                "Choose the output folder with -of/--output-folder."
            )
        input_files, found_in = _expand_folders(
            input_files, cli_args.output_folder, cli_args.replaygain
        )
        if not input_files:
            error(
                f"No media files to process in {names}. Check the folders and file formats."
            )

    if (
        not cli_args.replaygain
        and cli_args.output
        and len(input_files) > len(cli_args.output)
    ):
        _logger.warning(
            "There are more input files than output file names given. "
            "Please specify one output file name per input file using -o <output1> <output2> ... "
            "Will apply default file naming for the remaining ones."
        )

    # Validate all input files upfront before processing
    _logger.debug("Validating all input files before processing...")
    validation_errors = FFmpegNormalize.validate_input_files(
        [input_file for input_file in input_files if input_file not in found_in]
    )
    if validation_errors:
        _logger.error("Validation failed for the following files:")
        for err in validation_errors:
            _logger.error(f"  - {err}")
        error(
            f"Validation failed for {len(validation_errors)} file(s). "
            "Please fix the issues above and try again."
        )

    # Skip invalid files from a folder search. Explicit inputs must all pass validation.
    unusable: set[str] = set()
    if found_in:
        for input_file in found_in:
            for err in FFmpegNormalize.validate_input_files([input_file]):
                _logger.warning(f"Skipping input: {err}")
                unusable.add(input_file)
        input_files = [path for path in input_files if path not in unusable]
        if not input_files:
            error("No usable media files remain. Check the warnings for each file.")

    output_files: list[str] = []
    for index, input_file in enumerate(input_files):
        if cli_args.replaygain:
            output_files.append(input_file)
            continue
        if cli_args.output is not None and index < len(cli_args.output):
            if cli_args.output_folder and cli_args.output_folder != "normalized":
                _logger.warning(
                    f"Output folder {cli_args.output_folder} is ignored for "
                    f"input file {input_file}"
                )
            output_file = cli_args.output[index]
            output_dir = os.path.dirname(output_file)
            if output_dir != "" and not os.path.isdir(output_dir):
                error(f"Output file path {output_dir} does not exist")
        else:
            extension = cli_args.extension
            if ffmpeg_normalize.match_source and not extension_given:
                extension = os.path.splitext(input_file)[1][1:] or extension
            output_file = _default_output_path(
                input_file,
                cli_args.output_folder,
                extension,
                found_in.get(input_file),
            )
        output_files.append(output_file)

    try:
        if not cli_args.replaygain:
            # the skipped files must not be overwritten either
            FFmpegNormalize.validate_output_files(
                [*input_files, *sorted(unusable)], output_files
            )
    except FFmpegNormalizeError as e:
        if found_in:
            error(
                f"{e} Process conflicting inputs separately with different output folders (-of)."
            )
        error(e)

    # in batch mode, the gain of each file depends on all files, so skipping
    # existing outputs would silently change the gain of the remaining ones
    if cli_args.batch and not cli_args.force and not cli_args.replaygain:
        existing = [
            output_file
            for output_file in output_files
            if os.path.exists(output_file)
            and os.path.realpath(output_file) != os.path.realpath(os.devnull)
        ]
        if existing:
            error(
                "Batch mode needs to process all files together, but these "
                f"output files already exist: {', '.join(existing)}. "
                "Use -f to overwrite them."
            )

    for input_file, output_file in zip(input_files, output_files):
        if (
            os.path.exists(output_file)
            # the null device always exists, but writing to it is harmless
            and os.path.realpath(output_file) != os.path.realpath(os.devnull)
            and not cli_args.force
            and not cli_args.replaygain
        ):
            _logger.warning(
                f"Output file '{output_file}' already exists, skipping. Use -f to force overwriting."
            )
            continue

        if not os.path.exists(input_file):
            _logger.warning(f"Input file '{input_file}' does not exist, skipping")
            continue

        if not os.path.isfile(input_file):
            _logger.warning(f"Input file '{input_file}' is not a file, skipping")
            continue

        output_dir = os.path.dirname(output_file)
        if output_dir and not cli_args.dry_run and not cli_args.replaygain:
            try:
                os.makedirs(output_dir, exist_ok=True)
            except OSError as e:
                error(
                    f"Could not create the output folder: {e}. Check the path and permissions or choose another folder with -of."
                )

        try:
            ffmpeg_normalize.add_media_file(input_file, output_file)
        except FFmpegNormalizeError as e:
            error(e)

    try:
        ffmpeg_normalize.run_normalization()
    except FFmpegNormalizeError as e:
        error(e)

    # Report per-file failures and exit non-zero if any file failed to process.
    # Files that were skipped because they were already at the target level are
    # not errors and do not affect the exit code.
    failed_files = [
        media_file
        for media_file in ffmpeg_normalize.media_files
        if media_file.status == "error"
    ]
    if failed_files:
        # The individual errors were already logged when each file failed
        _logger.error(
            f"{len(failed_files)} of {len(ffmpeg_normalize.media_files)} file(s) "
            "failed to process: "
            + ", ".join(media_file.input_file for media_file in failed_files)
        )
        if not cli_args.debug:
            get_console().print(
                "[dim]Re-run with [bold]--debug[/bold] to see the full ffmpeg "
                "output. Please include it when reporting a bug at "
                "https://github.com/slhck/ffmpeg-normalize/issues[/dim]",
                soft_wrap=True,
            )
        sys.exit(1)


if __name__ == "__main__":
    main()
