# Tofino Model and independent RDMA-memory endpoint validation

This runtime is isolated in a dedicated container. It loads the compiled
`vllea_v1_reference` binary and
uses three model ports:

| Device port | PTF veth | Role |
|---:|---:|---|
| 0 | `veth1` | source packets and timer trigger |
| 1 | `veth3` | released-packet destination |
| 2 | `veth5` | independent memory-backed endpoint |

PTF is only the source/timer generator and packet-visible assertion driver.
`endpoint/run_endpoint.py` is a separate AF_PACKET process bound to `veth5`.
Its `MemoryEndpoint` owns a byte-array memory region, accepts only the configured
QPN/RKey/address range and exact lengths, detects unread-record overwrite,
stores WRITE data at the addressed offset, and consumes the record on READ.
It constructs a BTH/AETH READ response containing the saved context and exact
original Ethernet frame. Every accepted operation or rejection is written to
machine-readable evidence independently of the PTF assertions.

The executable `model-v1.1` profile uses a 32-byte versioned context, 64-KiB
wheel slots, 32 records per slot, and a 2-KiB record stride. Remote address is
`base + (slot << 16) + (record_index << 11)`. WRITE length is exactly context
plus original frame; READ length is one record. WRITE and READ share one
per-QP PSN sequence. The P4 receive path admits responses only from device port
2, validates opcode and context fields, then forwards or drops according to the
saved decision.

## Run

On a dedicated x86_64 Linux experiment host:

```bash
cd /path/to/vllea-tofino-model
scripts/start_model_runtime.sh
scripts/run_model_packet_test.sh
scripts/stop_model_runtime.sh
```

The startup script recompiles a 100-link variant, stages its BF-RT schema,
context, and `tofino.bin` under the pinned Open P4 Studio installation, creates
the dedicated container, and waits for BF-RT on `127.0.0.1:50052`.

On the archived host, starting one Tofino model/switchd pair reduced the host's
free 2-MiB hugepages by about 74. Startup
requires at least 74 free pages and refuses to replace an existing container.
If another model prevents allocation, stop it only through
its own lifecycle script and restore it after this test.

Each successful run contains:

- `ptf.log`: BF-RT/PTF pass/fail output;
- `packet_assertions.json`: parsed LinkID, slot/record, address, QPN, RKey, PSN,
  lengths, drop flag, hashes, and path assertions;
- `endpoint-evidence.json`: endpoint configuration, accepted/rejected counters,
  memory offsets, record state, and request hashes;
- `endpoint.log`: endpoint lifecycle/error output; and
- `round_trip.pcap`: all packet-visible frames used by the assertions.

## Functional matrix

The final run covers normal forwarding, saved-drop enforcement after the
memory round trip, two same-slot packets released in FIFO order, the actual
`flow_to_link` table path without the test shim, inactive-link rejection before
offload, rejection of a response from the wrong ingress port, and byte-exact
round trips for minimum 64-byte and maximum untagged 1,500-byte frames.

The endpoint unit suite additionally covers malformed opcode, QPN, RKey,
address, length, context, overwrite, empty-read, and replay/consume cases.

## Protocol boundary

This validates packet-visible P4 behavior and a strict software memory-server
contract, not full RDMA transport conformance. The endpoint does not compute
ICRC, register memory with a NIC, execute verbs, acknowledge/retry packets,
exercise PFC, or measure DMA latency/throughput. Standard RNIC interoperability
therefore requires ICRC and QP/ACK integration or an explicit protocol adapter.
The complementary `../rdma_verbs` test validates real `libibverbs` and RXE
memory semantics without claiming that its RoCEv2 wire path is connected to
the model's project-specific RoCEv1-style profile.
