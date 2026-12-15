#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Offline regression test for the port-forward handling of lib.sh (no cluster, no kubectl).
# A fake KCTL "port-forward" serves HTTP and also spawns a long-lived `sleep` child that
# inherits whatever fds it is given. Asserts that
#   1. starting a forward INSIDE $(...) / a pipeline returns within a few seconds (old bug: hang)
#   2. the forward is tracked by pidfile and answers
#   3. pf_stop_all (what the exit trap runs) kills the server AND the sleep child
#   4. pod_call-style short-lived forwards are cleaned up as well
# Usage: hacking/e2e/selftest.sh   (exit 0 = all good)
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"

TMP="$(mktemp -d)"
E2E_TMP="$TMP"
MARK="selftest-$$"
fails=0
check() { if "$@"; then echo "ok   : $*"; else echo "FAIL : $*"; fails=$((fails + 1)); fi; }

cat >"${TMP}/fake-kctl" <<FAKE
#!/usr/bin/env bash
# fake: kctl -n NS port-forward TARGET LPORT:RPORT
lport="\${5%%:*}"
sleep 300 ${MARK} 2>/dev/null &
exec python3 -m http.server "\$lport" --bind 127.0.0.1
FAKE
chmod +x "${TMP}/fake-kctl"
KCTL="${TMP}/fake-kctl"
PORT=$((31000 + RANDOM % 2000))

leftovers() { pgrep -f "http.server ${PORT}" >/dev/null 2>&1; }
cleanup() { pf_stop_all; pkill -f "http.server ${PORT}" 2>/dev/null || true; rm -rf "$TMP"; }
trap cleanup EXIT

start="$SECONDS"
: "$(pf_ensure t ns svc/x "$PORT" 80 / | grep -c . || true)"
elapsed=$((SECONDS - start))
check test "$elapsed" -le 15
echo "substitution + pipeline returned after ${elapsed}s"
check _pf_alive "$(_pf_dir)/t.pid"
check curl -fsS -o /dev/null --max-time 3 "http://127.0.0.1:${PORT}/"

start="$SECONDS"
: "$(pf_ensure t ns svc/x "$PORT" 80 /)"
check test $((SECONDS - start)) -le 5 # already healthy: only a check

pid="$(cat "$(_pf_dir)/t.pid")"
pf_stop_all
sleep 1
check test ! -e "$(_pf_dir)/t.pid"
if kill -0 "$pid" 2>/dev/null; then echo "FAIL : server pid ${pid} still alive"; fails=$((fails + 1)); else echo "ok   : server killed"; fi
if pgrep -f "sleep 300 ${MARK}" >/dev/null 2>&1; then echo "FAIL : sleep child leaked"; fails=$((fails + 1)); pkill -f "sleep 300 ${MARK}" || true; else echo "ok   : sleep child killed"; fi
check test -z "$(pgrep -f "http.server ${PORT}" || true)"

# A forward started in a subshell is still stopped by the trap-equivalent.
(pf_ensure t2 ns svc/x "$PORT" 80 /) >/dev/null
check _pf_alive "$(_pf_dir)/t2.pid"
pf_stop_all
sleep 1
check test -z "$(pgrep -f "http.server ${PORT}" || true)"
if pgrep -f "sleep 300 ${MARK}" >/dev/null 2>&1; then echo "FAIL : sleep child leaked (subshell start)"; fails=$((fails + 1)); pkill -f "sleep 300 ${MARK}" || true; fi

if [ "$fails" -eq 0 ]; then echo "selftest PASSED"; else echo "selftest FAILED (${fails})"; exit 1; fi
