"""Build guest commands for reads and atomic file replacement."""

MISSING, SPECIAL, NO_PARENT, CANNOT = 44, 45, 47, 48
SCRIPT = r"""
op=$1 path=$2
case $op in
look | read)
    text_cap=${3:-} entry_cap=${4:-}
    [ -e "$path" ] || exit 44
    [ -f "$path" ] || [ -d "$path" ] || exit 45
    { exec 3<"$path"; } 2>/dev/null || exit 44
    facts=$(stat -Lc '%f %s %Y' /proc/self/fd/3) || exit 44
    set -- $facts
    case $((0x$1 >> 12)) in
    4)
        [ "$op" = look ] || exit 45
        echo "$facts"
        find -H "$path/" -mindepth 1 -maxdepth 1 -printf '%y %m %s %T@ %f\0' \
            2>/dev/null | head -zn "$entry_cap"
        ;;
    8)
        echo "$facts"
        if [ "$op" = read ] || [ "$2" -le "$text_cap" ]; then
            exec head -c "$2" <&3
        fi
        ;;
    *) exit 45 ;;
    esac
    ;;
begin)
    folder=$3 parents=$4 temporary=$5
    [ -L "$path" ] || [ ! -e "$path" ] || [ -f "$path" ] || exit 45
    if [ ! -d "$folder" ]; then
        [ "$parents" = true ] || exit 47
        mkdir -p -- "$folder" || exit 48
    fi
    set -C
    : >"$temporary" || exit 48
    ;;
append) cat >>"$path" || exit 48 ;;
commit)
    temporary=$3 mode=$4
    chmod -- "$mode" "$temporary" || exit 48
    sync -- "$temporary" || exit 48
    mv -Tf -- "$temporary" "$path" && exit 0
    [ -L "$path" ] || [ ! -d "$path" ] || exit 45
    exit 48
    ;;
abort) rm -f -- "$path" ;;
esac
"""


def argv(*args: str) -> list[str]:
    return ["bash", "-c", SCRIPT, "hostbox-files", *args]
