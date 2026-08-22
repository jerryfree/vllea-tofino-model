# RXE/libibverbs functional self-test

This directory closes a specific gap in the V1 reference evaluation: unlike
`../runtime/test.py`, this test executes real `libibverbs` objects and the Linux
Soft-RoCE (RXE) provider. It creates protection domains (PDs), completion queues
(CQs), registered memory regions (MRs), and paired reliable-connected (RC) queue
pairs (QPs), then verifies:

1. an RDMA WRITE changes the memory-side registered buffer;
2. an RDMA READ returns the exact memory-side bytes to the requester;
3. an RDMA WRITE with RKey zero is rejected; and
4. an RDMA WRITE that starts inside an MR but crosses its end is rejected.

For both negative cases the test also snapshots the full remote MR and checks
that a rejected operation did not modify it.

Every negative case uses a new RC QP pair because a remote protection error
normally places the requester QP in the error state. By default, the test opens
one RXE provider twice and connects two independent RC QPs on it. This is the
reproducible same-host mode: two RXE devices in one Linux network namespace
cannot use their veth path because both endpoint IPs become local routes. The
QPs, MRs, work requests, completions, RKey checks, and RXE transport are real;
only the network path is local to one RXE device.

## Relationship to the Tofino Model test

This is the memory-server/verbs layer of the validation, not a claim that the
current V1 P4 packet format is directly interoperable with an RNIC. The
corrected V1.1 reference emits exact-length RoCEv1-style requests and parses a
BTH/AETH READ response, but it still omits ICRC and uses a project-specific
record prefix.
Therefore:

- `../runtime/test.py` remains the packet-visible test of the Tofino Model's
  WRITE/READ construction, context preservation, release, and drop decision;
- this self-test proves that the proposed server-side operations can be backed
  by real PD/CQ/RC-QP/MR and RXE memory-protection semantics; and
- direct Model-to-RXE interoperability still needs ICRC and a standards-based
  QP bootstrap/ACK path, or an explicitly identified protocol adapter.

This separation prevents a synthetic PTF response from being reported as
verbs/RNIC conformance.

## Requirements

Run on a Linux host with:

- `rdma-core`/`libibverbs` development headers and RXE provider;
- `iproute2` with the `rdma` command;
- the `rdma_rxe` kernel module; and
- root privileges for creating the temporary veth and RXE devices.

For Debian/Ubuntu, the usual packages are `build-essential`, `pkg-config`,
`libibverbs-dev`, `rdma-core`, and `iproute2`. The kernel must include
`CONFIG_RDMA_RXE`. No hardware RDMA NIC, PFC fabric, or Tofino ASIC is required.

## One-command run

```bash
cd rdma_verbs
sudo ./run_soft_roce.sh
```

The runner refuses to overwrite pre-existing interfaces. It creates only:

```text
vllea-rdma-c (192.0.2.1/24) <---- veth ----> vllea-rdma-s
       |
  rxe_vllea_c (opened twice; two independent RC QPs)
```

It builds the test, runs strict negative-completion checks, stores TAP output,
`rdma link`, `ibv_devinfo`, package versions, and status JSON under
`results/run-*`, then removes the RXE device and veth pair. Set
`VLLEA_KEEP_RXE_TOPOLOGY=1` to retain them for inspection. If a retained run or
an interrupted shell leaves them behind, remove exactly those test resources:

```bash
sudo ./cleanup_rxe.sh --yes
```

The four TAP-style `ok` lines and final `PASS` line are the run evidence. The
program also prints the chosen GIDs and the actual PD, CQ, QP, MR, LKey, and RKey
values, which makes it possible to distinguish a real verbs run from the PTF
memory dictionary.

A compact, previously recorded successful run is retained in
[`../results/soft-roce`](../results/soft-roce).

Environment variables can select collision-free names and addresses:

| Variable | Default |
|---|---|
| `VLLEA_VETH_CLIENT` | `vllea-rdma-c` |
| `VLLEA_VETH_SERVER` | `vllea-rdma-s` |
| `VLLEA_RXE_CLIENT` | `rxe_vllea_c` |
| `VLLEA_RXE_SERVER` | `rxe_vllea_s` |
| `VLLEA_CLIENT_ADDRESS` | `192.0.2.1/24` |
| `VLLEA_SERVER_ADDRESS` | `192.0.2.2/24` |
| `VLLEA_RXE_TOPOLOGY` | `self` (`dual` requires separate routing domains) |
| `VLLEA_RXE_RESULT_ROOT` | `./results` |

## Manual run or existing RXE devices

Build and list devices:

```bash
make
ibv_devices
rdma link show
```

Then run against any two active RoCE/RXE devices (the same device may be named
twice for a local-provider smoke test):

```bash
./rdma_verbs_selftest \
  --client-dev rxe_vllea_c \
  --server-dev rxe_vllea_s \
  --strict-negative-status
```

The program automatically prefers an IPv4-mapped GID and otherwise selects the
first non-zero GID. Use `--client-gid-index` and `--server-gid-index` when a host
has multiple VLAN/RoCE GIDs and deterministic selection is required. Without
`--strict-negative-status`, any failed work completion is accepted as proof of
rejection; strict mode requires the RXE-expected `IBV_WC_REM_ACCESS_ERR`.

## Scope and deferred tests

The self-test validates control/data-path correctness and memory protection. It
does not measure line rate, PCIe DMA latency, congestion control, PFC, RNIC
offloads, or hardware queue scaling. Those require physical RDMA adapters and
remain explicitly deferred. It also does not alter or stop the V2 Model, Docker
containers, hugepages, or existing network interfaces.
