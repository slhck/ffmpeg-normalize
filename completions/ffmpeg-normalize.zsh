#compdef ffmpeg-normalize

_ffmpeg_normalize() {
  local -a args
  local context state line
  typeset -A opt_args

  args=(
    # File Input/Output
    '--recursive[Search subfolders and preserve their paths in the output]'
    '--input-list[Read input list from file]:input list:_files'
    '(-o --output)'{-o,--output}'[Output file names]:output file:_files'
    '(-of --output-folder)'{-of,--output-folder}'[Output folder (default: normalized)]:directory:_files -/'
    '--keep-mtime[Copy the input file modification time to the output file]'

    # General Options
    '(-f --force)'{-f,--force}'[Force overwrite existing files]'
    '(-d --debug)'{-d,--debug}'[Print debugging output]'
    '(-v --verbose)'{-v,--verbose}'[Print verbose output]'
    '(-q --quiet)'{-q,--quiet}'[Only print errors]'
    '(-n --dry-run)'{-n,--dry-run}'[Do not run normalization, only print what would be done]'
    '(-j --jobs)'{-j,--jobs}'[Process up to N files at once]:number of jobs:'
    '--no-progress[Hide progress bars]'
    '--preset[Load a built-in or custom preset]:preset:(audiobook broadcast music night-mode podcast streaming-video)'
    '--list-presets[List available presets and exit]'
    '(-pr --progress)'{-pr,--progress}'[Show progress bar for files and streams]'
    '--version[Print version and exit]'

    # Normalization
    '(-nt --normalization-type)'{-nt,--normalization-type}'[Normalization type]:type:(ebu rms peak)'
    '(-t --target-level)'{-t,--target-level}'[Target level in dB/LUFS]:level:'
    '(-p --print-stats)'{-p,--print-stats}'[Print loudness statistics as JSON]'
    '--print-summary[Print a before/after summary table to stderr]'
    '--verify[Measure and verify the encoded output]'
    '--verify-loudness-tolerance[Allowed output level deviation in dB/LU]:tolerance:'
    '--verify-peak-tolerance[Allowed output peak overshoot in dB]:tolerance:'
    '--replaygain[Write ReplayGain tags]'
    '--batch[Treat all inputs as one album]'
    '--threshold[Skip encoding when all selected tracks are close to the target]:tolerance in dB or LU:'

    # EBU Options
    '(-lrt --loudness-range-target)'{-lrt,--loudness-range-target}'[EBU Loudness Range Target in LUFS]:range:'
    '--keep-loudness-range-target[Keep input loudness range target]'
    '--keep-lra-above-loudness-range-target[Keep input loudness range above target]'
    '--auto-lower-loudness-target[Automatically lower EBU Integrated Loudness Target]'
    '(-tp --true-peak)'{-tp,--true-peak}'[EBU Maximum True Peak in dBTP]:peak:'
    '--offset[EBU Offset Gain]:offset:'
    '--lower-only[Do not increase loudness]'
    '--dual-mono[Treat mono input as dual-mono]'
    '(--dynamic)--linear[Turn the entire track up or down by the same amount]'
    '(--linear)--dynamic[Force dynamic normalization mode]'

    # Audio Encoding
    '(-as --audio-streams)'{-as,--audio-streams}'[Select specific audio streams to normalize]:streams:'
    '--audio-default-only[Only normalize default audio streams]'
    '--keep-other-audio[Keep non-selected audio streams]'
    '(-c:a --audio-codec)'{-c:a,--audio-codec}'[Audio codec]:codec:'
    '(-b:a --audio-bitrate)'{-b:a,--audio-bitrate}'[Audio bitrate]:bitrate:'
    '--match-source[Keep the input extension and try to match the audio settings]'
    '(-ar --sample-rate)'{-ar,--sample-rate}'[Audio sample rate]:sample rate:'
    '(-ac --audio-channels)'{-ac,--audio-channels}'[Number of audio channels]:channels:'
    '(-koa --keep-original-audio)'{-koa,--keep-original-audio}'[Keep original audio streams]'
    '(--keep-bit-depth --no-keep-bit-depth)'{--keep-bit-depth,--no-keep-bit-depth}'[Carry the input bit depth through to the output encoder (default: on)]'
    '(-prf --pre-filter)'{-prf,--pre-filter}'[Pre-normalization audio filter]:filter:'
    '(-pof --post-filter)'{-pof,--post-filter}'[Post-normalization audio filter]:filter:'

    # Video/Other Options
    '(-vn --video-disable)'{-vn,--video-disable}'[Disable video]'
    '(-c:v --video-codec)'{-c:v,--video-codec}'[Video codec]:codec:'
    '(-sn --subtitle-disable)'{-sn,--subtitle-disable}'[Disable subtitles]'
    '(-mn --metadata-disable)'{-mn,--metadata-disable}'[Disable metadata]'
    '(-cn --chapters-disable)'{-cn,--chapters-disable}'[Disable chapters]'
    '--write-encoder-settings[Write effective encoder settings as an ENCODER_SETTINGS stream tag]'

    # Format Options
    '(-ei --extra-input-options)'{-ei,--extra-input-options}'[Extra input options]:options:'
    '(-e --extra-output-options)'{-e,--extra-output-options}'[Extra output options]:options:'
    '(-ofmt --output-format)'{-ofmt,--output-format}'[Output format]:format:'
    '(-ext --extension)'{-ext,--extension}'[Output extension]:extension:'

    '*:input file:_files'
  )

  _arguments -s -S $args
}

_ffmpeg_normalize "$@"
