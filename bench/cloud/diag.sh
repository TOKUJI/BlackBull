#!/usr/bin/env bash
# bench/cloud/diag.sh — evidence for an instance that stops answering ssh.
#
# Sourced by session.sh after config.sh; writes into $LOCAL_RUN/diag:
#   probe-ROLE.log         every CLOUD_DIAG_INTERVAL s: does port 22 accept;
#                          every 6th probe an ssh heartbeat (uptime, cloud-init)
#   ssh-verbose-ROLE.log   the verbose ssh client log of each failed heartbeat
#   journal-ROLE.log       the instance journal, from boot, streamed over ssh
#   console-ROLE.txt, instance-status.json
#                          from EC2, needing no ssh: written by diag_aws
#
#   diag_start   start the watchers for every instance in the state
#   diag_stop    stop them; each runs in its own process group
#   diag_aws     query EC2 once; call it before teardown

: "${CLOUD_DIAG_INTERVAL:=5}"

DIAG_PIDS=()
DIAG_AWS_DONE=0

diag_start() {
    local dir="$LOCAL_RUN/diag" pair role ip mode
    mkdir -p "$dir"
    for pair in "server:${SERVER_PUBLIC_IP:-}" "loadgen:${LOADGEN_PUBLIC_IP:-}"; do
        role="${pair%%:*}" ip="${pair#*:}"
        [ -n "$ip" ] || continue
        for mode in watch journal; do
            setsid bash "$CLOUD_DIR/diag.sh" "$mode" "$dir" "$role" "$SSH_USER@$ip" \
                < /dev/null > /dev/null 2>&1 &
            DIAG_PIDS+=("$!")
        done
    done
}

diag_stop() {
    local pid
    for pid in "${DIAG_PIDS[@]}"; do kill -- "-$pid" 2> /dev/null; done
    DIAG_PIDS=()
}

# Works from the state file alone, so it also covers an instance that never
# answered ssh.
diag_aws() {
    [ "$DIAG_AWS_DONE" = 0 ] && [ -f "$STATE_FILE" ] || return 0
    DIAG_AWS_DONE=1
    local dir="$LOCAL_RUN/diag" pair role id out ids=()
    mkdir -p "$dir"
    # shellcheck disable=SC1090
    source "$STATE_FILE"
    for pair in "server:${SERVER_INSTANCE_ID:-}" "loadgen:${LOADGEN_INSTANCE_ID:-}"; do
        role="${pair%%:*}" id="${pair#*:}"
        [ -n "$id" ] || continue
        ids+=("$id")
        if out="$("${AWS_BASE[@]}" ec2 get-console-output --instance-id "$id" --latest 2>&1)"; then
            jq -r '.Output // "(no console output yet)"' <<< "$out" > "$dir/console-$role.txt"
        else
            printf '%s\n' "$out" > "$dir/console-$role.txt"
        fi
    done
    [ "${#ids[@]}" -eq 0 ] || "${AWS_BASE[@]}" ec2 describe-instance-status \
        --include-all-instances --instance-ids "${ids[@]}" > "$dir/instance-status.json" 2>&1
    echo "diagnostics: $dir"
}

_diag_watch() {
    local dir="$1" role="$2" host="$3" ip="${3#*@}" n=0 line out
    while :; do
        line="$(date -u +%FT%TZ)"
        if timeout 3 bash -c "> /dev/tcp/$ip/22" 2> /dev/null; then line+=" tcp22=open"
        else line+=" tcp22=closed"; fi
        if [ $((n % 6)) -eq 0 ]; then
            # The first value of an ssh option wins, so these precede SSH_OPTS.
            if out="$(timeout 30 ssh -n -o ConnectionAttempts=1 -o LogLevel=VERBOSE \
                    "${SSH_OPTS[@]}" "$host" \
                    ': diag-heartbeat; cut -d" " -f1 /proc/uptime
                     if command -v cloud-init > /dev/null; then cloud-init status | tr -s "\n " " "
                     else echo cloud-init=absent; fi' \
                    2> "$dir/.heartbeat-$role.err")"; then
                line+=" ssh=ok uptime=${out//$'\n'/ }"
            else
                line+=" ssh=failed"
                { echo "== ${line%% *}"; cat "$dir/.heartbeat-$role.err"; } >> "$dir/ssh-verbose-$role.log"
            fi
        fi
        echo "$line" >> "$dir/probe-$role.log"
        n=$((n + 1))
        sleep "$CLOUD_DIAG_INTERVAL"
    done
}

_diag_journal() {
    local dir="$1" role="$2" host="$3" since=-b rc
    while :; do
        ssh -n "${SSH_OPTS[@]}" "$host" "sudo journalctl -f -o short-iso $since" \
            >> "$dir/journal-$role.log" 2>&1
        rc=$?
        echo "--- journal stream ended $(date -u +%FT%TZ) (ssh status $rc)" >> "$dir/journal-$role.log"
        since='-n 100'
        sleep "$CLOUD_DIAG_INTERVAL"
    done
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    CLOUD_DIR="$(cd "$(dirname "$0")" && pwd)"
    # shellcheck source=config.sh
    source "$CLOUD_DIR/config.sh"
    case "${1:-}" in
        watch) _diag_watch "$2" "$3" "$4" ;;
        journal) _diag_journal "$2" "$3" "$4" ;;
        *) echo "usage: bash bench/cloud/diag.sh watch|journal DIR ROLE HOST" >&2; exit 2 ;;
    esac
fi
