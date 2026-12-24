# API

This program has a simple API that can be used to integrate it into other Python programs.

The API docs are [available here](https://htmlpreview.github.io/?https://github.com/slhck/ffmpeg-normalize/blob/master/docs-api/ffmpeg_normalize.html).

## Normalize several files at once

This example normalizes two files in parallel. Each track gets its own volume adjustment, which stays the same throughout the track.

```python
from ffmpeg_normalize import FFmpegNormalize

normalizer = FFmpegNormalize(jobs=2, linear=True, match_source=True)
normalizer.add_media_file("input.mp3", "normalized.mp3")
normalizer.add_media_file("input.flac", "normalized.flac")
normalizer.run_normalization()

for file in normalizer.media_files:
    print(file.input_file, file.status, file.error)
```

- `jobs` defaults to 1 and must be a positive integer. With `batch=True`, this limit applies to both analysis and encoding.
- `linear=True` applies constant gain to each track. It lowers the EBU target if needed to stay below `true_peak`. Add `batch=True` to apply the same gain across files. You can't also set `dynamic=True`.
- `match_source=True` tries to keep each track's codec, sample rate and approximate bitrate. Explicit `audio_codec`, `sample_rate` and `audio_bitrate` values take precedence.

Pass both paths to `add_media_file()`, including the output extension. Only the CLI searches folders with `--recursive` and generates output names.

## Custom Environment Variables

If you need to pass custom environment variables to ffmpeg (e.g., for setting `LD_LIBRARY_PATH` or other runtime configuration), use the `ffmpeg_env` context manager:

```python
import os
from ffmpeg_normalize import FFmpegNormalize, ffmpeg_env

# Create a custom environment with additional variables
custom_env = os.environ.copy()
custom_env["LD_LIBRARY_PATH"] = "/custom/lib/path"

# Run normalization with custom environment
with ffmpeg_env(custom_env):
    normalizer = FFmpegNormalize()
    normalizer.add_media_file("input.mp4", "output.mp4")
    normalizer.run_normalization()
```

The context manager is thread-safe (uses `contextvars`), so concurrent normalizations in different threads can use different environments.

## Before/After Summary

After `run_normalization()`, `get_summary()` returns one entry per audio stream with the input level, output level, output peak and applied gain in dB, along with the file names, stream index and status. `format_summary()` returns the same data as the table printed by `--print-summary`.

```python
from ffmpeg_normalize import FFmpegNormalize

normalizer = FFmpegNormalize(normalization_type="rms", target_level=-20)
normalizer.add_media_file("input.wav", "output.wav")
normalizer.run_normalization()

for row in normalizer.get_summary():
    print(row["input_file"], row["input_level"], row["output_level"], row["gain"])

print(normalizer.format_summary())
```

With `linear=True`, RMS or peak normalization, the summary estimates output levels from the input measurements and gain, even in a dry run.

Values that are not available (for example, EBU output values in a dry run without `linear=True`) are `None`. Pass `print_summary=True` to print the table to stderr at the end of `run_normalization()`.

## Encoded-output Verification

Pass `verify=True` to decode the encoded output and check the effective level and peak ceiling. Set `verify_loudness_tolerance` (default 0.5 dB/LU) and `verify_peak_tolerance` (default 0.1 dB) to adjust the checks.

```python
normalizer = FFmpegNormalize(
    normalization_type="rms",
    target_level=-20,
    verify=True,
    verify_loudness_tolerance=0.5,
    verify_peak_tolerance=0.1,
)
normalizer.add_media_file("input.wav", "output.wav")
normalizer.run_normalization()

for row in normalizer.get_summary():
    print(row["output_source"], row["output_level"])
    if "verification" in row:
        print(row["verification"])
```

Summary rows retain the existing output values and add `output_source`: `calculated`, `filter`, `input` (for skipped files), or `unavailable`. The separate `verification` object contains the encoded `output_stream_id`, measured output values, the expected level and peak ceiling, tolerances, `passed`, and any `errors`.

A verification failure sets the media file's `status` to `error` and records the reason in its `error` attribute. As with encoding failures, `run_normalization()` continues to the next file; API callers must inspect the statuses. Output files are kept. Verification is skipped during dry runs, and is incompatible with ReplayGain or null-device outputs. See the [verification CLI reference](../usage/cli-options.md) for effective-target and stream-selection details.
