# Using Presets

Presets allow you to save and reuse common configurations for different use cases. Instead of specifying the same options every time, you can create a preset file and reference it with `--preset`.

## Overview

A preset is a JSON file containing a set of ffmpeg-normalize options. When you use `--preset <name>`, the options from the preset file are applied to your command. Any options you specify on the command line take precedence over the preset values.

Presets are stored in a platform-specific configuration directory.

### Linux/macOS

By default:
```
~/.config/ffmpeg-normalize/presets/
```

If you have `XDG_CONFIG_HOME` set:
```
$XDG_CONFIG_HOME/ffmpeg-normalize/presets/
```

### Windows

```
%APPDATA%\ffmpeg-normalize\presets\
```

## Built-in Presets

ffmpeg-normalize comes with six built-in presets:

### `audiobook`

Use `audiobook` to even out the volume across spoken chapters. This example creates a 192 kb/s MP3 for each chapter.

```bash
ffmpeg-normalize chapters --recursive --preset audiobook -c:a libmp3lame -b:a 192k -ar 44100 -ext mp3
```

The preset targets -18 LUFS with a loudness range of 7 LU and a true peak limit of -3.5 dBTP. The example changes the preset's 48 kHz sample rate to 44.1 kHz. Leave out `--batch` so each chapter gets its own adjustment.

If loud peaks trigger a [dynamic mode](normalization-options.md#what-options-should-i-choose-for-the-ebu-r128-filter-what-is-linear-and-dynamic-mode) warning, you can leave the peak limit alone. Let ffmpeg vary the volume to keep chapters close to the target. Using `--linear` preserves the difference between quiet and loud passages but can leave some chapters quieter than others.

The preset measures mono narration as if it played through both stereo channels. A meter without this dual-mono adjustment can read about 3 LU lower.

If you plan to submit to ACX, check the finished files for RMS level, peaks, background noise and format. The preset doesn't remove noise or guarantee acceptance.

### `broadcast`

If your broadcaster asks for -23 LUFS, use `broadcast`. This example also checks that the finished file is within 0.2 LU of the target.

```bash
ffmpeg-normalize program.wav --preset broadcast -o broadcast.wav --verify --verify-loudness-tolerance 0.2
```

The preset uses EBU R128 with a true peak limit of -1 dBTP and a sample rate of 48 kHz. It uses the measured loudness range as the target, within the allowed range of 1 to 50 LU. High peaks can still trigger dynamic mode.

Check the broadcaster's peak tolerance. [Verification](cli-options.md#-verify) allows 0.1 dB above the peak limit by default.

### `night-mode`

Use `night-mode` to reduce sudden jumps in volume between quiet dialogue and loud scenes.

```bash
ffmpeg-normalize movie.mkv --preset night-mode --match-source -o night.mkv
```

The preset uses one-pass dynamic normalization at 48 kHz. It targets -20 LUFS with a true peak limit of -2 dBTP. The 3 LU range target helps narrow the difference between quiet and loud scenes. The actual range can be wider.

All channels change together, so dialogue won't get louder relative to music playing at the same time. Keep the original for listening at full volume. You can't combine this preset with `--linear`.

### `podcast`

Optimized for podcast audio normalization using the [AES recommended standard](https://www.aes.org/technical/documents/AESTD1004_1_15_10.pdf).

- Normalization type: EBU R128
- Target level: -16 LUFS
- Loudness range target: 7.0 LUFS
- True peak: -2.0 dBTP

### `music`

Optimized for music album normalization. Preserves relative loudness between tracks using RMS-based normalization in batch mode for consistent loudness across albums.

- Normalization type: RMS
- Target level: -20.0 dB
- Batch mode: enabled (preserves relative loudness between tracks)

### `streaming-video`

Optimized for video streaming platforms with the standard loudness level for video content.

- Normalization type: EBU R128
- Target level: -14.0 LUFS
- Loudness range target: 7.0 LUFS
- True peak: -2.0 dBTP

## Using Presets

To see all available presets:

```bash
ffmpeg-normalize --list-presets
```

To apply a preset to your files:

```bash
ffmpeg-normalize input.mp3 --preset podcast
```

This will automatically apply all options defined in the `podcast` preset to your command.

CLI options take precedence over preset values. For example, to use the podcast preset but with a different output codec:

```bash
ffmpeg-normalize input.mp3 --preset podcast --audio-codec libmp3lame
```

The `--audio-codec` option will then override the preset's codec choice. Explicit options also take precedence when their value matches the program default. For example, `--preset podcast -t -23` uses -23 LUFS rather than the preset's -16 LUFS.

## Creating Custom Presets

You can create your own presets by creating a JSON file in your presets directory.
A preset file is a simple JSON object with option names as keys and their values:

```json
{
  "normalization-type": "ebu",
  "target-level": -23.0,
  "loudness-range-target": 7.0,
  "true-peak": -2.0,
  "audio-codec": "aac",
  "audio-bitrate": "192k",
  "progress": true
}
```

Use the long form of option names (with hyphens) in presets. Examples:

- `normalization-type` (not `-nt`)
- `target-level` (not `-t`)
- `audio-codec` (not `-c:a`)
- `audio-bitrate` (not `-b:a`)
- `sample-rate` (not `-ar`)
- `audio-channels` (not `-ac`)
- `loudness-range-target` (not `-lrt`)
- `true-peak` (not `-tp`)

Boolean options should be `true` in the JSON:

```json
{
  "progress": true,
  "batch": true
}
```

Note: It's not required to include options that are `false` because they are the default.

Numbers can be given as JSON numbers or as strings (`-16` or `"-16"`). Options that take a list on the command line can be given as JSON arrays, for example `"audio-streams": [1, 2]` or `"extra-output-options": ["-ar", "48000"]`.

### Example: Custom Voice Preset

Create a file `~/.config/ffmpeg-normalize/presets/voice.json`:

```json
{
  "normalization-type": "ebu",
  "target-level": -18.0,
  "loudness-range-target": 4.0,
  "true-peak": -3.0,
  "audio-codec": "libopus",
  "audio-bitrate": "96k",
  "audio-channels": 1,
  "progress": true,
  "verbose": true
}
```

Then use it:

```bash
ffmpeg-normalize voice_recording.wav --preset voice
```

### Example: Custom Streaming Audio Preset

Create a file `~/.config/ffmpeg-normalize/presets/streaming-audio.json`:

```json
{
  "normalization-type": "ebu",
  "target-level": -14.0,
  "loudness-range-target": 7.0,
  "true-peak": -2.0,
  "audio-codec": "aac",
  "audio-bitrate": "192k",
  "progress": true
}
```

This preset normalizes audio to the streaming video standard and encodes it as AAC at 192 kbps.
