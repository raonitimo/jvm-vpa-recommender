#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Run preflight, then the selected scenarios in the safe order
#   S1 S2 S3 S5 S9 S4 S6 S7 S8     (S5, S9 and S4 are destructive, so they run late)
# and print a final report. Exit code 1 if preflight or any scenario failed.
#
# Usage: hacking/e2e/run_all.sh [--skip-preflight] [S1 S3 ...]     (default: all)
# Env:   STOP_ON_FAIL=1 stops after the first failed scenario (default: keep going)
#
# Console output of every step is kept in hacking/e2e/runs/<timestamp>-run_all/<step>.log; each
# scenario also writes its own snapshot directory (see hacking/e2e/README.md).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${DIR}/../.." && pwd)"
RUNS="${E2E_RUNS_DIR:-${ROOT}/hacking/e2e/runs}"

ORDER="S1 S2 S3 S5 S9 S4 S6 S7 S8"
script_for() {
  case "$1" in
    S1) echo s1_idle.sh ;;
    S2) echo s2_retain.sh ;;
    S3) echo s3_release.sh ;;
    S4) echo s4_leak.sh ;;
    S5) echo s5_oomkill.sh ;;
    S6) echo s6_prometheus_down.sh ;;
    S7) echo s7_cpu.sh ;;
    S8) echo s8_limits_premise.sh ;;
    S9) echo s9_oome.sh ;;
    *) return 1 ;;
  esac
}

skip_preflight=0
selected=""
for arg in "$@"; do
  case "$arg" in
    --skip-preflight) skip_preflight=1 ;;
    -h | --help)
      sed -n '2,/^set /p' "${BASH_SOURCE[0]}" | sed -e '/^set /d' -e 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      up="$(printf '%s' "$arg" | tr '[:lower:]' '[:upper:]')"
      if ! script_for "$up" >/dev/null; then
        echo "unknown scenario '${arg}' (valid: S1..S9)" >&2
        exit 2
      fi
      selected="${selected} ${up}"
      ;;
  esac
done
if [ -z "$selected" ]; then selected="$ORDER"; fi

OUT="${RUNS}/$(date +%Y%m%d-%H%M%S)-run_all"
mkdir -p "$OUT"
REPORT="${OUT}/report.txt"
: >"$REPORT"
started="$(date +%s)"

run_step() { # name script
  local name="$1" script="$2" t0 rc run_dir
  t0="$(date +%s)"
  echo "=============== ${name} ($(date +%H:%M:%S)) ==============="
  set +e
  bash "${DIR}/${script}" 2>&1 | tee "${OUT}/${name}.log"
  rc="${PIPESTATUS[0]}"
  set -e
  run_dir="$(sed -n 's/^E2E_RUN_DIR=//p' "${OUT}/${name}.log" | head -n 1)"
  printf '%s\t%s\t%ss\t%s\n' "$name" "$([ "$rc" -eq 0 ] && echo PASS || echo "FAIL(rc=${rc})")" "$(($(date +%s) - t0))" "${run_dir:-?}" >>"$REPORT"
  return "$rc"
}

overall=0
if [ "$skip_preflight" = "0" ]; then
  if ! run_step preflight preflight.sh; then
    echo "preflight FAILED: fix the lab first (see the FAIL lines above); no scenario was run." >&2
    overall=1
    selected=""
  fi
fi

for sc in $ORDER; do
  case " ${selected} " in *" ${sc} "*) ;; *) continue ;; esac
  if ! run_step "$sc" "$(script_for "$sc")"; then
    overall=1
    if [ "${STOP_ON_FAIL:-0}" = "1" ]; then
      echo "STOP_ON_FAIL=1: stopping after ${sc}" >&2
      break
    fi
  fi
done

echo
echo "=============== FINAL REPORT ($(($(date +%s) - started))s) ==============="
printf '%-12s %-12s %-8s %s\n' STEP RESULT TIME RUN_DIR
awk -F'\t' '{printf "%-12s %-12s %-8s %s\n", $1, $2, $3, $4}' "$REPORT"
echo "logs: ${OUT}"
if [ "$overall" -eq 0 ]; then echo "ALL PASSED"; else echo "FAILURES PRESENT"; fi
exit "$overall"
