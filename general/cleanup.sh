#!/bin/bash
# Conservative Debian/Ubuntu guest maintenance. See docs/cleanup.md.
set -u -o pipefail

usage() {
    printf '%s\n' 'Usage: cleanup.sh [--dry-run | --update | --help]' \
        'With no arguments: clean obsolete APT archives and eligible Docker images (root only).' \
        '--dry-run: report Docker candidates and the planned APT action without changing anything.' \
        '--update: replace this securely installed script from GitHub main without running cleanup (root only).'
}
die() { printf '[failed] %s\n' "$*" >&2; exit 1; }

bounded() {
    local duration=$1
    shift
    /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C \
        /usr/bin/timeout --kill-after=5s "$duration" "$@" </dev/null
}

root_controlled() {
    local metadata
    metadata=$(/usr/bin/stat --printf='%u %a' -- "$1") || return 1
    [[ $metadata =~ ^0\ ([0-7]{1,4})$ ]] && (( (8#${BASH_REMATCH[1]} & $2) == 0 ))
}

update() (
    local target=$1 cwd directory=/ rest component staged='' http
    (( $EUID == 0 )) || die 'Update requires root.'
    if [[ $target != /* ]]; then
        cwd=$(builtin pwd -P && printf '.') || die 'Cannot resolve the current directory.'
        target=${cwd%$'\n.'}/$target
    fi

    # Walk top-down: once a directory is checked, a non-root user cannot
    # swap its children. Never follow symlinks or accept parent traversal.
    root_controlled / 022 || die 'Unsafe update directory: /'
    rest=${target#/}
    while [[ $rest == */* ]]; do
        component=${rest%%/*}
        rest=${rest#*/}
        case $component in
            ''|.) continue ;;
            ..) die 'Update path must not contain parent traversal (..).' ;;
        esac
        directory=${directory%/}/$component
        [[ ! -L $directory && -d $directory ]] && root_controlled "$directory" 022 ||
            die "Unsafe update directory: $directory"
    done
    target=${directory%/}/$rest
    [[ ! -L $target && -f $target && -x $target ]] && root_controlled "$target" 07022 ||
        die "Unsafe update target: $target"

    umask 077
    trap 'if [[ -n $staged ]]; then /usr/bin/rm -f -- "$staged"; fi' EXIT
    trap 'exit 1' HUP INT TERM
    staged=$(/usr/bin/mktemp -- "${directory%/}/.cleanup.sh.update.XXXXXXXX") || die 'Cannot stage update.'
    # The file-size ulimit also caps streamed responses on older curl versions.
    http=$(ulimit -f 1024 && bounded 35s /usr/bin/curl --disable --fail --silent --show-error \
        --proto '=https' --noproxy '*' --connect-timeout 10 --max-time 30 --max-filesize 1048576 \
        --write-out '%{http_code}' --output "$staged" -- \
        https://raw.githubusercontent.com/sendmebits/homelab-scripts/refs/heads/main/general/cleanup.sh) ||
        die 'Update download failed; installed script unchanged.'
    [[ $http == 200 ]] || die "Unexpected update HTTP status ($http); installed script unchanged."

    # Format checks catch accidental truncation or unrelated downloads, not
    # malicious content from a trusted upstream. Check exact boundary lines.
    if ! /usr/bin/head -n 1 -- "$staged" | /usr/bin/cmp -s - <(printf '#!/bin/bash\n') ||
       ! /usr/bin/tail -n 1 -- "$staged" | /usr/bin/cmp -s - <(printf '%s\n' '# homelab-scripts cleanup.sh end v1') ||
       ! /usr/bin/tr -d '\000' < "$staged" | /usr/bin/cmp -s -- "$staged" -; then
        die 'Unexpected update format; installed script unchanged.'
    fi
    bounded 10s /bin/bash --noprofile --norc -n -- "$staged" ||
        die 'Update failed the Bash syntax check; installed script unchanged.'

    /usr/bin/cmp -s -- "$target" "$staged"
    case $? in
        0) printf '%s is already up to date. No cleanup was run.\n' "$target"; return 0 ;;
        1) ;;  # Different, not an error.
        *) die 'Cannot compare installed script with staged update.' ;;
    esac
    /usr/bin/chown --reference="$target" -- "$staged" &&
        /usr/bin/chmod --reference="$target" -- "$staged" || die 'Cannot preserve script ownership and mode.'
    /usr/bin/mv -fT -- "$staged" "$target" || die 'Cannot replace installed script.'
    staged=''
    printf 'Updated %s. No cleanup was run.\n' "$target"
)

apply=false
case $# in
    0) apply=true ;;
    1) case $1 in
           --dry-run) ;;
           --update) update "${BASH_SOURCE[0]}"; exit $? ;;
           --help) usage; exit 0 ;;
           *) usage >&2; exit 2 ;;
       esac ;;
    *) usage >&2; exit 2 ;;
esac
if $apply && [[ $EUID -ne 0 ]]; then die 'Cleanup requires root; use --dry-run to report only.'; fi
export LC_ALL=C
if ! $apply; then
    printf 'Root filesystem usage:\n'
    /usr/bin/df -hP / || die 'Cannot read root filesystem usage.'
fi

readonly socket=/var/run/docker.sock
readonly image_id='^sha256:[a-f0-9]{64}$' container_id='^[a-f0-9]{64}$'
readonly epoch='^([0-9]{1,12})\.([0-9]{9})$'
readonly rfc3339='^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,9})?(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])$'
# Docker inspect supports raw JSON map keys in Go templates. Emit the two
# reference fields only when present, so missing keys cannot look like null.
readonly image_format='{{.Id}}|{{.Created}}|{{range $k, $v := .}}{{if eq $k "RepoTags"}}{{json $v}}{{end}}{{end}}|{{range $k, $v := .}}{{if eq $k "RepoDigests"}}{{json $v}}{{end}}{{end}}'
readonly container_format='{{.Id}}|{{.Image}}'
readonly json_string='"([^"\\[:cntrl:]]|\\(["\\/bfnrt]|u[0-9a-fA-F]{4}))*"'
readonly ref_list="^(null|\[($json_string(,$json_string)*)?\])$"

declare -A dangling=() used=()

docker_local() {
    # No inherited DOCKER_*, proxy, or home configuration. /proc/self/fd
    # cannot hold a Docker config.json or named context.
    bounded 30s /usr/bin/docker --config /proc/self/fd --host "unix://$socket" "$@"
}
capture() {
    # A suffix preserves line endings through command substitution. Replace
    # NUL (which Bash would silently strip) with a byte no valid row accepts.
    reply=$(docker_local "$@" | /usr/bin/tr '\000' '\037' && printf '.') ||
        die "Docker $1 $2 failed or timed out."
    reply=${reply%.}
    [[ -z $reply || $reply == *$'\n' ]] || die "Docker $1 $2 returned an incomplete row."
}
load_dangling() {
    local reply id
    dangling=()
    capture image ls --filter dangling=true --no-trunc --format '{{.ID}}'
    [[ -n $reply ]] || return 0
    while IFS= read -r id; do
        [[ $id =~ $image_id ]] || die 'Docker returned a malformed dangling image ID.'
        dangling[$id]=1
    done <<< "${reply%$'\n'}"
}
load_used() {
    local reply ids id row image
    used=()
    capture container ls --all --no-trunc --format '{{.ID}}'
    [[ -n $reply ]] || return 0
    ids=${reply%$'\n'}
    while IFS= read -r id; do
        [[ $id =~ $container_id ]] || die 'Docker returned a malformed container ID.'
        capture container inspect --format "$container_format" "$id"
        row=${reply%$'\n'}
        image=${row#*|}
        [[ $row == "$id|$image" && $image =~ $image_id ]] ||
            die "Docker returned an incomplete or malformed inspection for container $id."
        used[$image]=1
    done <<< "$ids"
}
old_unreferenced() {
    local id=$1 reply row inspected created tags digests stamp seconds nanos
    capture image inspect --format "$image_format" "$id"
    row=${reply%$'\n'}
    IFS='|' read -r inspected created tags digests <<< "$row"
    [[ $row == "$inspected|$created|$tags|$digests" && $row != *$'\n'* &&
       $inspected == "$id" && $created =~ $rfc3339 &&
       $tags =~ $ref_list && $digests =~ $ref_list ]] ||
        die "Docker returned an incomplete or malformed inspection for image $id."
    stamp=$(/usr/bin/date --date="$created" +%s.%N) || die "Docker returned an invalid creation time for image $id."
    [[ $stamp =~ $epoch ]] || die "Docker returned an unsupported creation time for image $id."
    seconds=$((10#${BASH_REMATCH[1]}))
    nanos=${BASH_REMATCH[2]}
    [[ $tags == null || $tags == '[]' ]] && [[ $digests == null || $digests == '[]' ]] &&
        { (( seconds < cutoff )) || { (( seconds == cutoff )) && [[ $nanos < $cutoff_ns ]]; }; }
}

if [[ -x /usr/bin/docker ]]; then
    [[ -S $socket ]] || die "Docker socket not found at $socket."
    now=$(/usr/bin/date +%s.%N) || die 'Cannot read the clock for Docker cleanup.'
    [[ $now =~ $epoch ]] || die 'Invalid clock reading for Docker cleanup.'
    cutoff=$((10#${BASH_REMATCH[1]} - 14 * 24 * 60 * 60))
    cutoff_ns=${BASH_REMATCH[2]}
    load_dangling
    load_used
    candidates=()
    for id in "${!dangling[@]}"; do
        if [[ ! ${used[$id]+present} ]] && old_unreferenced "$id"; then candidates+=("$id"); fi
    done
    if (( ${#candidates[@]} == 0 )); then printf 'No eligible Docker images.\n'; fi
    for id in "${candidates[@]}"; do printf 'Docker candidate: %s\n' "$id"; done
    if $apply; then
        for id in "${candidates[@]}"; do
            load_dangling
            load_used
            if [[ ${dangling[$id]+present} && ! ${used[$id]+present} ]] && old_unreferenced "$id"; then
                docker_local image rm --no-prune "$id" || die "Docker image removal failed or timed out for $id."
            else
                printf 'Skipped after final recheck: %s\n' "$id"
            fi
        done
    fi
elif [[ -S $socket ]]; then
    die 'Docker socket exists but the local Docker CLI is unavailable at /usr/bin/docker.'
else
    printf '[skipped] Local Docker not installed.\n'
fi

if [[ ! -x /usr/bin/apt-get ]]; then
    printf '[skipped] APT not installed.\n'
elif $apply; then
    bounded 5m /usr/bin/apt-get -o DPkg::Lock::Timeout=0 autoclean || die 'APT autoclean failed or timed out.'
else
    printf 'Would run APT autoclean (obsolete downloaded archives only).\n'
fi

# homelab-scripts cleanup.sh end v1
