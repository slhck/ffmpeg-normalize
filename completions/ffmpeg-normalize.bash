# Bash completion for ffmpeg-normalize
_ffmpeg_normalize()
{
    local cur prev opts
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"

    # Main options
    opts="--input-list \
          --recursive \
          -o --output \
          -of --output-folder \
          --keep-mtime \
          -f --force \
          -d --debug \
          -v --verbose \
          -q --quiet \
          -n --dry-run \
          -j --jobs \
          -pr --progress \
          --no-progress \
          --version \
          --preset --list-presets \
          -nt --normalization-type \
          -t --target-level \
          -p --print-stats \
          --print-summary \
          --verify \
          --verify-loudness-tolerance \
          --verify-peak-tolerance \
          --replaygain \
          --batch --threshold \
          -lrt --loudness-range-target \
          --keep-loudness-range-target \
          --keep-lra-above-loudness-range-target \
          --auto-lower-loudness-target \
          -tp --true-peak \
          --offset \
          --lower-only \
          --dual-mono \
          --linear \
          --dynamic \
          -as --audio-streams \
          --audio-default-only \
          --keep-other-audio \
          -c:a --audio-codec \
          -b:a --audio-bitrate \
          --match-source \
          -ar --sample-rate \
          -ac --audio-channels \
          -koa --keep-original-audio \
          --keep-bit-depth --no-keep-bit-depth \
          -prf --pre-filter \
          -pof --post-filter \
          -vn --video-disable \
          -c:v --video-codec \
          -sn --subtitle-disable \
          -mn --metadata-disable \
          -cn --chapters-disable \
          --write-encoder-settings \
          -ei --extra-input-options \
          -e --extra-output-options \
          -ofmt --output-format \
          -ext --extension"

    # Handle special completion cases
    case "${prev}" in
        -j|--jobs)
            return 0
            ;;
        --preset)
            COMPREPLY=( $(compgen -W "audiobook broadcast music night-mode podcast streaming-video" -- "${cur}") )
            return 0
            ;;
        -nt|--normalization-type)
            COMPREPLY=( $(compgen -W "ebu rms peak" -- ${cur}) )
            return 0
            ;;
        -o|--output|-of|--output-folder)
            # File/directory completion
            COMPREPLY=( $(compgen -f -- ${cur}) )
            return 0
            ;;
    esac

    # Complete options if current word starts with -
    if [[ ${cur} == -* ]] ; then
        COMPREPLY=( $(compgen -W "${opts}" -- ${cur}) )
        return 0
    fi

    # Complete with files by default
    COMPREPLY=( $(compgen -f -- ${cur}) )
    return 0
}

complete -F _ffmpeg_normalize ffmpeg-normalize
