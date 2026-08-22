#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
experiment_root="${VLLEA_REFERENCE_ROOT:-$(cd "${script_dir}/.." && pwd)}"
studio_root="${OPEN_P4STUDIO_ROOT:?Set OPEN_P4STUDIO_ROOT to the P4 Studio/SDE source tree}"
image="${OPEN_P4STUDIO_IMAGE:-virtsat/open-p4studio-runtime:0e81a468930b}"
container="${VLLEA_V1_MODEL_CONTAINER:-vllea-v1-reference-model}"
profile="vllea_v1_reference"
runtime_root="${experiment_root}/runtime"
test_root="${studio_root}/pkgsrc/p4-examples/p4_16_programs/${profile}"
install_root="${studio_root}/install/share/tofinopd/${profile}"
target_conf="${studio_root}/install/share/p4/targets/tofino/${profile}.conf"
log_root="${runtime_root}/results/model"

test -x "${experiment_root}/scripts/compile_remote.sh"
test -x "${studio_root}/install/bin/tofino-model"
test -x "${studio_root}/install/bin/bf_switchd"
test -f "${runtime_root}/ports.json"
test -f "${runtime_root}/${profile}.conf"
test -f "${runtime_root}/test.py"
docker image inspect "${image}" >/dev/null
if docker container inspect "${container}" >/dev/null 2>&1; then
    echo "Refusing to replace existing container ${container}" >&2
    exit 1
fi

"${experiment_root}/scripts/compile_remote.sh" 100
compiled="$(readlink -f "${experiment_root}/results/latest/capacity-100/tofino")"
test -s "${compiled}/bf-rt.json"
test -s "${compiled}/pipe/context.json"
test -s "${compiled}/pipe/tofino.bin"

install -d "${install_root}/pipe" "${test_root}" "$(dirname "${target_conf}")" \
    "${log_root}/tofino-model"
install -m 0644 "${compiled}/bf-rt.json" "${install_root}/bf-rt.json"
install -m 0644 "${compiled}/pipe/context.json" "${install_root}/pipe/context.json"
install -m 0644 "${compiled}/pipe/tofino.bin" "${install_root}/pipe/tofino.bin"
install -m 0644 "${runtime_root}/${profile}.conf" "${target_conf}"
install -m 0644 "${runtime_root}/ports.json" "${test_root}/ports.json"
install -m 0644 "${runtime_root}/test.py" "${test_root}/test.py"
install -m 0644 "${experiment_root}/src/headers.p4" "${test_root}/headers.p4"
install -m 0644 "${experiment_root}/src/vllea_v1_reference.p4" \
    "${test_root}/vllea_v1_reference.p4"
ln -sfn ../common "${test_root}/common"

mkdir -p /dev/hugepages
# Online expansion is attempted so this instance may coexist with another
# model. On this host, starting one model/switchd pair reduces HugePages_Free by
# about 74 pages; the separate DPDK runtime accounts for other allocated pages.
required_hugepages="${VLLEA_V1_REQUIRED_HUGEPAGES:-400}"
hugepages="$(sysctl -n vm.nr_hugepages)"
if (( hugepages < required_hugepages )); then
    sysctl -w "vm.nr_hugepages=${required_hugepages}" >/dev/null
fi
free_hugepages="$(awk '/^HugePages_Free:/ {print $2}' /proc/meminfo)"
required_free_hugepages="${VLLEA_V1_REQUIRED_FREE_HUGEPAGES:-74}"
if (( free_hugepages < required_free_hugepages )); then
    echo "Need at least ${required_free_hugepages} free 2-MiB hugepages; found ${free_hugepages}." >&2
    echo "Stop another Tofino switchd instance or provide more hugepages." >&2
    exit 1
fi

cleanup_on_error() {
    status=$?
    if (( status != 0 )); then
        docker stop --time 5 "${container}" >/dev/null 2>&1 || true
        docker rm "${container}" >/dev/null 2>&1 || true
    fi
    exit "${status}"
}
trap cleanup_on_error EXIT

docker run -d \
    --name "${container}" \
    --privileged \
    --network none \
    --volume "${experiment_root}:/vllea-reference:rw" \
    --volume "${studio_root}:/open-p4studio:rw" \
    --volume /dev/hugepages:/dev/hugepages \
    --workdir /open-p4studio \
    "${image}" sleep infinity >/dev/null

docker exec "${container}" bash -lc '
    export SDE=/open-p4studio
    export SDE_INSTALL=${SDE}/install
    export PATH=${SDE_INSTALL}/bin:${PATH}
    ${SDE_INSTALL}/bin/veth_setup.sh
    for interface in veth0 veth1 veth2 veth3 veth4 veth5; do
        ip link set dev "${interface}" mtu 9000
    done
'

container_experiment="/vllea-reference"
docker exec -d "${container}" bash -lc "
    export SDE=/open-p4studio
    export SDE_INSTALL=\${SDE}/install
    export PATH=\${SDE_INSTALL}/bin:\${PATH}
    export LD_LIBRARY_PATH=\${SDE_INSTALL}/lib:/usr/local/lib
    if test -f \${SDE_INSTALL}/share/environment; then
        dependencies=\$(realpath \"\$(grep -Po 'SDE_DEPENDENCIES=(\\K.+)' \${SDE_INSTALL}/share/environment)\")
        export LD_LIBRARY_PATH=\${dependencies}/lib:\${LD_LIBRARY_PATH}
    fi
    exec \${SDE}/run_tofino_model.sh -p ${profile} \\
        -c ${container_experiment}/runtime/${profile}.conf \\
        -f ${container_experiment}/runtime/ports.json \\
        --arch tofino --no-port-monitor \\
        --log-dir ${container_experiment}/runtime/results/model/tofino-model \\
        > ${container_experiment}/runtime/results/model/model.stdout.log 2>&1
"

sleep 3
docker exec -d "${container}" bash -lc "
    export SDE=/open-p4studio
    export SDE_INSTALL=\${SDE}/install
    export PATH=\${SDE_INSTALL}/bin:\${PATH}
    export LD_LIBRARY_PATH=\${SDE_INSTALL}/lib:/usr/local/lib
    if test -f \${SDE_INSTALL}/share/environment; then
        dependencies=\$(realpath \"\$(grep -Po 'SDE_DEPENDENCIES=(\\K.+)' \${SDE_INSTALL}/share/environment)\")
        export LD_LIBRARY_PATH=\${dependencies}/lib:\${LD_LIBRARY_PATH}
    fi
    exec bf_switchd --install-dir \${SDE_INSTALL} \\
        --conf-file ${container_experiment}/runtime/${profile}.conf \\
        --background --init-mode=cold --status-port 7777 \\
        --server-listen-local-only --bfrt-grpc-port 50052 \\
        > ${container_experiment}/runtime/results/model/switchd.stdout.log 2>&1
"

ready=0
for _attempt in $(seq 1 90); do
    if docker exec "${container}" bash -lc \
        'exec 3<>/dev/tcp/127.0.0.1/50052' >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 1
done
if (( ready == 0 )); then
    tail -100 "${log_root}/switchd.stdout.log" >&2 || true
    exit 1
fi

docker exec "${container}" pgrep -a tofino-model
docker exec "${container}" pgrep -a bf_switchd
trap - EXIT
echo "VLLEA V1 reference model ready: ${container}; BF-RT 127.0.0.1:50052"
