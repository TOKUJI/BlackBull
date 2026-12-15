#!/usr/bin/env bash
# Patch HttpArena post-clone quirks for our small-instance runs.
# Run AFTER `git clone` on the EC2 instance.
# Idempotent — safe to run repeatedly on the same clone.
set -euo pipefail
cd ~/HttpArena

# ---------------------------------------------------------------------------
# CPU-set remaps.  HttpArena hardcodes the cpusets of its reference host: 64
# physical cores presented as 128 threads, split in half — server under test on
# the lower half (cores 0-31, i.e. threads 0-31 + siblings 64-95), load
# generator on the upper half (cores 32-63, threads 32-63 + siblings 96-127),
# redis co-located on the server's core 0 (threads 0,64).  None of those core
# IDs exist on our small boxes, so every hardcoded cpuset is the SAME quirk —
# a reference-host cpuset that has to be rescaled onto this box's vCPUs.
#
# Split by physical core, as the reference does: the server gets the lower
# half of the cores with all their SMT threads, the load generator the upper
# half, redis the server's first core.  Read from the kernel's topology, since
# sibling numbering differs by instance family (c7i: N and N+V/2); on an
# instance without SMT (c7a) this is simply the lower and upper half of 0..V-1.
V=$(nproc)                              # total vCPUs on this box
_TOPO=$(lscpu -p=CPU,CORE | grep -v '^#')
_CORES=$(cut -d, -f2 <<<"$_TOPO" | sort -un | paste -sd' ')
read -r -a _CORE_IDS <<<"$_CORES"
H=$(( ${#_CORE_IDS[@]} / 2 ))           # half of the physical cores
_cpus_of() {                            # CPUs whose core rank is in [$1, $2)
    awk -F, -v lo="$1" -v hi="$2" -v ids="$_CORES" '
        BEGIN { n = split(ids, c, " "); for (i = 1; i <= n; i++) rank[c[i]] = i - 1 }
        rank[$2] >= lo && rank[$2] < hi { print $1 }' <<<"$_TOPO" \
    | sort -n | awk '            # "a-b" runs: framework.sh reads a cpuset only if it has a "-"
        NR == 1 { a = b = $1; next }
        $1 == b + 1 { b = $1; next }
        { out = out sep a "-" b; sep = ","; a = b = $1 }
        END { print out sep a "-" b }'
}
SERVER_CPUS=$(_cpus_of 0 "$H")
LOADGEN_CPUS=$(_cpus_of "$H" "${#_CORE_IDS[@]}")
REDIS_CPUS=$(_cpus_of 0 1)
echo "patch_cpuset.sh: V=$V  server=$SERVER_CPUS  load-gen=$LOADGEN_CPUS  redis=$REDIS_CPUS" >&2

# _remap FILE FROM TO: replace every FROM in FILE with TO, literally; a FILE
# that already has TO is patched.  TO must never occur in an unpatched file.
# A FILE with neither was changed upstream, and a run there would pin to CPUs
# this box lacks or share the server's.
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
# profiles.sh: the server half of every profile, matched with the table's
# delimiters so that a bare cpuset elsewhere cannot pass for a patched file.
# The database profiles' server gets the same half; upstream leaves their load
# generator and Postgres unpinned on a box their three-way split does not fit.
_remap scripts/lib/profiles.sh '|0-31,64-95|' "|$SERVER_CPUS|"
_remap scripts/lib/profiles.sh 'DB_SERVER_CPUS:-0-15,64-79}' "DB_SERVER_CPUS:-$SERVER_CPUS}"
# common.sh: the load generator.  Upstream gives a smaller box the upper half
# of its CPU numbers, which on an SMT box are the server's siblings.
_remap scripts/lib/common.sh '"${GCANNON_CPUS:-}"' "\"\${GCANNON_CPUS:=${LOADGEN_CPUS}}\""
