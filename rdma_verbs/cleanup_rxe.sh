#!/usr/bin/env bash
set -euo pipefail

VETH_CLIENT="${VLLEA_VETH_CLIENT:-vllea-rdma-c}"
VETH_SERVER="${VLLEA_VETH_SERVER:-vllea-rdma-s}"
RXE_CLIENT="${VLLEA_RXE_CLIENT:-rxe_vllea_c}"
RXE_SERVER="${VLLEA_RXE_SERVER:-rxe_vllea_s}"

if [[ "${1:-}" != "--yes" ]]; then
    echo "Usage: sudo $0 --yes" >&2
    echo "Deletes only: $RXE_CLIENT, $RXE_SERVER, $VETH_CLIENT/$VETH_SERVER" >&2
    exit 2
fi
if [[ "${EUID}" -ne 0 ]]; then
    echo "error: run with sudo" >&2
    exit 2
fi

rdma link delete "$RXE_CLIENT" >/dev/null 2>&1 || true
rdma link delete "$RXE_SERVER" >/dev/null 2>&1 || true
ip link delete dev "$VETH_CLIENT" >/dev/null 2>&1 || true

echo "Removed RXE devices $RXE_CLIENT/$RXE_SERVER and veth pair $VETH_CLIENT/$VETH_SERVER."
