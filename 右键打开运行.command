#!/bin/bash

export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH:$HOME/.local/bin:$HOME/.cargo/bin"

pause_before_exit() {
    if [[ -t 0 ]]; then
        printf '\n按回车键结束。\n'
        IFS= read -r
    fi
}

ask() {
    osascript - "$@" <<'APPLESCRIPT'
on run arguments
    set dialogKind to item 1 of arguments
    set promptText to item 2 of arguments
    activate
    try
        if dialogKind is "mode" then
            set answer to button returned of (display dialog promptText buttons {"取消", "处理本地文件", "下载歌单并导出"} default button "下载歌单并导出" cancel button "取消" with title "网易云音乐歌单工具")
            if answer is "处理本地文件" then return "local"
            return "playlist"
        else if dialogKind is "text" then
            return text returned of (display dialog promptText default answer "" buttons {"取消", "继续"} default button "继续" cancel button "取消" with title "网易云音乐歌单工具")
        else if dialogKind is "login" then
            set answer to button returned of (display dialog promptText buttons {"取消", "使用已有登录", "扫码登录"} default button "扫码登录" cancel button "取消" with title "网易云音乐歌单工具")
            if answer is "扫码登录" then return "login"
            return "reuse"
        else if dialogKind is "folder" then
            return POSIX path of (choose folder with prompt promptText)
        end if
    on error messageText number errorNumber
        if errorNumber is -128 then return ""
        error messageText number errorNumber
    end try
end run
APPLESCRIPT
}

main() {
    local tool_dir mode playlist login source_dir output_dir lyrics_dir status
    local args=()
    tool_dir=$(cd -- "$(dirname -- "$0")" && pwd) || return 1

    if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
        printf '运行需要 Python 3.10 或更新版本。\n' >&2
        return 1
    fi

    mode=$(ask mode '请选择处理方式。') || return 1
    [[ -n "$mode" ]] || return 0
    if [[ "$mode" == playlist ]]; then
        playlist=$(ask text '请粘贴网易云音乐歌单链接，或输入歌单 ID。') || return 1
        [[ -n "$playlist" ]] || return 0
        if ! [[ "$playlist" =~ ^([0-9]+|https?://[^[:space:]]+)$ ]]; then
            printf '请输入歌单 ID 或一条完整的歌单链接。\n' >&2
            return 1
        fi
        args+=("--playlist=$playlist")
        source_dir=$(ask folder '请选择保存歌单原始下载文件的文件夹。') || return 1
    else
        source_dir=$(ask folder '请选择已有的网易云音乐下载文件夹。') || return 1
    fi
    [[ -n "$source_dir" ]] || return 0

    output_dir=$(ask folder '请选择或新建音频导出文件夹，保存 FLAC、MP3 等音频。') || return 1
    [[ -n "$output_dir" ]] || return 0
    lyrics_dir=$(ask folder '请选择或新建独立的 LRC 歌词文件夹。下载、音频、歌词三个目录需要互不包含。') || return 1
    [[ -n "$lyrics_dir" ]] || return 0
    args+=("--lyrics-dir=$lyrics_dir")

    if [[ "$mode" == playlist ]]; then
        login=$(ask login '首次下载或登录过期时，请选择扫码登录。二维码会显示在终端窗口中。') || return 1
        [[ -n "$login" ]] || return 0
        if [[ "$login" == login ]]; then
            args+=(--login)
        fi
    fi

    printf '下载文件夹：%s\n' "$source_dir"
    python3 "$tool_dir/ncm-flac-export.py" "$source_dir" "$output_dir" "${args[@]}"
    status=$?
    if [[ "$status" -ne 0 ]]; then
        printf '\n请查看上方提示。逐首结果在音频导出文件夹的「运行清单」中。\n' >&2
    fi
    return "$status"
}

trap pause_before_exit EXIT
main
