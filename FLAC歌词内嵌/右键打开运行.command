#!/bin/bash
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

pause_before_exit() {
    if [[ -t 0 ]]; then
        printf '\n按回车键结束。\n'
        IFS= read -r
    fi
}

choose_music_folder() {
    /usr/bin/osascript - "$1" <<'APPLESCRIPT'
on run arguments
    activate
    try
        return POSIX path of (choose folder with prompt (item 1 of arguments))
    on error messageText number errorNumber
        if errorNumber is -128 then return ""
        error messageText number errorNumber
    end try
end run
APPLESCRIPT
}

main() {
    local tool_dir source_dir lyrics_dir output_dir
    tool_dir=$(cd -- "$(dirname -- "$0")" && pwd) || return 1
    if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
        printf '请先安装 Python 3.9 或更新版本。\n' >&2
        return 1
    fi
    if [[ $# -gt 0 ]]; then
        python3 -B "$tool_dir/embed_lyrics.py" "$@"
        return $?
    fi
    source_dir=$(choose_music_folder '选择存放 FLAC 的音频目录。会一并处理子目录。') || return 1
    [[ -n "$source_dir" ]] || return 0
    lyrics_dir=$(choose_music_folder '选择存放同名 LRC 的歌词目录。若使用旧版混放目录，再选一次音频目录即可。') || return 1
    [[ -n "$lyrics_dir" ]] || return 0
    output_dir=$(choose_music_folder '选择或新建独立目录保存内嵌歌词的 FLAC 副本。请放在两个输入目录之外。') || return 1
    [[ -n "$output_dir" ]] || return 0
    python3 -B "$tool_dir/embed_lyrics.py" "$source_dir" "$output_dir" "--lyrics-dir=$lyrics_dir"
}

trap pause_before_exit EXIT
main "$@"
