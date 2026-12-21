#!/bin/sh
# Proves that a packaged rollback_control executable can really use PostgreSQL and MySQL: it connects, creates the
# schema, runs every scenario and stores the traces in the database. Needs no Python, database client or driver.
#
# Usage:
#   POSTGRES_DSN=postgresql://user:pass@host:5432/db MYSQL_DSN=mysql://user:pass@host:3306/db \
#     sh packaging/smoke_test_databases.sh <path-to-executable>
#
# Use disposable databases only: the run creates tables and rows.

set -eu

APP="${1:?usage: smoke_test_databases.sh <path-to-executable>}"
: "${POSTGRES_DSN:?set POSTGRES_DSN}" "${MYSQL_DSN:?set MYSQL_DSN}"

# check <backend> <text the output must contain> <arguments...>; the output is kept in LAST_OUT.
check() {
    backend="$1"
    expected="$2"
    shift 2
    echo "  [SMOKE] ${backend}: $*"
    if ! out="$("$APP" --runtime "$RUNTIME" "$@" </dev/null 2>&1)"; then
        printf '%s\n' "$out"
        echo "Error: '$*' failed with ${backend}." >&2
        exit 1
    fi
    case "$out" in
        *"$expected"*) ;;
        *)
            printf '%s\n' "$out"
            echo "Error: '$*' with ${backend} did not report '${expected}'." >&2
            exit 1
            ;;
    esac
    LAST_OUT="$out"
}

# stored_run <backend> <arguments...>: runs a scenario, which must store its trace in the database, and appends the
# run ID it reports to RUN_IDS, so that the listing below must show this very run, not just any stored trace.
stored_run() {
    backend="$1"
    shift
    check "$backend" "db://${backend}/run_traces/" "$@"
    run_id="$(printf '%s\n' "$LAST_OUT" | sed -n "s|.*db://${backend}/run_traces/\([A-Za-z0-9_.-]*\).*|\1|p" | head -n 1)"
    if [ -z "$run_id" ]; then
        printf '%s\n' "$LAST_OUT"
        echo "Error: '$*' with ${backend} reported no run ID." >&2
        exit 1
    fi
    RUN_IDS="${RUN_IDS} ${run_id}"
}

for backend in postgresql mysql; do
    if [ "$backend" = "postgresql" ]; then
        ROLLBACK_CONTROL_DB_DSN="$POSTGRES_DSN"
    else
        ROLLBACK_CONTROL_DB_DSN="$MYSQL_DSN"
    fi
    export ROLLBACK_CONTROL_DB_DSN
    # A workspace belongs to one database, so each database gets its own.
    WORKSPACE="$(mktemp -d)"
    RUNTIME="$WORKSPACE/runtime.json"
    # The state file keeps `init` from changing the workspace this computer remembers.
    ROLLBACK_CONTROL_STATE_FILE="$WORKSPACE/state.json" "$APP" init --dir "$WORKSPACE/input" --out-dir "$WORKSPACE/output" </dev/null >/dev/null
    check "$backend" "[PASS] Storage Engine (${backend}): Operational" doctor
    RUN_IDS=""
    for scenario in S01 S02 S14 S24; do
        stored_run "$backend" demo --scenario "$scenario" --mode mock
    done
    stored_run "$backend" run --workflow S05 --mode mock
    # A new process must find each run again: listed by its own ID, and readable by it.
    check "$backend" "Stored Run Traces in ${backend}" traces list
    listing="$LAST_OUT"
    for run_id in $RUN_IDS; do
        case "$listing" in
            *"- ${run_id} |"*) ;;
            *)
                printf '%s\n' "$listing"
                echo "Error: 'traces list' with ${backend} did not list run '${run_id}'." >&2
                exit 1
                ;;
        esac
        check "$backend" "\"run_id\": \"${run_id}\"" traces show "$run_id"
    done
done
echo "  [PASS] The packaged executable works with live PostgreSQL and MySQL servers."
