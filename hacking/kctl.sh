#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Safe kubectl wrapper: always targets the local kind cluster "vpa-lab" using a
# repo-local kubeconfig, never the user's default kubeconfig/contexts.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export KUBECONFIG="${ROOT}/hacking/.kubeconfig"
exec kubectl --context kind-vpa-lab "$@"
