#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
experiment_root="${VLLEA_REFERENCE_ROOT:-$(cd "${script_dir}/.." && pwd)}"
container="${VLLEA_V1_MODEL_CONTAINER:-vllea-v1-reference-model}"
run_id="$(date -u +%Y%m%dT%H%M%SZ)"
result_dir="${experiment_root}/runtime/results/run-${run_id}"
current_dir="${experiment_root}/runtime/results/current"

docker container inspect "${container}" >/dev/null
mkdir -p "${result_dir}" "${current_dir}"
rm -f "${current_dir}/packet_assertions.json" \
    "${current_dir}/round_trip.pcap" \
    "${current_dir}/endpoint-evidence.json" \
    "${current_dir}/endpoint.ready" \
    "${current_dir}/endpoint.pid"

container_current="/vllea-reference/runtime/results/current"
container_endpoint="/vllea-reference/runtime/endpoint"
docker exec -d "${container}" bash -lc "
    echo \$\$ > ${container_current}/endpoint.pid
    export PYTHONPATH=${container_endpoint}
    exec python3 ${container_endpoint}/run_endpoint.py \\
        --interface veth5 \\
        --evidence ${container_current}/endpoint-evidence.json \\
        --ready-file ${container_current}/endpoint.ready \\
        --mr-size 0x80000 --expected-requests 14 --idle-timeout 60 \\
        > ${container_current}/endpoint.log 2>&1
"

endpoint_ready=0
for _attempt in $(seq 1 50); do
    if test -s "${current_dir}/endpoint.ready"; then
        endpoint_ready=1
        break
    fi
    sleep 0.1
done
if (( endpoint_ready == 0 )); then
    cat "${current_dir}/endpoint.log" >&2 || true
    exit 1
fi

cleanup_endpoint() {
    if test -s "${current_dir}/endpoint.pid"; then
        endpoint_pid="$(cat "${current_dir}/endpoint.pid")"
        docker exec "${container}" kill -TERM "${endpoint_pid}" >/dev/null 2>&1 || true
    fi
}
trap cleanup_endpoint EXIT

docker exec \
    "${container}" bash -lc '
        export SDE=/open-p4studio
        export SDE_INSTALL=${SDE}/install
        export PATH=${SDE_INSTALL}/bin:${PATH}
        exec ${SDE}/run_p4_tests.sh -p vllea_v1_reference \
            --arch tofino --target asic-model --no-veth
    ' 2>&1 | tee "${result_dir}/ptf.log"

test -s "${current_dir}/packet_assertions.json"
test -s "${current_dir}/round_trip.pcap"
for _attempt in $(seq 1 50); do
    test -s "${current_dir}/endpoint-evidence.json" && break
    sleep 0.1
done
test -s "${current_dir}/endpoint-evidence.json"
install -m 0644 "${current_dir}/packet_assertions.json" \
    "${result_dir}/packet_assertions.json"
install -m 0644 "${current_dir}/round_trip.pcap" "${result_dir}/round_trip.pcap"
install -m 0644 "${current_dir}/endpoint-evidence.json" \
    "${result_dir}/endpoint-evidence.json"
install -m 0644 "${current_dir}/endpoint.log" "${result_dir}/endpoint.log"
python3 -c 'import json,sys; result=json.load(open(sys.argv[1])); assert result["status"] == "success", result' \
    "${result_dir}/packet_assertions.json"
python3 -c 'import json,sys; result=json.load(open(sys.argv[1])); assert result["counters"]["accepted_writes"] == 7, result; assert result["counters"]["accepted_reads"] == 7, result; assert result["counters"]["rejections"] == 0, result' \
    "${result_dir}/endpoint-evidence.json"
ln -sfn "run-${run_id}" "${experiment_root}/runtime/results/latest"
trap - EXIT
echo "EVIDENCE=${result_dir}"
