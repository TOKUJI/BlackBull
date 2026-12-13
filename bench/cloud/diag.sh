#!/usr/bin/env bash
# bench/cloud/diag.sh — evidence for an instance that stops answering ssh.
#
# Sourced after config.sh; writes into $DIAG_DIR:
#   probe-ROLE.log         an ssh heartbeat (uptime, cloud-init finished or not)
#                          every CLOUD_DIAG_INTERVAL s; while it fails, every
#                          CLOUD_DIAG_RETRY s with whether port 22 still accepts
#   ssh-verbose-ROLE.log   the verbose ssh client log of each failed heartbeat
#   journal-ROLE.log       the instance journal, from boot, streamed over ssh
#                          (journal-ROLE.err: the ssh errors of that stream)
#   console-ROLE.txt, instance-status.json
#                          from EC2, needing no ssh: written by diag_aws
#
#   diag_start   start the watchers for every instance in the state
#   diag_stop    stop them; each runs in its own process group and also
#                ends itself once the process that started it is gone
#   diag_aws     query EC2 once, from the state file; call it before teardown

: "${CLOUD_DIAG_INTERVAL:=30}"
: "${CLOUD_DIAG_RETRY:=5}"

DIAG_PIDS=()
DIAG_AWS_DONE=0

diag_start() {
    local pair role ip mode
    mkdir -p "$DIAG_DIR"
    for pair in "server:${SERVER_PUBLIC_IP:-}" "loadgen:${LOADGEN_PUBLIC_IP:-}"; do
        role="${pair%%:*}" ip="${pair#*:}"
        [ -n "$ip" ] || continue
        for mode in watch journal; do
            setsid bash "$CLOUD_DIR/diag.sh" "$mode" "$DIAG_DIR" "$role" "$SSH_USER@$ip" "$$" \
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

diag_aws() {
    [ "$DIAG_AWS_DONE" = 0 ] && [ -n "${DIAG_DIR:-}" ] && [ -f "$STATE_FILE" ] || return 0
    DIAG_AWS_DONE=1
    local pair role id out ids=()
    mkdir -p "$DIAG_DIR"
    # shellcheck disable=SC1090
    source "$STATE_FILE"
    for pair in "server:${SERVER_INSTANCE_ID:-}" "loadgen:${LOADGEN_INSTANCE_ID:-}"; do
        role="${pair%%:*}" id="${pair#*:}"
        [ -n "$id" ] || continue
        ids+=("$id")
        if out="$(timeout 60 "${AWS_BASE[@]}" ec2 get-console-output --instance-id "$id" --latest 2>&1)"; then
            jq -r '.Output // "(no console output yet)"' <<< "$out" > "$DIAG_DIR/console-$role.txt"
        else
            printf '%s\n' "$out" > "$DIAG_DIR/console-$role.txt"
        fi
    done
    if [ "${#ids[@]}" -gt 0 ]; then
        timeout 60 "${AWS_BASE[@]}" ec2 describe-instance-status --include-all-instances \
            --instance-ids "${ids[@]}" > "$DIAG_DIR/instance-status.json" 2>&1 \
            || echo "WARNING: describe-instance-status failed; see $DIAG_DIR/instance-status.json" >&2
    fi
    echo "diagnostics: $DIAG_DIR"
}

_diag_watch() {
    local dir="$1" role="$2" host="$3" ip="${3#*@}" line out pause
    while :; do
        line="$(date -u +%FT%TZ)"
        # The first value of an ssh option wins, so these precede SSH_OPTS.
        if out="$(timeout --foreground 30 ssh -n -o ConnectionAttempts=1 -o LogLevel=VERBOSE \
                "${SSH_OPTS[@]}" "$host" \
                ': diag-heartbeat; cut -d" " -f1 /proc/uptime
                 if [ -e /var/lib/cloud/instance/boot-finished ]; then echo cloud-init=finished
                 else echo cloud-init=running; fi' \
                2> "$dir/.heartbeat-$role.err")"; then
            line+=" ssh=ok uptime=${out//$'\n'/ }"
            pause="$CLOUD_DIAG_INTERVAL"
        else
            line+=" ssh=failed"
            if timeout --foreground 3 bash -c "> /dev/tcp/$ip/22" 2> /dev/null; then line+=" tcp22=open"
            else line+=" tcp22=closed"; fi
            { echo "== ${line%% *}"; cat "$dir/.heartbeat-$role.err"; } >> "$dir/ssh-verbose-$role.log"
            pause="$CLOUD_DIAG_RETRY"
        fi
        echo "$line" >> "$dir/probe-$role.log"
        sleep "$pause"
    done
}

_diag_journal() {
    local dir="$1" role="$2" host="$3" log since='-b --no-tail' rc
    log="$dir/journal-$role.log"
    : >> "$log"
    while :; do
        # Only journal lines go to the log, so a growing log means history arrived.
        local before; before="$(stat -c %s "$log")"
        ssh -n "${SSH_OPTS[@]}" "$host" "sudo journalctl -f -o short-iso $since" \
            >> "$log" 2>> "$dir/journal-$role.err"
        rc=$?
        [ "$(stat -c %s "$log")" -eq "$before" ] || since='-n 100'
        echo "--- journal stream ended $(date -u +%FT%TZ) (ssh status $rc)" >> "$log"
        sleep "$CLOUD_DIAG_RETRY"
    done
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    CLOUD_DIR="$(cd "$(dirname "$0")" && pwd)"
    # shellcheck source=config.sh
    source "$CLOUD_DIR/config.sh"
    owner="${5:?usage: bash bench/cloud/diag.sh watch|journal DIR ROLE HOST OWNER_PID}"
    # This process leads its group: end the whole group once the owner is gone,
    # even if the owner died without running its trap.
    (while kill -0 "$owner" 2> /dev/null; do sleep 1; done; kill -- "-$$") &
    case "$1" in
        watch) _diag_watch "$2" "$3" "$4" ;;
        journal) _diag_journal "$2" "$3" "$4" ;;
        *) echo "usage: bash bench/cloud/diag.sh watch|journal DIR ROLE HOST OWNER_PID" >&2; exit 2 ;;
    esac
fi
