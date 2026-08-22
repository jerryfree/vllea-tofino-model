"""VLLEA V1.1 Tofino Model regression with an external memory endpoint.

PTF drives source and destination ports while ``endpoint/run_endpoint.py`` owns
the memory-server role on port 2. PTF still observes requests to make their
packet-visible fields part of the test evidence; it never constructs a success
response itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import time
from pathlib import Path

import bfrt_grpc.client as gc
from bfruntime_client_base_tests import BfRuntimeTest
import ptf.testutils as testutils


PROGRAM = "vllea_v1_reference"
ETHERTYPE_LINK_SHIM = 0x88B6
ETHERTYPE_TIMER = 0x88B5
ETHERTYPE_ROCE = 0x8915
RDMA_WRITE_ONLY = 0x0A
RDMA_READ_REQUEST = 0x0C
RDMA_READ_RESPONSE_ONLY = 0x10
TIMER_ADVANCE_AND_READ = 1
TIMER_READ_CURRENT = 2

SOURCE_PORT = 0
DESTINATION_PORT = 1
RDMA_PORT = 2
FORWARD_LINK = 1
DROP_LINK = 2
INACTIVE_LINK = 3
QPN = 0x010203
RKEY = 0xA1B2C3D4
ADDRESS_HIGH = 0x00000001
ADDRESS_LOW = 0
SERVER_GID = 0x20010DB8000000000000000000000002
SERVER_DST_MAC = "02:00:00:00:02:02"
SERVER_SRC_MAC = "02:00:00:00:02:01"

ETH_LEN = 14
GRH_LEN = 40
BTH_LEN = 12
RETH_LEN = 16
CONTEXT_LEN = 32
BTH_OFFSET = ETH_LEN + GRH_LEN
RETH_OFFSET = BTH_OFFSET + BTH_LEN
CONTEXT_OFFSET = RETH_OFFSET + RETH_LEN
INNER_OFFSET = CONTEXT_OFFSET + CONTEXT_LEN
AETH_OFFSET = BTH_OFFSET + BTH_LEN
RESPONSE_CONTEXT_OFFSET = AETH_OFFSET + 4
RESPONSE_INNER_OFFSET = RESPONSE_CONTEXT_OFFSET + CONTEXT_LEN
QP_INDEX = 0
RECORD_STRIDE = 2048


def mac(value: str) -> int:
    return int(value.replace(":", ""), 16)


def u16(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 2], "big")


def u24(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 3], "big")


def u32(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 4], "big")


def u64(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 8], "big")


def write_ethernet_pcap(path: Path, frames: list[bytes]) -> None:
    """Write a classic little-endian PCAP without a Scapy dependency."""
    with path.open("wb") as output:
        output.write(struct.pack("<IHHIIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))
        for frame in frames:
            timestamp = time.time()
            seconds = int(timestamp)
            microseconds = int((timestamp - seconds) * 1_000_000)
            output.write(
                struct.pack("<IIII", seconds, microseconds, len(frame), len(frame))
            )
            output.write(frame)


class RdmaWireAssertions:
    """Validate requests observed beside the independent memory endpoint."""

    def __init__(self, record):
        self.record = record

    def accept_write(self, frame: bytes, expected_original: bytes, expected_link: int,
                     expected_slot: int, expected_record: int,
                     expected_drop: int, expected_psn: int) -> dict:
        if u16(frame, 12) != ETHERTYPE_ROCE:
            raise AssertionError("offload frame is not RoCEv1")
        if frame[BTH_OFFSET] != RDMA_WRITE_ONLY:
            raise AssertionError("offload frame is not RDMA WRITE only")
        if u24(frame, BTH_OFFSET + 5) != QPN:
            raise AssertionError("unexpected QPN in WRITE")
        address = u64(frame, RETH_OFFSET)
        if u32(frame, RETH_OFFSET + 8) != RKEY:
            raise AssertionError("unexpected RKey in WRITE")
        if u24(frame, BTH_OFFSET + 9) != expected_psn:
            raise AssertionError("unexpected PSN in WRITE")
        address = u64(frame, RETH_OFFSET)
        expected_address = (
            (ADDRESS_HIGH << 32)
            + (expected_slot << 16)
            + (expected_record << 11)
        )
        if address != expected_address:
            raise AssertionError("WRITE address does not identify slot/record")
        if u16(frame, CONTEXT_OFFSET) != 0x564C:
            raise AssertionError("record magic was not attached")
        if frame[CONTEXT_OFFSET + 2] != 1:
            raise AssertionError("record version was not attached")
        if frame[CONTEXT_OFFSET + 3] != expected_drop:
            raise AssertionError("drop flag was not attached")
        declared = u32(frame, CONTEXT_OFFSET + 4)
        original_length = u32(frame, CONTEXT_OFFSET + 8)
        if declared != CONTEXT_LEN + len(expected_original):
            raise AssertionError("record length does not match emitted bytes")
        if original_length != len(expected_original):
            raise AssertionError("original length was not attached")
        if u32(frame, RETH_OFFSET + 12) != declared:
            raise AssertionError("RETH length differs from record length")
        if u16(frame, ETH_LEN + 4) != BTH_LEN + RETH_LEN + declared:
            raise AssertionError("GRH payload length differs from frame")
        if u32(frame, CONTEXT_OFFSET + 12) != expected_link:
            raise AssertionError("context LinkID was not attached")
        if u32(frame, CONTEXT_OFFSET + 16) != expected_slot:
            raise AssertionError("time-wheel release slot was not attached")
        if u32(frame, CONTEXT_OFFSET + 20) != expected_record:
            raise AssertionError("record index was not attached")
        if u32(frame, CONTEXT_OFFSET + 28) != DESTINATION_PORT:
            raise AssertionError("final egress port was not attached")
        if frame[INNER_OFFSET:] != expected_original:
            raise AssertionError("encapsulated original packet changed")
        self.record("rdma_write", frame)
        return {
            "address": address,
            "link_id": expected_link,
            "release_slot": expected_slot,
            "record_index": expected_record,
            "drop_flag": expected_drop,
            "qpn": QPN,
            "rkey": RKEY,
            "psn": expected_psn,
            "dma_length": declared,
        }

    def accept_read(self, frame: bytes, expected_slot: int,
                    expected_record: int, expected_psn: int) -> dict:
        if u16(frame, 12) != ETHERTYPE_ROCE:
            raise AssertionError("timer output is not RoCEv1")
        if frame[BTH_OFFSET] != RDMA_READ_REQUEST:
            raise AssertionError("timer output is not RDMA READ request")
        address = u64(frame, RETH_OFFSET)
        expected_address = (
            (ADDRESS_HIGH << 32)
            + (expected_slot << 16)
            + (expected_record << 11)
        )
        if address != expected_address:
            raise AssertionError("READ requested the wrong slot/record address")
        if u24(frame, BTH_OFFSET + 9) != expected_psn:
            raise AssertionError("unexpected PSN in READ")
        if u32(frame, RETH_OFFSET + 12) != RECORD_STRIDE:
            raise AssertionError("unexpected READ length")
        if len(frame) != CONTEXT_OFFSET:
            raise AssertionError("READ request carries a non-standard payload")
        if u16(frame, ETH_LEN + 4) != BTH_LEN + RETH_LEN:
            raise AssertionError("READ GRH payload length is not exact")
        self.record("rdma_read_request", frame)
        return {
            "address": address,
            "release_slot": expected_slot,
            "record_index": expected_record,
            "psn": expected_psn,
        }

    def accept_response(self, frame: bytes, expected_original: bytes,
                        expected_link: int, expected_slot: int,
                        expected_record: int, expected_drop: int) -> dict:
        if u16(frame, 12) != ETHERTYPE_ROCE:
            raise AssertionError("response is not RoCEv1-style")
        if frame[BTH_OFFSET] != RDMA_READ_RESPONSE_ONLY:
            raise AssertionError("endpoint did not emit READ response only")
        if u16(frame, ETH_LEN + 4) != (
            BTH_LEN + 4 + CONTEXT_LEN + len(expected_original)
        ):
            raise AssertionError("response GRH length is not exact")
        if u16(frame, RESPONSE_CONTEXT_OFFSET) != 0x564C:
            raise AssertionError("response record magic is invalid")
        if frame[RESPONSE_CONTEXT_OFFSET + 2] != 1:
            raise AssertionError("response record version is invalid")
        if frame[RESPONSE_CONTEXT_OFFSET + 3] != expected_drop:
            raise AssertionError("response drop flag changed")
        if u32(frame, RESPONSE_CONTEXT_OFFSET + 12) != expected_link:
            raise AssertionError("response LinkID changed")
        if u32(frame, RESPONSE_CONTEXT_OFFSET + 16) != expected_slot:
            raise AssertionError("response release slot changed")
        if u32(frame, RESPONSE_CONTEXT_OFFSET + 20) != expected_record:
            raise AssertionError("response record index changed")
        if frame[RESPONSE_INNER_OFFSET:] != expected_original:
            raise AssertionError("response original frame changed")
        self.record("rdma_read_response", frame)
        return {
            "release_slot": expected_slot,
            "record_index": expected_record,
            "drop_flag": expected_drop,
            "packet_length": len(expected_original),
        }


class VlleaV1RdmaRoundTripTest(BfRuntimeTest):
    def setUp(self):
        BfRuntimeTest.setUp(self, client_id=0, p4_name=PROGRAM)
        self.target = gc.Target(device_id=0, pipe_id=0xFFFF)
        self.info = self.interface.bfrt_info_get(PROGRAM)
        self.entries = []
        self.frames = []
        self.result = {
            "status": "running",
            "program": PROGRAM,
            "topology": {
                "source_port": SOURCE_PORT,
                "destination_port": DESTINATION_PORT,
                "fake_rdma_port": RDMA_PORT,
            },
            "cases": {},
            "frames": [],
        }
        self.rdma = RdmaWireAssertions(self._record)
        self.next_psn = 0
        self._reset_state()
        self._program_pipeline()

    def tearDown(self):
        for table, key in reversed(self.entries):
            try:
                table.entry_del(self.target, [key])
            except Exception:
                pass
        self._write_artifacts()
        BfRuntimeTest.tearDown(self)

    def _record(self, label: str, frame: bytes):
        raw = bytes(frame)
        self.frames.append(raw)
        self.result["frames"].append(
            {
                "label": label,
                "length": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )

    def _write_artifacts(self):
        output = os.environ.get("VLLEA_V1_RUNTIME_ARTIFACT_DIR")
        if not output:
            output = testutils.test_param_get("artifact_dir")
        if not output:
            artifact_id = testutils.test_param_get("artifact_id")
            if artifact_id is not None:
                output = (
                    "/vllea-reference/runtime/results/"
                    f"run-{artifact_id}"
                )
        if not output:
            output = "/vllea-reference/runtime/results/current"
        directory = Path(output)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "packet_assertions.json").write_text(
            json.dumps(self.result, indent=2, sort_keys=True) + "\n"
        )
        if self.frames:
            write_ethernet_pcap(directory / "round_trip.pcap", self.frames)

    def _add(self, table_name, key_tuples, action, data_tuples=()):
        table = self.info.table_get(table_name)
        key = table.make_key(list(key_tuples))
        data = table.make_data(list(data_tuples), action)
        table.entry_add(self.target, [key], [data])
        self.entries.append((table, key))
        next(table.entry_get(self.target, [key], {"from_hw": True}))

    def _add_meter(self, index: int):
        table = self.info.table_get("SwitchIngress.rate_meter")
        key = table.make_key([gc.KeyTuple("$METER_INDEX", index)])
        data = table.make_data(
            [
                gc.DataTuple("$METER_SPEC_CIR_KBPS", 10_000_000),
                gc.DataTuple("$METER_SPEC_PIR_KBPS", 10_000_000),
                gc.DataTuple("$METER_SPEC_CBS_KBITS", 1_000_000),
                gc.DataTuple("$METER_SPEC_PBS_KBITS", 1_000_000),
            ]
        )
        table.entry_add(self.target, [key], [data])
        self.entries.append((table, key))

    def _write_register(self, table_name: str, field_name: str, index: int,
                        value: int):
        table = self.info.table_get(table_name)
        key = table.make_key([gc.KeyTuple("$REGISTER_INDEX", index)])
        data = table.make_data([gc.DataTuple(field_name, value)])
        table.entry_mod(self.target, [key], [data])

    def _reset_state(self):
        self._write_register(
            "SwitchIngress.front_slot_register",
            "SwitchIngress.front_slot_register.f1",
            0,
            0,
        )
        self._write_register(
            "SwitchIngress.slot_boundary_register",
            "SwitchIngress.slot_boundary_register.f1",
            0,
            0,
        )
        for link_id in (FORWARD_LINK, DROP_LINK, INACTIVE_LINK):
            for table_name in (
                "psn_register",
                "last_seen_register",
                "token_register",
            ):
                self._write_register(
                    f"SwitchIngress.{table_name}",
                    f"SwitchIngress.{table_name}.f1",
                    link_id,
                    0,
                )
        self._write_register(
            "SwitchIngress.psn_register",
            "SwitchIngress.psn_register.f1",
            QP_INDEX,
            0,
        )

    def _link_profile(self, link_id: int, active: int, loss_threshold: int):
        self._add(
            "SwitchIngress.link_profile",
            (gc.KeyTuple("meta.link_id", link_id),),
            "SwitchIngress.set_link_profile",
            (
                gc.DataTuple("active", active),
                gc.DataTuple("delay_slots", 1),
                gc.DataTuple("rate_operand", 0),
                gc.DataTuple("loss_threshold_bucket", loss_threshold),
            ),
        )

    def _write_profile(self, link_id: int):
        self._add(
            "SwitchIngress.rdma_write_profile",
            (gc.KeyTuple("meta.link_id", link_id),),
            "SwitchIngress.set_rdma_write_profile",
            (
                gc.DataTuple("server_dst_mac", mac(SERVER_DST_MAC)),
                gc.DataTuple("server_src_mac", mac(SERVER_SRC_MAC)),
                gc.DataTuple("server_gid", SERVER_GID),
                gc.DataTuple("qpn", QPN),
                gc.DataTuple("rkey", RKEY),
                gc.DataTuple("address_high", ADDRESS_HIGH),
                gc.DataTuple("address_low", ADDRESS_LOW),
                gc.DataTuple("context_link_id", link_id),
                gc.DataTuple("final_egress_port", DESTINATION_PORT),
                gc.DataTuple("qp_index", QP_INDEX),
                gc.DataTuple("server_port", RDMA_PORT),
            ),
        )

    def _program_pipeline(self):
        for link_id, active, threshold in (
            (FORWARD_LINK, 1, 0),
            (DROP_LINK, 1, 255),
            (INACTIVE_LINK, 0, 0),
        ):
            self._link_profile(link_id, active, threshold)
            self._add_meter(link_id)
        self._write_profile(FORWARD_LINK)
        self._write_profile(DROP_LINK)

        self._add(
            "SwitchIngress.flow_to_link",
            (
                gc.KeyTuple("ig_intr_md.ingress_port", SOURCE_PORT),
                gc.KeyTuple("hdr.ipv4.src_addr", 0xC0000201),
                gc.KeyTuple("hdr.ipv4.dst_addr", 0xC6336409),
                gc.KeyTuple("hdr.ipv4.protocol", 17),
                gc.KeyTuple("hdr.udp.src_port", 12010),
                gc.KeyTuple("hdr.udp.dst_port", 22010),
            ),
            "SwitchIngress.set_link",
            (gc.DataTuple("link_id", FORWARD_LINK),),
        )

        self._add(
            "SwitchIngress.timer_read_profile",
            (gc.KeyTuple("ig_intr_md.ingress_port", SOURCE_PORT),),
            "SwitchIngress.set_rdma_read_profile",
            (
                gc.DataTuple("server_dst_mac", mac(SERVER_DST_MAC)),
                gc.DataTuple("server_src_mac", mac(SERVER_SRC_MAC)),
                gc.DataTuple("server_gid", SERVER_GID),
                gc.DataTuple("qpn", QPN),
                gc.DataTuple("rkey", RKEY),
                gc.DataTuple("address_high", ADDRESS_HIGH),
                gc.DataTuple("address_low", ADDRESS_LOW),
                gc.DataTuple("qp_index", QP_INDEX),
                gc.DataTuple("server_port", RDMA_PORT),
            ),
        )

        table = self.info.table_get("SwitchIngress.loss_compare_lut")
        keys = [
            table.make_key(
                [
                    gc.KeyTuple("meta.loss_bucket", bucket),
                    gc.KeyTuple("meta.loss_threshold_bucket", 255),
                ]
            )
            for bucket in range(256)
        ]
        data = table.make_data([], "SwitchIngress.mark_loss_from_lut")
        table.entry_add(self.target, keys, [data] * len(keys))
        self.entries.extend((table, key) for key in keys)

    def _original_packet(self, sequence: int, pktlen: int = 128):
        return testutils.simple_udp_packet(
            pktlen=pktlen,
            eth_dst="02:00:00:00:00:22",
            eth_src="02:00:00:00:00:11",
            ip_src="192.0.2.1",
            ip_dst="198.51.100.9",
            udp_sport=12000 + sequence,
            udp_dport=22000 + sequence,
        )

    def _shimmed(self, original, link_id: int) -> bytes:
        raw = bytes(original)
        outer = raw[:12] + ETHERTYPE_LINK_SHIM.to_bytes(2, "big")
        shim = link_id.to_bytes(3, "big") + b"\x00" + b"\x08\x00"
        return outer + shim + raw

    def _timer(self, command: int = TIMER_ADVANCE_AND_READ) -> bytes:
        return (
            bytes.fromhex("020000000202020000000201")
            + ETHERTYPE_TIMER.to_bytes(2, "big")
            + b"\x56\x4c"
            + bytes([command, 0])
        )

    def _poll(self, port: int, label: str, timeout: int = 3) -> bytes:
        result = testutils.dp_poll(self, port_number=port, timeout=timeout)
        if isinstance(result, self.dataplane.PollFailure):
            self.fail(f"{label} was not emitted on port {port}")
        return bytes(result.packet)

    def _round_trip(self, link_id: int, expected_slot: int, expected_record: int,
                    expected_drop: int, sequence: int,
                    timer_command: int = TIMER_ADVANCE_AND_READ,
                    pktlen: int = 128):
        original = self._original_packet(sequence, pktlen=pktlen)
        original_bytes = bytes(original)
        testutils.send_packet(self, SOURCE_PORT, self._shimmed(original, link_id))
        write = self._poll(RDMA_PORT, "RDMA WRITE")
        write_fields = self.rdma.accept_write(
            write,
            original_bytes,
            link_id,
            expected_slot,
            expected_record,
            expected_drop,
            self.next_psn,
        )
        self.next_psn = (self.next_psn + 1) & 0xFFFFFF

        testutils.send_packet(self, SOURCE_PORT, self._timer(timer_command))
        read = self._poll(RDMA_PORT, "RDMA READ request")
        read_fields = self.rdma.accept_read(
            read, expected_slot, expected_record, self.next_psn
        )
        self.next_psn = (self.next_psn + 1) & 0xFFFFFF
        response = self._poll(RDMA_PORT, "RDMA READ response")
        response_fields = self.rdma.accept_response(
            response,
            original_bytes,
            link_id,
            expected_slot,
            expected_record,
            expected_drop,
        )
        if expected_drop:
            testutils.verify_no_other_packets(self, timeout=1)
        else:
            released = self._poll(DESTINATION_PORT, "released original packet")
            if released != original_bytes:
                self.fail("released packet differs from the original packet")
            self._record("released_original", released)
        return {
            "write": write_fields,
            "read": read_fields,
            "response": response_fields,
        }

    def runTest(self):
        started = time.monotonic_ns()
        try:
            self.dataplane.flush()
            self.result["cases"]["forward_after_read"] = self._round_trip(
                FORWARD_LINK,
                expected_slot=1,
                expected_record=0,
                expected_drop=0,
                sequence=1,
            )

            self.dataplane.flush()
            self.result["cases"]["drop_after_read"] = self._round_trip(
                DROP_LINK,
                expected_slot=2,
                expected_record=0,
                expected_drop=1,
                sequence=2,
            )

            self.dataplane.flush()
            fifo_packets = [self._original_packet(5), self._original_packet(6)]
            fifo_bytes = [bytes(packet) for packet in fifo_packets]
            fifo_writes = []
            for record_index, packet in enumerate(fifo_packets):
                testutils.send_packet(
                    self, SOURCE_PORT, self._shimmed(packet, FORWARD_LINK)
                )
                write = self._poll(RDMA_PORT, "same-slot RDMA WRITE")
                fifo_writes.append(
                    self.rdma.accept_write(
                        write,
                        fifo_bytes[record_index],
                        FORWARD_LINK,
                        3,
                        record_index,
                        0,
                        self.next_psn,
                    )
                )
                self.next_psn = (self.next_psn + 1) & 0xFFFFFF

            fifo_reads = []
            for record_index, command in enumerate(
                (TIMER_ADVANCE_AND_READ, TIMER_READ_CURRENT)
            ):
                testutils.send_packet(self, SOURCE_PORT, self._timer(command))
                read = self._poll(RDMA_PORT, "same-slot RDMA READ")
                fifo_reads.append(
                    self.rdma.accept_read(
                        read, 3, record_index, self.next_psn
                    )
                )
                self.next_psn = (self.next_psn + 1) & 0xFFFFFF
                response = self._poll(RDMA_PORT, "same-slot RDMA response")
                self.rdma.accept_response(
                    response,
                    fifo_bytes[record_index],
                    FORWARD_LINK,
                    3,
                    record_index,
                    0,
                )
                released = self._poll(DESTINATION_PORT, "same-slot released packet")
                if released != fifo_bytes[record_index]:
                    self.fail("same-slot records were not released in FIFO order")
                self._record("released_fifo_original", released)
            self.result["cases"]["same_slot_fifo"] = {
                "writes": fifo_writes,
                "reads": fifo_reads,
                "released_in_order": True,
            }

            self.dataplane.flush()
            classified = self._original_packet(10)
            classified_bytes = bytes(classified)
            testutils.send_packet(self, SOURCE_PORT, classified)
            write = self._poll(RDMA_PORT, "flow-classified RDMA WRITE")
            classified_write = self.rdma.accept_write(
                write,
                classified_bytes,
                FORWARD_LINK,
                4,
                0,
                0,
                self.next_psn,
            )
            self.next_psn = (self.next_psn + 1) & 0xFFFFFF
            testutils.send_packet(self, SOURCE_PORT, self._timer())
            read = self._poll(RDMA_PORT, "flow-classified RDMA READ")
            classified_read = self.rdma.accept_read(
                read, 4, 0, self.next_psn
            )
            self.next_psn = (self.next_psn + 1) & 0xFFFFFF
            response = self._poll(RDMA_PORT, "flow-classified RDMA response")
            self.rdma.accept_response(
                response,
                classified_bytes,
                FORWARD_LINK,
                4,
                0,
                0,
            )
            released = self._poll(DESTINATION_PORT, "flow-classified release")
            if released != classified_bytes:
                self.fail("flow_to_link release differs from the original")
            self._record("released_classified_original", released)
            self.result["cases"]["flow_to_link"] = {
                "write": classified_write,
                "read": classified_read,
                "released_original": True,
            }

            self.dataplane.flush()
            self.result["cases"]["minimum_frame"] = self._round_trip(
                FORWARD_LINK,
                expected_slot=5,
                expected_record=0,
                expected_drop=0,
                sequence=20,
                pktlen=64,
            )

            self.dataplane.flush()
            self.result["cases"]["maximum_untagged_frame"] = self._round_trip(
                FORWARD_LINK,
                expected_slot=6,
                expected_record=0,
                expected_drop=0,
                sequence=21,
                pktlen=1500,
            )

            self.dataplane.flush()
            inactive = self._original_packet(3)
            testutils.send_packet(
                self, SOURCE_PORT, self._shimmed(inactive, INACTIVE_LINK)
            )
            testutils.verify_no_other_packets(self, timeout=1)
            self.result["cases"]["inactive_link"] = {"dropped_before_offload": True}

            self.dataplane.flush()
            original = bytes(self._original_packet(4))
            forged = (
                bytes.fromhex("020000000202020000000201")
                + ETHERTYPE_ROCE.to_bytes(2, "big")
                + bytes.fromhex("60000000")
                + (BTH_LEN + 4 + CONTEXT_LEN + len(original)).to_bytes(2, "big")
                + b"\x1b\xff"
                + bytes(32)
                + bytes([RDMA_READ_RESPONSE_ONLY, 0])
                + b"\xff\xff\x00"
                + QPN.to_bytes(3, "big")
                + b"\x00"
                + bytes(3)
                + bytes(4)
                + b"\x56\x4c\x01\x00"
                + (CONTEXT_LEN + len(original)).to_bytes(4, "big")
                + len(original).to_bytes(4, "big")
                + FORWARD_LINK.to_bytes(4, "big")
                + (1).to_bytes(4, "big")
                + bytes(4)
                + bytes(4)
                + DESTINATION_PORT.to_bytes(4, "big")
                + original
            )
            testutils.send_packet(self, SOURCE_PORT, forged)
            testutils.verify_no_other_packets(self, timeout=1)
            self.result["cases"]["wrong_rdma_ingress"] = {
                "forged_response_dropped": True
            }
            self.result["status"] = "success"
        except Exception as error:
            self.result["status"] = "failed"
            self.result["error"] = repr(error)
            raise
        finally:
            self.result["elapsed_seconds"] = round(
                (time.monotonic_ns() - started) / 1_000_000_000, 6
            )
            self._write_artifacts()
