# File Input/Output

Here are some examples of how to specify input and output files when using `ffmpeg-normalize`.

## Normalize a folder and its subfolders

Use `--recursive` to normalize an entire music library in one command.

```bash
ffmpeg-normalize Music --recursive --match-source -of out
```

With `--match-source`, `Music/Album/song.mp3` becomes `out/Album/song.mp3` and `Music/Album/song.flac` becomes `out/Album/song.flac`. If the file names are unique without their extensions, you can convert all tracks to FLAC by replacing `--match-source` with `-ext flac`.

Use `-of` to choose the destination (default `normalized`). You can't use `-o` with a folder. You can also put folder and file paths in a text file, one per line, and pass it with `--input-list` and `--recursive`.

**To keep the originals, write to a separate folder.** If the only input is the output folder itself, `--match-source -f` can replace the originals.

The search uses file extensions. It skips hidden files and folders, the output subfolder, links to folders and Windows junctions. It includes links to files. If the search misses a file with an unusual extension, pass its path directly.

The program warns you and skips files that fail the initial checks, such as a video without audio. Naming such a file directly on the command line or in an input list stops the run before normalization starts.

Without `--match-source`, both songs in the example would become `out/Album/song.mkv`. If two outputs would share a path, the program stops before writing either one, even with `-f`. To resolve a conflict, process the inputs separately and give each a different output folder with `-of`. An output can't replace another input, even one that failed the initial checks.

- [`--batch`](album-batch-normalization.md) treats all folders as one album. Run once per album to keep them separate.
- **`--replaygain` changes the original files** throughout the folder tree. It writes tags to supported files and skips other formats.

## Process several files at once

By default, the program processes one file at a time. Use `-j 4` to process up to four at once.

```bash
ffmpeg-normalize Music --recursive --match-source -j 4 -of copies
```

Start with two or four jobs for audio files or when copying the video stream. Try adding jobs up to the number of CPU cores. A slow disk or network drive can limit the speed. If you re-encode video, start with one or two jobs because each encoder may already use several cores.

With progress enabled, you see overall progress and a bar for each active encoding job. File paths in the messages help you identify each job. If encoding one file fails, the others continue.

With `--batch`, analysis finishes before encoding begins. The same job limit applies to both stages.

## Normalize multiple files

Normalize two WAV files and write them to the specified output files with uncompressed PCM WAV as audio codec:

```bash
ffmpeg-normalize file1.wav file2.wav -o file1-normalized.wav file2-normalized.wav
```

!!! tip

    If these are part of an album, you might want to use the [`--batch` option](album-batch-normalization.md) to ensure consistent normalization across all files.

## Where the output is written

By default, `ffmpeg-normalize` writes the normalized file directly to its final destination, just like `ffmpeg` itself does. Versions prior to v1.38.0 used a temporary directory.

Note: if the second pass is interrupted, the destination may be left with a partial or overwritten file.

## Resume an interrupted run

Press Ctrl-C to stop all running jobs. If you interrupt a run or encoding fails, the program tries to remove unfinished files it just created. Repeat the command without `-f` to skip existing files and process the rest.

**Check any files you were overwriting with `-f`.** The program normally writes directly to the destination. If that file already existed, an interruption can leave it incomplete.

With `--batch`, existing outputs stop the run. Choose an empty output folder or use `-f` to overwrite them all. Files that fail `--verify` stay on disk for inspection.

## Overwrite the input file

You can (if you really need to!) also overwrite your input file. Warning, this will destroy data:

```bash
ffmpeg-normalize input.mp4 -o input.mp4 -f
```

In this case, `ffmpeg` cannot read from and write to the same file at once, so the file is first encoded to a temporary file next to the output and then moved over the original once the encode succeeds. The temporary file lives in the same directory as the output, so the move is a fast, atomic rename rather than a copy across filesystems.

## Normalize videos, compress audio

Normalize a number of videos in the current folder and write them to a folder called `normalized`, converting all audio streams to AAC with 192 kBit/s.

```bash
ffmpeg-normalize *.mkv -c:a aac -b:a 192k
```

## Use Windows for multiple files

Windows does not expand wildcards like `*.mkv` automatically. There are several ways to handle multiple files:

### Whole folder

On Windows, use `--recursive` to process a whole folder without relying on wildcard expansion.

### PowerShell (recommended)

Pass all matched files as arguments in a single command:

```powershell
ffmpeg-normalize (Get-ChildItem *.mkv).FullName -c:a aac -b:a 192k
```

This passes all files at once, so options like `--batch` work correctly.

### Input list

Create a text file listing your input files (one per line), then use `--input-list`:

```bat
dir /b *.mkv > filelist.txt
ffmpeg-normalize --input-list filelist.txt -c:a aac -b:a 192k
```

This also passes all files in a single invocation, so `--batch` works correctly.

### CMD loop

```bat
for %i in (*.mkv) do ffmpeg-normalize "%i" -c:a aac -b:a 192k
```

!!! warning

    CMD loops run `ffmpeg-normalize` once per file. This means `--batch` mode will **not** work, because each invocation only sees a single file. Use one of the methods above if you need batch normalization.

## Keep the input format and audio settings

Use `--match-source` to keep an MP4 video with AAC audio in the same format.

```bash
ffmpeg-normalize movie.mp4 --match-source
```

The program copies the video to `normalized/movie.mp4` and re-encodes each normalized audio track. It tries to use the original codec and sample rate and to stay close to the original bitrate. This helps keep compressed files close to their original size. Re-encoding lossy audio such as AAC or MP3 can reduce quality.

To change just the bitrate, set `-b:a`. This example requests 192 kb/s for each AAC track.

```bash
ffmpeg-normalize movie.mp4 --match-source -b:a 192k -o louder.mp4
```

Options you set on the command line or in a preset take precedence. Use `-c:a` to choose the encoder and `-ar` for the sample rate. Setting only `-c:a` still lets the program estimate the bitrate for lossy input. If you change the channel count with `-ac`, the estimated bitrate scales with it.

Use `-ext` or `-o` to change the extension. `-ofmt` sets the format without renaming the file.

The program tests the encoder on a few frames, even in a dry run. If it needs to measure the bitrate, it reads the file again without decoding it. Use `-v` to see which encoder it chose.

- If ffmpeg can't use the original codec in the output format, the program tries alternatives and warns about changes. For DTS or E-AC-3, it tries AC-3 before AAC. If no encoder works, try another format with `-ext mkv` or change the file name you gave with `-o`.
- For lossless input, the program tries to preserve the bit depth and use a lossless codec. A format like MP3 requires lossy encoding.
- For MP3 with a variable bitrate, the program normally chooses a constant bitrate close to the original average.
- If you get a warning about HE-AAC becoming AAC-LC, consider raising the bitrate with `-b:a` to reduce quality loss.
- File size can still change. Vorbis in MKV or WebM can end up smaller, and TrueHD converted to FLAC can get larger.
- The program drops cover art stored as a video stream when writing `.mka` files, even with `--match-source`.

## How the output audio codec is chosen

When you do not pass `-c:a`/`--audio-codec` or `--match-source`, `ffmpeg-normalize` picks the audio codec for you, based on the output container:

- For containers that can store uncompressed audio (such as WAV, MKV, or MOV), it uses **PCM** audio, matching the input bit depth. This is lossless, but produces large files.
- For containers that cannot store PCM (MP3, MP4/M4A, FLAC, MPEG-TS, Ogg, Opus, WebM), it uses the **same default codec that ffmpeg itself would pick for that container**, so you do not have to specify one. For example:

    - `.mp3` → MP3 (`libmp3lame`)
    - `.m4a` / `.mp4` → AAC
    - `.flac` → FLAC
    - `.opus` → Opus (`libopus`)

MPEG-TS output (`.ts`, `.m2t`, `.mts`, `.m2ts`) normally uses MP2, which downmixes surround audio to stereo. To keep 5.1 channels, use `-c:a ac3` or `--match-source`. For Blu-ray PCM, use `-c:a pcm_bluray` with a `.m2ts` output file.

The exact codec is read from your ffmpeg build at runtime rather than hardcoded, so it always matches what plain ffmpeg would do. This means it can differ between builds: for example, on some builds `.ogg` defaults to FLAC rather than Vorbis. To see what your ffmpeg would choose for a given container, run e.g. `ffmpeg -h muxer=flac` and look at the "Default audio codec" line.

You can always override this by setting `-c:a` explicitly, for example `-c:a libvorbis` to force an Ogg Vorbis file. Note that re-encoding to a lossy codec (MP3, AAC, Opus, …) introduces [generation loss](https://en.wikipedia.org/wiki/Generation_loss); to keep your audio lossless, use a PCM-capable container (WAV, MKV) or a lossless codec such as FLAC.

## Create an MP3 file as output

Normalize an MP3 file and write an MP3 file. The codec is chosen automatically (MP3 via `libmp3lame`), but you can specify the encoder and bitrate explicitly to control quality:

```bash
ffmpeg-normalize input.mp3 -c:a libmp3lame -b:a 320k -o output.mp3
```

## Change the output container from the default (MKV)

Normalize many files, keeping PCM audio, but choosing a different container:

```bash
ffmpeg-normalize *.wav -c:a pcm_s16le -ext aif
```
