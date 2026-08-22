"""Pure-Python tests for the V1 software RDMA endpoint."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

try:
    from .rdma_endpoint import (
        CONTEXT_LEN,
        Context,
        Dialect,
        Fault,
        MemoryEndpoint,
        ModelContext,
        ProtocolConfig,
        RDMA_READ_RESPONSE_ONLY,
        RecordHeader,
        RdmaProtocolError,
        build_read_request,
        build_model_read_request,
        build_model_write,
        build_write,
        parse_model_response,
        parse_frame,
    )
except ImportError:
    from rdma_endpoint import (  # type: ignore
        CONTEXT_LEN,
        Context,
        Dialect,
        Fault,
        MemoryEndpoint,
        ModelContext,
        ProtocolConfig,
        RDMA_READ_RESPONSE_ONLY,
        RecordHeader,
        RdmaProtocolError,
        build_read_request,
        build_model_read_request,
        build_model_write,
        build_write,
        parse_model_response,
        parse_frame,
    )


class MemoryEndpointTest(unittest.TestCase):
    def config(self, dialect=Dialect.STRICT_V1, **changes):
        values = {
            "base_address": 0x100000000,
            "mr_size": 4 * 65536,
            "slot_size": 65536,
            "qpn": 0x010203,
            "peer_qpn": 0x0A0B0C,
            "rkey": 0xA1B2C3D4,
            "dialect": dialect,
        }
        values.update(changes)
        return ProtocolConfig(**values)

    @staticmethod
    def context(slot=1, link=7, flags=0):
        return Context(link, slot, 12, 9, flags)

    def test_strict_write_uses_real_mr_and_explicit_read_response(self):
        config = self.config(expected_write_psn=3, expected_read_psn=9)
        endpoint = MemoryEndpoint(config)
        address = config.base_address + config.slot_size
        packet = bytes(range(128))
        write = build_write(
            config,
            address=address,
            context=self.context(),
            packet=packet,
            psn=3,
            record_sequence=41,
        )

        self.assertEqual(endpoint.process(write), [])
        stored = endpoint.memory_record(address)
        header, body = RecordHeader.decode(stored)
        self.assertEqual(header.sequence, 41)
        self.assertEqual(body[CONTEXT_LEN:], packet)
        relative = address - config.base_address
        self.assertEqual(endpoint.memory[relative : relative + len(stored)], stored)

        responses = endpoint.process(
            build_read_request(config, address=address, release_slot=1, psn=9)
        )
        self.assertEqual(len(responses), 1)
        response = parse_frame(responses[0])
        self.assertEqual(response.opcode, RDMA_READ_RESPONSE_ONLY)
        self.assertEqual(response.qpn, config.peer_qpn)
        self.assertEqual(response.rkey, config.rkey)
        self.assertEqual(response.address, address)
        self.assertEqual(response.dma_length, CONTEXT_LEN + len(packet))
        self.assertEqual(Context.unpack(response.payload), self.context())
        self.assertEqual(response.payload[CONTEXT_LEN:], packet)
        self.assertEqual(endpoint.pending_records(address), 0)
        self.assertEqual(
            endpoint.memory[relative : relative + len(stored)], bytes(len(stored))
        )

    def test_model_v11_places_two_same_slot_records_and_reads_each(self):
        config = self.config(
            Dialect.MODEL_V1_1,
            expected_write_psn=0,
            expected_read_psn=2,
        )
        endpoint = MemoryEndpoint(config)
        packets = [b"first-model-record", b"second-model-record"]
        addresses = [
            config.base_address + config.slot_size,
            config.base_address + config.slot_size + config.record_stride,
        ]
        for index, (address, packet) in enumerate(zip(addresses, packets)):
            context = ModelContext.create(
                packet_length=len(packet),
                link_id=10 + index,
                release_slot=1,
                record_index=index,
                final_egress_port=1,
            )
            endpoint.process(
                build_model_write(
                    config,
                    address=address,
                    context=context,
                    packet=packet,
                    psn=index,
                )
            )
        self.assertNotEqual(endpoint.memory_record(addresses[0]), endpoint.memory_record(addresses[1]))
        for index, (address, packet) in enumerate(zip(addresses, packets)):
            responses = endpoint.process(
                build_model_read_request(config, address=address, psn=2 + index)
            )
            self.assertEqual(len(responses), 1)
            qpn, _, context, original = parse_model_response(responses[0])
            self.assertEqual(qpn, config.peer_qpn)
            self.assertEqual(context.record_index, index)
            self.assertEqual(original, packet)
            self.assertEqual(endpoint.pending_records(address), 0)

    def test_model_v11_rejects_overwrite_and_wrong_record_address(self):
        config = self.config(Dialect.MODEL_V1_1)
        endpoint = MemoryEndpoint(config)
        address = config.base_address
        context = ModelContext.create(
            packet_length=4,
            link_id=1,
            release_slot=0,
            record_index=0,
            final_egress_port=1,
        )
        write = build_model_write(
            config, address=address, context=context, packet=b"data"
        )
        endpoint.process(write)
        with self.assertRaises(RdmaProtocolError) as caught:
            endpoint.process(write)
        self.assertEqual(caught.exception.code, "record-overwrite")

        wrong = ModelContext.create(
            packet_length=4,
            link_id=1,
            release_slot=0,
            record_index=3,
            final_egress_port=1,
        )
        with self.assertRaises(RdmaProtocolError) as caught:
            MemoryEndpoint(config).process(
                build_model_write(
                    config, address=address, context=wrong, packet=b"data"
                )
            )
        self.assertEqual(caught.exception.code, "record-address-mismatch")

    def test_current_model_legacy_fixed_lengths_are_supported(self):
        config = self.config(Dialect.LEGACY_V1)
        endpoint = MemoryEndpoint(config)
        address = config.base_address + 2 * config.slot_size
        packet = b"short-current-model-frame"
        write = build_write(
            config, address=address, context=self.context(slot=2), packet=packet
        )
        parsed = parse_frame(write)
        self.assertEqual(parsed.dma_length, 2048)
        self.assertLess(len(parsed.payload), parsed.dma_length)
        endpoint.process(write)
        responses = endpoint.process(
            build_read_request(config, address=address, release_slot=2)
        )
        self.assertEqual(parse_frame(responses[0]).payload[CONTEXT_LEN:], packet)

    def test_multiple_records_in_one_slot_are_returned_fifo(self):
        config = self.config()
        endpoint = MemoryEndpoint(config)
        address = config.base_address
        packets = [b"first", b"second", b"third"]
        for sequence, packet in enumerate(packets):
            endpoint.process(
                build_write(
                    config,
                    address=address,
                    context=self.context(slot=0, link=sequence),
                    packet=packet,
                    record_sequence=sequence,
                )
            )
        self.assertEqual(endpoint.pending_records(address), 3)
        responses = endpoint.process(
            build_read_request(config, address=address, release_slot=0)
        )
        self.assertEqual(
            [parse_frame(response).payload[CONTEXT_LEN:] for response in responses],
            packets,
        )
        self.assertEqual([parse_frame(r).psn for r in responses], [0, 1, 2])
        self.assertEqual(endpoint.pending_records(address), 0)

    def test_non_consuming_reads_preserve_fifo(self):
        config = self.config(consume_on_read=False)
        endpoint = MemoryEndpoint(config)
        address = config.base_address
        endpoint.process(
            build_write(
                config,
                address=address,
                context=self.context(slot=0),
                packet=b"repeatable",
            )
        )
        request = build_read_request(config, address=address, release_slot=0)
        self.assertEqual(len(endpoint.process(request)), 1)
        self.assertEqual(len(endpoint.process(request)), 1)
        self.assertEqual(endpoint.pending_records(address), 1)

    def test_empty_slot_read_is_explicit_and_safe(self):
        config = self.config()
        endpoint = MemoryEndpoint(config)
        responses = endpoint.process(
            build_read_request(config, address=config.base_address, release_slot=0)
        )
        self.assertEqual(responses, [])
        self.assertEqual(endpoint.events[-1]["response_count"], 0)

    def test_qpn_rkey_address_length_and_psn_rejections(self):
        cases = [
            (Fault.QPN, "qpn-mismatch"),
            (Fault.RKEY, "rkey-mismatch"),
            (Fault.ADDRESS, "unaligned-slot-address"),
            (Fault.LENGTH, "dma-length-mismatch"),
            (Fault.PSN, "write-psn-mismatch"),
            (Fault.GRH_LENGTH, "grh-length-mismatch"),
        ]
        for fault, expected_code in cases:
            with self.subTest(fault=fault):
                config = self.config(expected_write_psn=0)
                endpoint = MemoryEndpoint(config)
                valid = build_write(
                    config,
                    address=config.base_address,
                    context=self.context(slot=0),
                    packet=b"payload",
                )
                invalid = endpoint.inject_fault(valid, fault)
                with self.assertRaises(RdmaProtocolError) as caught:
                    endpoint.process(invalid)
                self.assertEqual(caught.exception.code, expected_code)
                self.assertEqual(endpoint.pending_records(config.base_address), 0)

    def test_opcode_and_truncation_faults_are_rejected(self):
        config = self.config()
        for fault, expected_code in (
            (Fault.OPCODE, "unsupported-opcode"),
            (Fault.TRUNCATE, "grh-length-mismatch"),
        ):
            with self.subTest(fault=fault):
                endpoint = MemoryEndpoint(config)
                valid = build_write(
                    config,
                    address=config.base_address,
                    context=self.context(slot=0),
                    packet=b"must remain complete",
                )
                with self.assertRaises(RdmaProtocolError) as caught:
                    endpoint.process(endpoint.inject_fault(valid, fault))
                self.assertEqual(caught.exception.code, expected_code)

    def test_address_range_is_checked_independently_of_alignment(self):
        config = self.config()
        endpoint = MemoryEndpoint(config)
        invalid = build_write(
            config,
            address=config.base_address + config.mr_size,
            context=self.context(slot=config.mr_size // config.slot_size),
            packet=b"past the MR",
        )
        with self.assertRaises(RdmaProtocolError) as caught:
            endpoint.process(invalid)
        self.assertEqual(caught.exception.code, "address-out-of-range")

    def test_expected_psn_advances_only_after_acceptance(self):
        config = self.config(expected_write_psn=7)
        endpoint = MemoryEndpoint(config)
        address = config.base_address
        first = build_write(
            config,
            address=address,
            context=self.context(slot=0),
            packet=b"psn 7",
            psn=7,
        )
        endpoint.process(first)
        with self.assertRaises(RdmaProtocolError) as caught:
            endpoint.process(first)
        self.assertEqual(caught.exception.code, "write-psn-mismatch")
        second = build_write(
            config,
            address=address,
            context=self.context(slot=0),
            packet=b"psn 8",
            psn=8,
            record_sequence=1,
        )
        endpoint.process(second)
        self.assertEqual(endpoint.pending_records(address), 2)

    def test_read_length_and_psn_are_checked(self):
        config = self.config(expected_read_psn=4)
        endpoint = MemoryEndpoint(config)
        valid = build_read_request(
            config, address=config.base_address, release_slot=0, psn=4
        )
        for fault, code in (
            (Fault.LENGTH, "dma-length-mismatch"),
            (Fault.PSN, "read-psn-mismatch"),
        ):
            with self.subTest(fault=fault):
                mutated = endpoint.inject_fault(valid, fault)
                with self.assertRaises(RdmaProtocolError) as caught:
                    endpoint.process(mutated)
                self.assertEqual(caught.exception.code, code)

    def test_release_slot_must_match_address(self):
        config = self.config()
        endpoint = MemoryEndpoint(config)
        invalid = build_write(
            config,
            address=config.base_address + config.slot_size,
            context=self.context(slot=2),
            packet=b"wrong slot",
        )
        with self.assertRaises(RdmaProtocolError) as caught:
            endpoint.process(invalid)
        self.assertEqual(caught.exception.code, "release-slot-mismatch")

    def test_record_crc_error_is_injected_and_rejected(self):
        config = self.config()
        endpoint = MemoryEndpoint(config)
        valid = build_write(
            config,
            address=config.base_address,
            context=self.context(slot=0),
            packet=b"protected body",
        )
        invalid = endpoint.inject_fault(valid, Fault.RECORD_CRC)
        with self.assertRaises(RdmaProtocolError) as caught:
            endpoint.process(invalid)
        self.assertEqual(caught.exception.code, "record-crc-mismatch")

    def test_slot_capacity_prevents_cross_slot_write(self):
        config = self.config(slot_size=128, mr_size=256)
        endpoint = MemoryEndpoint(config)
        first = build_write(
            config,
            address=config.base_address,
            context=self.context(slot=0),
            packet=b"a" * 50,
        )
        second = build_write(
            config,
            address=config.base_address,
            context=self.context(slot=0),
            packet=b"b" * 50,
            record_sequence=1,
        )
        endpoint.process(first)
        with self.assertRaises(RdmaProtocolError) as caught:
            endpoint.process(second)
        self.assertEqual(caught.exception.code, "slot-capacity-exceeded")
        self.assertEqual(endpoint.pending_records(config.base_address), 1)

    def test_json_evidence_contains_accept_reject_and_fault(self):
        config = self.config()
        endpoint = MemoryEndpoint(config)
        valid = build_write(
            config,
            address=config.base_address,
            context=self.context(slot=0),
            packet=b"evidence",
        )
        endpoint.process(valid)
        invalid = endpoint.inject_fault(valid, Fault.QPN)
        with self.assertRaises(RdmaProtocolError):
            endpoint.process(invalid)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "endpoint-evidence.json"
            endpoint.write_evidence(path)
            evidence = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(evidence["schema"], endpoint.EVIDENCE_SCHEMA)
        self.assertEqual(evidence["counters"]["accepted_writes"], 1)
        self.assertEqual(evidence["counters"]["faults_injected"], 1)
        self.assertEqual(evidence["counters"]["rejections"], 1)
        self.assertEqual(
            [event["kind"] for event in evidence["events"]],
            ["write", "fault-injected", "rejected"],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
