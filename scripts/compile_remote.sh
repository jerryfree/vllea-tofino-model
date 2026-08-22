#!/usr/bin/env bash
set -euo pipefail

# Run this script on an x86_64 host with an Intel P4 Studio/Tofino SDE tree and
# a compatible build container. Neither dependency is redistributed here.

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
experiment_root="${VLLEA_REFERENCE_ROOT:-$(cd "${script_dir}/.." && pwd)}"
studio_root="${OPEN_P4STUDIO_ROOT:?Set OPEN_P4STUDIO_ROOT to the P4 Studio/SDE source tree}"
image="${OPEN_P4STUDIO_IMAGE:-virtsat/open-p4studio-runtime:0e81a468930b}"
lut_entries="${VLLEA_LUT_ENTRIES:-4096}"

if (($#)); then
    capacities=("$@")
else
    capacities=(100 1000 10000 20000 30000 40000)
fi

test "$(uname -m)" = x86_64
test -L "${studio_root}/build/pkgsrc/p4-compilers/p4c/bf-p4c"
test -f "${studio_root}/build/pkgsrc/p4-compilers/p4c/p4c"
test -f "${experiment_root}/src/vllea_v1_reference.p4"
test -f "${experiment_root}/src/headers.p4"
docker image inspect "${image}" >/dev/null

run_id="$(date -u +%Y%m%dT%H%M%SZ)"
run_dir="${experiment_root}/results/run-${run_id}"
mkdir -p "${run_dir}"

git -C "${studio_root}" rev-parse HEAD >"${run_dir}/open-p4studio.commit"
docker run --rm --network none \
    --volume "${studio_root}:/open-p4studio:ro" \
    "${image}" \
    /open-p4studio/build/pkgsrc/p4-compilers/p4c/bf-p4c \
    --version >"${run_dir}/compiler.version" 2>&1 || true
docker image inspect --format '{{.Id}}' "${image}" >"${run_dir}/container-image.id"
uname -a >"${run_dir}/host.uname"
cp "${experiment_root}/src/vllea_v1_reference.p4" "${run_dir}/"
cp "${experiment_root}/src/headers.p4" "${run_dir}/"

for capacity in "${capacities[@]}"; do
    if ! [[ "${capacity}" =~ ^[1-9][0-9]*$ ]]; then
        echo "Invalid capacity: ${capacity}" >&2
        exit 2
    fi
    variant="capacity-${capacity}"
    variant_dir="${run_dir}/${variant}"
    output_dir="${variant_dir}/tofino"
    mkdir -p "${output_dir}"
    command_file="${variant_dir}/command.txt"
    cat >"${command_file}" <<EOF
bf-p4c --std p4-16 --target tofino --arch tna \\
  -DVLLEA_LINK_CAPACITY=${capacity} -DVLLEA_LUT_ENTRIES=${lut_entries} \\
  -I/open-p4studio/pkgsrc/p4-examples/p4_16_programs \\
  --bf-rt-schema /vllea-ref/results/run-${run_id}/${variant}/tofino/bf-rt.json \\
  -o /vllea-ref/results/run-${run_id}/${variant}/tofino -g \\
  /vllea-ref/src/vllea_v1_reference.p4
EOF
    start_ns="$(date +%s%N)"
    set +e
    docker run --rm --network none \
        --volume "${studio_root}:/open-p4studio:ro" \
        --volume "${experiment_root}:/vllea-ref:rw" \
        --workdir /open-p4studio/build/pkgsrc/p4-examples \
        "${image}" bash -lc "
            /open-p4studio/build/pkgsrc/p4-compilers/p4c/bf-p4c \\
              --std p4-16 --target tofino --arch tna \\
              -DVLLEA_LINK_CAPACITY=${capacity} \\
              -DVLLEA_LUT_ENTRIES=${lut_entries} \\
              -I/open-p4studio/pkgsrc/p4-examples/p4_16_programs \\
              --bf-rt-schema /vllea-ref/results/run-${run_id}/${variant}/tofino/bf-rt.json \\
              -o /vllea-ref/results/run-${run_id}/${variant}/tofino -g \\
              /vllea-ref/src/vllea_v1_reference.p4
        " >"${variant_dir}/compiler.log" 2>&1
    exit_code=$?
    set -e
    end_ns="$(date +%s%N)"
    elapsed="$(awk -v start="${start_ns}" -v end="${end_ns}" 'BEGIN { printf "%.3f", (end-start)/1000000000 }')"

    status="failed"
    resources="${output_dir}/pipe/logs/resources.json"
    if ((exit_code == 0)) && test -s "${resources}"; then
        status="success"
        python3 "${experiment_root}/scripts/summarize_resources.py" \
            "${resources}" --output "${variant_dir}/resource_summary.json"
        python3 "${experiment_root}/scripts/verify_bfrt.py" \
            "${output_dir}/bf-rt.json" --capacity "${capacity}" \
            --lut-entries "${lut_entries}" \
            --output "${variant_dir}/bfrt_verification.json"
    fi
    printf '{"capacity":%s,"lut_entries":%s,"status":"%s","exit_code":%s,"elapsed_seconds":%s}\n' \
        "${capacity}" "${lut_entries}" "${status}" "${exit_code}" "${elapsed}" \
        >"${variant_dir}/status.json"
    printf '%-8s capacity=%-6s elapsed=%ss\n' "${status}" "${capacity}" "${elapsed}"
done

python3 "${experiment_root}/scripts/summarize_run.py" "${run_dir}"
ln -sfn "run-${run_id}" "${experiment_root}/results/latest"
echo "Results: ${run_dir}"
