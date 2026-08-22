# VLLEA V1 software RDMA endpoint

This directory contains a dependency-free memory endpoint for functional tests
of the V1 Tofino model. It deliberately implements the model's RoCEv1-style
test protocol, not a claim of interoperability with an RNIC. The live
`model-v1.1` dialect uses exact request lengths, a 32-byte versioned record,
2-KiB record addressing within each 64-KiB time-wheel slot, and
BTH+AETH+record READ responses. It still omits ICRC and connection setup.

`legacy-v1` accepts the model's current fixed reservations (2048-byte WRITE and
65536-byte READ) even when the Ethernet frame carries fewer bytes. `strict-v1`
requires exact GRH/RETH lengths and a `VLR1` record header with body length,
packet length, FIFO sequence, flags, and CRC32. In both modes the endpoint
stores the serialized record at the requested virtual address in a bytearray
memory region. Multiple WRITEs to one aligned slot append without overwrite;
one READ returns one response per record in FIFO order.

`model-v1.1` is the live Tofino integration profile. The P4 program allocates
up to 32 unique addresses per slot and emits one 2-KiB READ per record. The
endpoint writes exact bytes into its memory region, rejects unread-address
overwrite, returns one AETH response, and clears the consumed record.
`run_endpoint.py` binds the endpoint to `veth5` with AF_PACKET, so PTF only
drives and observes requests/responses; it no longer fabricates a successful
memory response.

Run the portable tests without PTF, BFRT, Docker, root, or an RDMA NIC:

```sh
python3 -m unittest discover -s runtime/endpoint -p 'test_*.py' -v
```

The main integration API is `MemoryEndpoint.process(frame)`. A WRITE returns an
empty list; a READ returns zero or more complete response frames. Validation
failures raise `RdmaProtocolError` with a stable `code`. `inject_fault()`
provides deterministic opcode, QPN, RKey, address, length, PSN, GRH-length,
record-CRC, and truncation faults. `write_evidence(path)` emits JSON containing
configuration, memory hash, counters, and an ordered event trace.
