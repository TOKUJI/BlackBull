#!/usr/bin/env bash
# Remap the cpusets HttpArena pins for its reference host (64 cores, 128
# threads: server on cores 0-31, load generator on 32-63, redis on core 0) onto
# this box, by physical core: SMT sibling numbering differs by instance family.
# Run on a fresh ~/HttpArena clone; idempotent.
set -euo pipefail
cd ~/HttpArena

V=$(nproc)                              # total vCPUs on this box
_TOPO=$(lscpu -p=CPU,CORE | grep -v '^#')
_CORES=$(cut -d, -f2 <<<"$_TOPO" | sort -un | paste -sd' ')
read -r -a _CORE_IDS <<<"$_CORES"
H=$(( ${#_CORE_IDS[@]} / 2 ))           # half of the physical cores
_cpus_of() {                            # CPUs whose core rank is in [$1, $2)
    awk -F, -v lo="$1" -v hi="$2" -v ids="$_CORES" '
        BEGIN { n = split(ids, c, " "); for (i = 1; i <= n; i++) rank[c[i]] = i - 1 }
        rank[$2] >= lo && rank[$2] < hi { print $1 }' <<<"$_TOPO" \
    | sort -n | awk '            # "a-b" runs: framework.sh takes a bare number as a CPU count
        NR == 1 { a = b = $1; next }
        $1 == b + 1 { b = $1; next }
        { out = out sep a "-" b; sep = ","; a = b = $1 }
        END { print out sep a "-" b }'
}
SERVER_CPUS=$(_cpus_of 0 "$H")
LOADGEN_CPUS=$(_cpus_of "$H" "${#_CORE_IDS[@]}")
REDIS_CPUS=$(_cpus_of 0 1)
echo "patch_cpuset.sh: V=$V  server=$SERVER_CPUS  load-gen=$LOADGEN_CPUS  redis=$REDIS_CPUS" >&2

# _remap FILE FROM TO: replace FROM with TO literally.  TO present means already
# patched, so TO must never occur unpatched; neither means upstream changed.
_remap() {
    local text
    text="$(< "$1")"
    if [[ "$text" == *"$2"* ]]; then
        printf '%s\n' "${text//"$2"/"$3"}" > "$1"
    elif [[ "$text" != *"$3"* ]]; then
        echo "patch_cpuset.sh: $1 no longer contains $2 (upstream changed?)" >&2
        exit 1
    fi
}
# redis.sh: the default REDIS_CPUSET (reference core 0 and its sibling).
_remap scripts/lib/redis.sh ':-0,64}' ":-${REDIS_CPUS}}"
# profiles.sh: every profile's server, delimited so a bare cpuset cannot match,
# and the DB profiles' server.  On a small box upstream leaves their Postgres
# unpinned and their generator on GCANNON_CPUS.
_remap scripts/lib/profiles.sh '|0-31,64-95|' "|$SERVER_CPUS|"
_remap scripts/lib/profiles.sh 'DB_SERVER_CPUS:-0-15,64-79}' "DB_SERVER_CPUS:-$SERVER_CPUS}"
# common.sh: the load generator.  Upstream's upper half of CPU numbers would be
# the server's SMT siblings.
_remap scripts/lib/common.sh '"${GCANNON_CPUS:-}"' "\"\${GCANNON_CPUS:=${LOADGEN_CPUS}}\""
