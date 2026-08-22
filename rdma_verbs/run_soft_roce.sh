#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VETH_CLIENT="${VLLEA_VETH_CLIENT:-vllea-rdma-c}"
VETH_SERVER="${VLLEA_VETH_SERVER:-vllea-rdma-s}"
RXE_CLIENT="${VLLEA_RXE_CLIENT:-rxe_vllea_c}"
RXE_SERVER="${VLLEA_RXE_SERVER:-rxe_vllea_s}"
RXE_TOPOLOGY="${VLLEA_RXE_TOPOLOGY:-self}"
CLIENT_ADDRESS="${VLLEA_CLIENT_ADDRESS:-192.0.2.1/24}"
SERVER_ADDRESS="${VLLEA_SERVER_ADDRESS:-192.0.2.2/24}"
KEEP_TOPOLOGY="${VLLEA_KEEP_RXE_TOPOLOGY:-0}"
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)"
RESULT_ROOT="${VLLEA_RXE_RESULT_ROOT:-${SCRIPT_DIR}/results}"
RESULT_DIR="${RESULT_ROOT}/run-${RUN_ID}"

created_veth=0
created_client_rxe=0
created_server_rxe=0

cleanup() {
    local exit_status=$?
    set +e
    if [[ "$KEEP_TOPOLOGY" == "1" ]]; then
        echo "INFO preserving $VETH_CLIENT/$VETH_SERVER and $RXE_CLIENT/$RXE_SERVER"
        return "$exit_status"
    fi
    if [[ "$created_client_rxe" == "1" ]]; then
        rdma link delete "$RXE_CLIENT" >/dev/null 2>&1
    fi
    if [[ "$created_server_rxe" == "1" ]]; then
        rdma link delete "$RXE_SERVER" >/dev/null 2>&1
    fi
    if [[ "$created_veth" == "1" ]]; then
        ip link delete dev "$VETH_CLIENT" >/dev/null 2>&1
    fi
    echo "INFO removed RXE devices and the test-only veth pair"
    return "$exit_status"
}

rdma_name_exists() {
    rdma link show | awk -v device_name="$1" '
        index($2, device_name "/") == 1 { found = 1 }
        END { exit !found }
    '
}

trap cleanup EXIT
trap 'exit 130' INT TERM

if [[ "${EUID}" -ne 0 ]]; then
    echo "error: run with sudo; creating veth/RXE devices requires root" >&2
    exit 2
fi
if [[ "$RXE_TOPOLOGY" != "self" && "$RXE_TOPOLOGY" != "dual" ]]; then
    echo "error: VLLEA_RXE_TOPOLOGY must be self or dual" >&2
    exit 2
fi

for required_command in awk cc ip rdma modprobe make; do
    if ! command -v "$required_command" >/dev/null 2>&1; then
        echo "error: missing command: $required_command" >&2
        exit 2
    fi
done

if ip link show dev "$VETH_CLIENT" >/dev/null 2>&1 ||
   ip link show dev "$VETH_SERVER" >/dev/null 2>&1; then
    echo "error: test veth name already exists; refusing to replace it" >&2
    exit 2
fi
if rdma_name_exists "$RXE_CLIENT" || rdma_name_exists "$RXE_SERVER"; then
    echo "error: test RXE name already exists; refusing to replace it" >&2
    exit 2
fi

modprobe rdma_rxe
ip link add "$VETH_CLIENT" type veth peer name "$VETH_SERVER"
created_veth=1
ip address add "$CLIENT_ADDRESS" dev "$VETH_CLIENT"
ip link set dev "$VETH_CLIENT" up
ip link set dev "$VETH_SERVER" up

rdma link add "$RXE_CLIENT" type rxe netdev "$VETH_CLIENT"
created_client_rxe=1
server_device="$RXE_CLIENT"
if [[ "$RXE_TOPOLOGY" == "dual" ]]; then
    ip address add "$SERVER_ADDRESS" dev "$VETH_SERVER"
    rdma link add "$RXE_SERVER" type rxe netdev "$VETH_SERVER"
    created_server_rxe=1
    server_device="$RXE_SERVER"
fi

echo "INFO topology=$RXE_TOPOLOGY client=$VETH_CLIENT/$RXE_CLIENT server_device=$server_device"
rdma link show | awk -v client="$RXE_CLIENT" -v server="$RXE_SERVER" '
    index($2, client "/") == 1 || index($2, server "/") == 1
'

make -C "$SCRIPT_DIR" all
mkdir -p "$RESULT_DIR"
uname -a >"$RESULT_DIR/uname.txt"
rdma link show >"$RESULT_DIR/rdma-link.txt"
ibv_devinfo >"$RESULT_DIR/ibv-devinfo.txt"
dpkg-query -W rdma-core libibverbs1 libibverbs-dev ibverbs-providers \
    >"$RESULT_DIR/packages.txt"
set +e
"$SCRIPT_DIR/rdma_verbs_selftest" \
    --client-dev "$RXE_CLIENT" \
    --server-dev "$server_device" \
    --strict-negative-status 2>&1 | tee "$RESULT_DIR/selftest.tap"
selftest_status=${PIPESTATUS[0]}
set -e
printf '{"schema":"vllea-rxe-verbs-run/v1","topology":"%s","status":"%s","exit_code":%s}\n' \
    "$RXE_TOPOLOGY" "$([[ $selftest_status -eq 0 ]] && echo success || echo failed)" \
    "$selftest_status" >"$RESULT_DIR/status.json"
ln -sfn "run-${RUN_ID}" "$RESULT_ROOT/latest"
echo "EVIDENCE=$RESULT_DIR"
exit "$selftest_status"
