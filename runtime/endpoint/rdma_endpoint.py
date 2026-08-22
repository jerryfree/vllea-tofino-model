"""Protocol-strict, dependency-free memory endpoint for the V1 Tofino model.

The P4 program uses a deliberately small RoCEv1-like wire format.  It has an
Ethernet header, GRH, BTH, RETH, a 20-byte emulation context, and (for WRITE or
READ response) an opaque inner Ethernet frame.  It omits the ICRC and uses a
RETH on READ responses, so this module intentionally calls the format
``RoCEv1-style`` rather than claiming wire compatibility with an RNIC.

Two dialects are supported:

* ``legacy-v1`` accepts the current P4 model's fixed WRITE/READ reservations
  (2048 and one slot respectively), even though its emitted frame is shorter.
* ``strict-v1`` requires exact GRH and RETH lengths and carries a self-checking
  :class:`RecordHeader` before the context and inner packet on WRITE.

Both dialects are stored as records in a real ``bytearray`` memory region.
Repeated writes to one slot append records, and one READ drains that slot in
FIFO order into distinct, explicit READ-response-only frames.
"""

from __future__ import annotations

import hashlib
import json
import struct
import time
import zlib
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Deque, Dict, Iterable, List, Optional, Tuple


ETHERTYPE_ROCE = 0x8915
GRH_NEXT_HEADER = 0x1B
RDMA_WRITE_ONLY = 0x0A
RDMA_READ_REQUEST = 0x0C
RDMA_READ_RESPONSE_ONLY = 0x10
RDMA_ACKNOWLEDGE = 0x11

ETH_LEN = 14
GRH_LEN = 40
BTH_LEN = 12
RETH_LEN = 16
CONTEXT_LEN = 20
AETH_LEN = 4
MODEL_CONTEXT_LEN = 32
BTH_OFFSET = ETH_LEN + GRH_LEN
RETH_OFFSET = BTH_OFFSET + BTH_LEN
PAYLOAD_OFFSET = RETH_OFFSET + RETH_LEN

_ETH = struct.Struct("!6s6sH")
_GRH_PREFIX = struct.Struct("!IHBB")
_BTH = struct.Struct("!BBHB3sB3s")
_RETH = struct.Struct("!QII")
_CONTEXT = struct.Struct("!IIIII")
_MODEL_CONTEXT = struct.Struct("!HBBIIIIIII")
_AETH = struct.Struct("!B3s")


class Dialect(str, Enum):
    LEGACY_V1 = "legacy-v1"
    STRICT_V1 = "strict-v1"
    MODEL_V1_1 = "model-v1.1"


class Fault(str, Enum):
    OPCODE = "opcode"
    QPN = "qpn"
    RKEY = "rkey"
    ADDRESS = "address"
    LENGTH = "length"
    PSN = "psn"
    GRH_LENGTH = "grh-length"
    RECORD_CRC = "record-crc"
    TRUNCATE = "truncate"


class RdmaProtocolError(ValueError):
    """A deterministic protocol rejection with a machine-readable code."""

    def __init__(self, code: str, message: str, **details: object) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


@dataclass(frozen=True)
class Context:
    link_id: int
    release_slot: int
    original_ingress_port: int
    final_egress_port: int
    flags: int

    def pack(self) -> bytes:
        values = asdict(self)
        for name, value in values.items():
            if not 0 <= value <= 0xFFFFFFFF:
                raise ValueError(f"context {name} is outside uint32")
        return _CONTEXT.pack(*values.values())

    @classmethod
    def unpack(cls, data: bytes) -> "Context":
        if len(data) < CONTEXT_LEN:
            raise RdmaProtocolError(
                "truncated-context",
                "the emulation context is shorter than 20 bytes",
                actual=len(data),
                required=CONTEXT_LEN,
            )
        return cls(*_CONTEXT.unpack_from(data))


@dataclass(frozen=True)
class ModelContext:
    """Versioned 32-byte record prefix emitted by the corrected P4 model."""

    magic: int
    version: int
    flags: int
    record_length: int
    original_length: int
    link_id: int
    release_slot: int
    record_index: int
    release_generation: int
    final_egress_port: int

    MAGIC = 0x564C
    VERSION = 1

    def pack(self) -> bytes:
        return _MODEL_CONTEXT.pack(
            self.magic,
            self.version,
            self.flags,
            self.record_length,
            self.original_length,
            self.link_id,
            self.release_slot,
            self.record_index,
            self.release_generation,
            self.final_egress_port,
        )

    @classmethod
    def create(
        cls,
        *,
        packet_length: int,
        link_id: int,
        release_slot: int,
        record_index: int,
        final_egress_port: int,
        flags: int = 0,
        release_generation: int = 0,
    ) -> "ModelContext":
        return cls(
            cls.MAGIC,
            cls.VERSION,
            flags,
            MODEL_CONTEXT_LEN + packet_length,
            packet_length,
            link_id,
            release_slot,
            record_index,
            release_generation,
            final_egress_port,
        )

    @classmethod
    def unpack(cls, data: bytes) -> "ModelContext":
        if len(data) < MODEL_CONTEXT_LEN:
            raise RdmaProtocolError(
                "truncated-model-context",
                "model record context is shorter than 32 bytes",
                actual=len(data),
                required=MODEL_CONTEXT_LEN,
            )
        context = cls(*_MODEL_CONTEXT.unpack_from(data))
        if context.magic != cls.MAGIC:
            raise RdmaProtocolError("bad-model-magic", "model record magic is invalid")
        if context.version != cls.VERSION:
            raise RdmaProtocolError(
                "bad-model-version",
                "model record version is unsupported",
                actual=context.version,
                expected=cls.VERSION,
            )
        if context.record_length != context.original_length + MODEL_CONTEXT_LEN:
            raise RdmaProtocolError(
                "bad-model-record-length",
                "model record and original lengths are inconsistent",
                record_length=context.record_length,
                original_length=context.original_length,
            )
        return context


@dataclass(frozen=True)
class RecordHeader:
    """Header used on strict-v1 WRITE frames and inside endpoint memory."""

    flags: int
    body_length: int
    packet_length: int
    sequence: int
    body_crc32: int

    MAGIC = b"VLR1"
    VERSION = 1
    STRUCT = struct.Struct("!4sBBHIIII")
    LENGTH = STRUCT.size

    @classmethod
    def create(
        cls, body: bytes, packet_length: int, sequence: int, flags: int = 0
    ) -> "RecordHeader":
        if packet_length != len(body) - CONTEXT_LEN:
            raise ValueError("packet_length must describe body after context")
        return cls(
            flags=flags,
            body_length=len(body),
            packet_length=packet_length,
            sequence=sequence,
            body_crc32=zlib.crc32(body) & 0xFFFFFFFF,
        )

    def pack(self) -> bytes:
        return self.STRUCT.pack(
            self.MAGIC,
            self.VERSION,
            self.LENGTH,
            self.flags,
            self.body_length,
            self.packet_length,
            self.sequence,
            self.body_crc32,
        )

    @classmethod
    def decode(cls, data: bytes, require_exact: bool = True) -> Tuple["RecordHeader", bytes]:
        if len(data) < cls.LENGTH:
            raise RdmaProtocolError(
                "truncated-record-header",
                "record header is truncated",
                actual=len(data),
                required=cls.LENGTH,
            )
        magic, version, header_length, flags, body_length, packet_length, sequence, crc = cls.STRUCT.unpack_from(data)
        if magic != cls.MAGIC:
            raise RdmaProtocolError("bad-record-magic", "record magic is invalid")
        if version != cls.VERSION:
            raise RdmaProtocolError(
                "bad-record-version", "record version is unsupported", version=version
            )
        if header_length != cls.LENGTH:
            raise RdmaProtocolError(
                "bad-record-header-length",
                "record header length is invalid",
                actual=header_length,
                expected=cls.LENGTH,
            )
        total = header_length + body_length
        if len(data) < total or (require_exact and len(data) != total):
            raise RdmaProtocolError(
                "record-length-mismatch",
                "record body does not match the declared length",
                actual=max(0, len(data) - header_length),
                declared=body_length,
            )
        if body_length < CONTEXT_LEN or packet_length != body_length - CONTEXT_LEN:
            raise RdmaProtocolError(
                "bad-record-packet-length",
                "record packet length is inconsistent with its context",
                body_length=body_length,
                packet_length=packet_length,
            )
        body = data[header_length:total]
        actual_crc = zlib.crc32(body) & 0xFFFFFFFF
        if actual_crc != crc:
            raise RdmaProtocolError(
                "record-crc-mismatch",
                "record CRC does not match its body",
                actual=actual_crc,
                expected=crc,
            )
        return cls(flags, body_length, packet_length, sequence, crc), body


@dataclass(frozen=True)
class ProtocolConfig:
    base_address: int = 0x0000000100000000
    mr_size: int = 4 * 65536
    slot_size: int = 65536
    record_stride: int = 2048
    qpn: int = 0x010203
    peer_qpn: Optional[int] = None
    rkey: int = 0xA1B2C3D4
    dialect: Dialect = Dialect.LEGACY_V1
    legacy_write_length: int = 2048
    expected_write_psn: Optional[int] = None
    expected_read_psn: Optional[int] = None
    consume_on_read: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "dialect", Dialect(self.dialect))
        if self.peer_qpn is None:
            object.__setattr__(self, "peer_qpn", self.qpn)
        if self.base_address < 0 or self.mr_size <= 0 or self.slot_size <= 0:
            raise ValueError("memory-region dimensions must be positive")
        if self.mr_size % self.slot_size:
            raise ValueError("mr_size must be an integer number of slots")
        if (
            self.dialect == Dialect.MODEL_V1_1
            and self.slot_size % self.record_stride
        ):
            raise ValueError("slot_size must be an integer number of records")
        if not 0 <= self.qpn <= 0xFFFFFF or not 0 <= self.peer_qpn <= 0xFFFFFF:
            raise ValueError("QPN must fit 24 bits")
        if not 0 <= self.rkey <= 0xFFFFFFFF:
            raise ValueError("RKey must fit 32 bits")
        for name in ("expected_write_psn", "expected_read_psn"):
            value = getattr(self, name)
            if value is not None and not 0 <= value <= 0xFFFFFF:
                raise ValueError(f"{name} must fit 24 bits")


@dataclass(frozen=True)
class ParsedFrame:
    destination_mac: bytes
    source_mac: bytes
    grh_prefix: int
    grh_payload_length: int
    grh_next_header: int
    grh_hop_limit: int
    source_gid: bytes
    destination_gid: bytes
    opcode: int
    bth_flags: int
    partition_key: int
    qpn: int
    ack_reserved: int
    psn: int
    address: int
    rkey: int
    dma_length: int
    payload: bytes


@dataclass(frozen=True)
class _StoredRecord:
    offset: int
    total_length: int
    header: RecordHeader
    context: Context


def _u24(data: bytes) -> int:
    return int.from_bytes(data, "big")


def _pack_u24(value: int) -> bytes:
    if not 0 <= value <= 0xFFFFFF:
        raise ValueError("value does not fit 24 bits")
    return value.to_bytes(3, "big")


def parse_frame(frame: bytes) -> ParsedFrame:
    """Parse only structural fields; policy validation belongs to the endpoint."""
    if len(frame) < PAYLOAD_OFFSET:
        raise RdmaProtocolError(
            "truncated-frame",
            "frame is shorter than Ethernet + GRH + BTH + RETH",
            actual=len(frame),
            required=PAYLOAD_OFFSET,
        )
    dst, src, ether_type = _ETH.unpack_from(frame)
    if ether_type != ETHERTYPE_ROCE:
        raise RdmaProtocolError(
            "wrong-ethertype",
            "frame is not the V1 RoCEv1-style EtherType",
            actual=ether_type,
            expected=ETHERTYPE_ROCE,
        )
    grh_prefix, grh_payload_length, next_header, hop_limit = _GRH_PREFIX.unpack_from(frame, ETH_LEN)
    source_gid = frame[ETH_LEN + 8 : ETH_LEN + 24]
    destination_gid = frame[ETH_LEN + 24 : ETH_LEN + 40]
    opcode, bth_flags, pkey, reserved0, qpn_bytes, ack_reserved, psn_bytes = _BTH.unpack_from(frame, BTH_OFFSET)
    address, rkey, dma_length = _RETH.unpack_from(frame, RETH_OFFSET)
    return ParsedFrame(
        dst,
        src,
        grh_prefix,
        grh_payload_length,
        next_header,
        hop_limit,
        source_gid,
        destination_gid,
        opcode,
        bth_flags,
        pkey,
        _u24(qpn_bytes),
        ack_reserved,
        _u24(psn_bytes),
        address,
        rkey,
        dma_length,
        bytes(frame[PAYLOAD_OFFSET:]),
    )


def _build_frame(
    *,
    destination_mac: bytes,
    source_mac: bytes,
    source_gid: bytes,
    destination_gid: bytes,
    opcode: int,
    qpn: int,
    psn: int,
    address: int,
    rkey: int,
    dma_length: int,
    payload: bytes,
    grh_payload_length: Optional[int] = None,
    acknowledge: bool = False,
) -> bytes:
    if len(destination_mac) != 6 or len(source_mac) != 6:
        raise ValueError("MAC addresses must contain 6 bytes")
    if len(source_gid) != 16 or len(destination_gid) != 16:
        raise ValueError("GIDs must contain 16 bytes")
    grh_prefix = 6 << 28
    if grh_payload_length is None:
        grh_payload_length = BTH_LEN + RETH_LEN + len(payload)
    grh = (
        _GRH_PREFIX.pack(grh_prefix, grh_payload_length, GRH_NEXT_HEADER, 0xFF)
        + source_gid
        + destination_gid
    )
    bth = _BTH.pack(
        opcode,
        0,
        0xFFFF,
        0,
        _pack_u24(qpn),
        0x80 if acknowledge else 0,
        _pack_u24(psn),
    )
    return (
        _ETH.pack(destination_mac, source_mac, ETHERTYPE_ROCE)
        + grh
        + bth
        + _RETH.pack(address, rkey, dma_length)
        + payload
    )


def build_write(
    config: ProtocolConfig,
    *,
    address: int,
    context: Context,
    packet: bytes,
    psn: int = 0,
    destination_mac: bytes = b"\x02\x00\x00\x00\x02\x02",
    source_mac: bytes = b"\x02\x00\x00\x00\x02\x01",
    source_gid: bytes = bytes(16),
    destination_gid: bytes = bytes.fromhex("20010db8000000000000000000000002"),
    record_sequence: int = 0,
) -> bytes:
    body = context.pack() + bytes(packet)
    if config.dialect == Dialect.STRICT_V1:
        header = RecordHeader.create(
            body, len(packet), record_sequence, flags=context.flags & 0xFFFF
        )
        payload = header.pack() + body
        dma_length = len(payload)
        grh_length = None
    else:
        payload = body
        dma_length = config.legacy_write_length
        grh_length = config.legacy_write_length
    return _build_frame(
        destination_mac=destination_mac,
        source_mac=source_mac,
        source_gid=source_gid,
        destination_gid=destination_gid,
        opcode=RDMA_WRITE_ONLY,
        qpn=config.qpn,
        psn=psn,
        address=address,
        rkey=config.rkey,
        dma_length=dma_length,
        payload=payload,
        grh_payload_length=grh_length,
    )


def build_read_request(
    config: ProtocolConfig,
    *,
    address: int,
    release_slot: int,
    psn: int = 0,
    destination_mac: bytes = b"\x02\x00\x00\x00\x02\x02",
    source_mac: bytes = b"\x02\x00\x00\x00\x02\x01",
    source_gid: bytes = bytes(16),
    destination_gid: bytes = bytes.fromhex("20010db8000000000000000000000002"),
) -> bytes:
    context = Context(0, release_slot, 0, 0, 0)
    return _build_frame(
        destination_mac=destination_mac,
        source_mac=source_mac,
        source_gid=source_gid,
        destination_gid=destination_gid,
        opcode=RDMA_READ_REQUEST,
        qpn=config.qpn,
        psn=psn,
        address=address,
        rkey=config.rkey,
        dma_length=config.slot_size,
        payload=context.pack(),
        grh_payload_length=(64 if config.dialect == Dialect.LEGACY_V1 else None),
        acknowledge=True,
    )


def build_model_write(
    config: ProtocolConfig,
    *,
    address: int,
    context: ModelContext,
    packet: bytes,
    psn: int = 0,
) -> bytes:
    """Build the exact request format emitted by the corrected Tofino model."""
    if config.dialect != Dialect.MODEL_V1_1:
        raise ValueError("build_model_write requires model-v1.1")
    payload = context.pack() + bytes(packet)
    return _build_frame(
        destination_mac=b"\x02\x00\x00\x00\x02\x02",
        source_mac=b"\x02\x00\x00\x00\x02\x01",
        source_gid=bytes(16),
        destination_gid=bytes.fromhex("20010db8000000000000000000000002"),
        opcode=RDMA_WRITE_ONLY,
        qpn=config.qpn,
        psn=psn,
        address=address,
        rkey=config.rkey,
        dma_length=len(payload),
        payload=payload,
    )


def build_model_read_request(
    config: ProtocolConfig, *, address: int, psn: int = 0
) -> bytes:
    if config.dialect != Dialect.MODEL_V1_1:
        raise ValueError("build_model_read_request requires model-v1.1")
    return _build_frame(
        destination_mac=b"\x02\x00\x00\x00\x02\x02",
        source_mac=b"\x02\x00\x00\x00\x02\x01",
        source_gid=bytes(16),
        destination_gid=bytes.fromhex("20010db8000000000000000000000002"),
        opcode=RDMA_READ_REQUEST,
        qpn=config.qpn,
        psn=psn,
        address=address,
        rkey=config.rkey,
        dma_length=config.record_stride,
        payload=b"",
        acknowledge=True,
    )


def parse_model_response(frame: bytes) -> Tuple[int, int, ModelContext, bytes]:
    """Return ``(qpn, psn, context, original_frame)`` from a model response."""
    minimum = ETH_LEN + GRH_LEN + BTH_LEN + AETH_LEN + MODEL_CONTEXT_LEN
    if len(frame) < minimum:
        raise RdmaProtocolError("truncated-response", "model response is truncated")
    _, _, ether_type = _ETH.unpack_from(frame)
    if ether_type != ETHERTYPE_ROCE:
        raise RdmaProtocolError("wrong-ethertype", "model response is not RoCEv1-style")
    opcode, _, _, _, qpn_bytes, _, psn_bytes = _BTH.unpack_from(frame, BTH_OFFSET)
    if opcode != RDMA_READ_RESPONSE_ONLY:
        raise RdmaProtocolError("unsupported-opcode", "not a READ response only")
    payload_offset = BTH_OFFSET + BTH_LEN + AETH_LEN
    payload = frame[payload_offset:]
    context = ModelContext.unpack(payload)
    original = payload[MODEL_CONTEXT_LEN:]
    if len(original) != context.original_length:
        raise RdmaProtocolError("original-length-mismatch", "response payload is truncated")
    return _u24(qpn_bytes), _u24(psn_bytes), context, bytes(original)


class MemoryEndpoint:
    """Memory-backed responder with validation, FIFO slots, and JSON evidence."""

    EVIDENCE_SCHEMA = "vllea-v1-rdma-endpoint-evidence/v1"

    def __init__(self, config: ProtocolConfig = ProtocolConfig()) -> None:
        self.config = config
        self.memory = bytearray(config.mr_size)
        self._records: Dict[int, Deque[_StoredRecord]] = defaultdict(deque)
        self._slot_tails: Dict[int, int] = defaultdict(int)
        self._next_record_sequence = 0
        self._next_response_psn = 0
        self._expected_write_psn = config.expected_write_psn
        self._expected_read_psn = config.expected_read_psn
        self._model_records: Dict[int, bytes] = {}
        self.events: List[dict] = []

    def process(self, frame: bytes) -> List[bytes]:
        """Accept one request and return zero or more response frames."""
        raw = bytes(frame)
        try:
            parsed = parse_frame(raw)
            self._validate_common(parsed)
            if self.config.dialect == Dialect.MODEL_V1_1:
                if parsed.opcode == RDMA_WRITE_ONLY:
                    self._accept_model_write(parsed, raw)
                    return []
                if parsed.opcode == RDMA_READ_REQUEST:
                    response = self._accept_model_read(parsed, raw)
                    return [] if response is None else [response]
            if parsed.opcode == RDMA_WRITE_ONLY:
                self._accept_write(parsed, raw)
                return []
            if parsed.opcode == RDMA_READ_REQUEST:
                return self._accept_read(parsed, raw)
            raise RdmaProtocolError(
                "unsupported-opcode",
                "endpoint accepts only WRITE-only and READ-request",
                opcode=parsed.opcode,
            )
        except RdmaProtocolError as error:
            self._event(
                "rejected",
                frame_sha256=hashlib.sha256(raw).hexdigest(),
                error_code=error.code,
                error=str(error),
                details=error.details,
            )
            raise

    def _validate_common(self, frame: ParsedFrame) -> None:
        if frame.grh_prefix >> 28 != 6:
            raise RdmaProtocolError(
                "bad-grh-version", "GRH version must be 6", actual=frame.grh_prefix >> 28
            )
        if frame.grh_next_header != GRH_NEXT_HEADER:
            raise RdmaProtocolError(
                "bad-grh-next-header",
                "GRH next-header is invalid",
                actual=frame.grh_next_header,
                expected=GRH_NEXT_HEADER,
            )
        if frame.partition_key != 0xFFFF:
            raise RdmaProtocolError(
                "bad-partition-key", "BTH partition key must be 0xffff"
            )
        if frame.qpn != self.config.qpn:
            raise RdmaProtocolError(
                "qpn-mismatch",
                "BTH destination QPN does not identify this endpoint",
                actual=frame.qpn,
                expected=self.config.qpn,
            )
        if frame.rkey != self.config.rkey:
            raise RdmaProtocolError(
                "rkey-mismatch",
                "RETH RKey does not identify the configured memory region",
                actual=frame.rkey,
                expected=self.config.rkey,
            )
        actual_grh_length = BTH_LEN + RETH_LEN + len(frame.payload)
        if self.config.dialect in (Dialect.STRICT_V1, Dialect.MODEL_V1_1):
            if frame.grh_payload_length != actual_grh_length:
                raise RdmaProtocolError(
                    "grh-length-mismatch",
                    "GRH payload length is not exact",
                    actual=frame.grh_payload_length,
                    expected=actual_grh_length,
                )
        else:
            expected = (
                self.config.legacy_write_length
                if frame.opcode == RDMA_WRITE_ONLY
                else 64
            )
            if frame.grh_payload_length != expected:
                raise RdmaProtocolError(
                    "grh-length-mismatch",
                    "legacy GRH length differs from the V1 model contract",
                    actual=frame.grh_payload_length,
                    expected=expected,
                )

    def _validate_psn(self, opcode: int, psn: int) -> None:
        if opcode == RDMA_WRITE_ONLY:
            expected = self._expected_write_psn
            code = "write-psn-mismatch"
        else:
            expected = self._expected_read_psn
            code = "read-psn-mismatch"
        if expected is not None and psn != expected:
            raise RdmaProtocolError(
                code, "packet sequence number is not the expected value", actual=psn, expected=expected
            )

    def _advance_psn(self, opcode: int) -> None:
        if opcode == RDMA_WRITE_ONLY and self._expected_write_psn is not None:
            self._expected_write_psn = (self._expected_write_psn + 1) & 0xFFFFFF
        if opcode == RDMA_READ_REQUEST and self._expected_read_psn is not None:
            self._expected_read_psn = (self._expected_read_psn + 1) & 0xFFFFFF

    def _validate_address(self, address: int, length: int) -> Tuple[int, int]:
        if address < self.config.base_address:
            raise RdmaProtocolError(
                "address-out-of-range", "RETH address precedes the memory region", address=address
            )
        relative = address - self.config.base_address
        if address > 0xFFFFFFFFFFFFFFFF or length <= 0 or relative + length > self.config.mr_size:
            raise RdmaProtocolError(
                "address-out-of-range",
                "RETH address range is outside the memory region",
                address=address,
                length=length,
            )
        if relative % self.config.slot_size:
            raise RdmaProtocolError(
                "unaligned-slot-address",
                "RETH address is not aligned to a time-wheel slot",
                address=address,
                slot_size=self.config.slot_size,
            )
        return relative, relative // self.config.slot_size

    def _decode_write_body(self, frame: ParsedFrame) -> Tuple[RecordHeader, bytes, Context]:
        if self.config.dialect == Dialect.STRICT_V1:
            if frame.dma_length != len(frame.payload):
                raise RdmaProtocolError(
                    "dma-length-mismatch",
                    "strict WRITE length must equal the transmitted RDMA payload",
                    actual=len(frame.payload),
                    declared=frame.dma_length,
                )
            header, body = RecordHeader.decode(frame.payload)
            context = Context.unpack(body)
            if header.flags != context.flags & 0xFFFF:
                raise RdmaProtocolError(
                    "record-flags-mismatch",
                    "record flags do not mirror the context flags",
                    header_flags=header.flags,
                    context_flags=context.flags,
                )
            return header, body, context
        if frame.dma_length != self.config.legacy_write_length:
            raise RdmaProtocolError(
                "dma-length-mismatch",
                "legacy WRITE length differs from its fixed reservation",
                actual=frame.dma_length,
                expected=self.config.legacy_write_length,
            )
        if len(frame.payload) > frame.dma_length:
            raise RdmaProtocolError(
                "write-payload-too-large",
                "legacy WRITE body exceeds its advertised reservation",
                actual=len(frame.payload),
                maximum=frame.dma_length,
            )
        context = Context.unpack(frame.payload)
        body = frame.payload
        header = RecordHeader.create(
            body,
            len(body) - CONTEXT_LEN,
            self._next_record_sequence,
            flags=context.flags & 0xFFFF,
        )
        return header, body, context

    def _accept_write(self, frame: ParsedFrame, raw: bytes) -> None:
        self._validate_psn(frame.opcode, frame.psn)
        relative, slot = self._validate_address(frame.address, max(1, frame.dma_length))
        header, body, context = self._decode_write_body(frame)
        if context.release_slot != slot:
            raise RdmaProtocolError(
                "release-slot-mismatch",
                "context release slot does not match the RETH address",
                context_slot=context.release_slot,
                address_slot=slot,
            )
        stored = header.pack() + body
        tail = self._slot_tails[frame.address]
        if tail + len(stored) > self.config.slot_size:
            raise RdmaProtocolError(
                "slot-capacity-exceeded",
                "record does not fit in the addressed slot",
                used=tail,
                record_length=len(stored),
                slot_size=self.config.slot_size,
            )
        memory_offset = relative + tail
        self.memory[memory_offset : memory_offset + len(stored)] = stored
        self._records[frame.address].append(
            _StoredRecord(tail, len(stored), header, context)
        )
        self._slot_tails[frame.address] += len(stored)
        self._next_record_sequence = max(
            self._next_record_sequence + 1, header.sequence + 1
        )
        self._advance_psn(frame.opcode)
        self._event(
            "write",
            frame_sha256=hashlib.sha256(raw).hexdigest(),
            address=frame.address,
            memory_offset=memory_offset,
            record_offset=tail,
            record_length=len(stored),
            record_sequence=header.sequence,
            packet_length=header.packet_length,
            qpn=frame.qpn,
            rkey=frame.rkey,
            psn=frame.psn,
            link_id=context.link_id,
            release_slot=context.release_slot,
        )

    def _model_address(self, address: int, length: int) -> Tuple[int, int, int]:
        if address < self.config.base_address:
            raise RdmaProtocolError(
                "address-out-of-range", "RETH address precedes the memory region"
            )
        relative = address - self.config.base_address
        if length <= 0 or relative + length > self.config.mr_size:
            raise RdmaProtocolError(
                "address-out-of-range",
                "RETH address range is outside the memory region",
                address=address,
                length=length,
            )
        within_slot = relative % self.config.slot_size
        if within_slot % self.config.record_stride:
            raise RdmaProtocolError(
                "unaligned-record-address",
                "RETH address is not aligned to a record stride",
                address=address,
                record_stride=self.config.record_stride,
            )
        return (
            relative,
            relative // self.config.slot_size,
            within_slot // self.config.record_stride,
        )

    def _accept_model_write(self, frame: ParsedFrame, raw: bytes) -> None:
        self._validate_psn(frame.opcode, frame.psn)
        if frame.dma_length != len(frame.payload):
            raise RdmaProtocolError(
                "dma-length-mismatch",
                "model WRITE length must equal the transmitted payload",
                actual=len(frame.payload),
                declared=frame.dma_length,
            )
        if frame.dma_length > self.config.record_stride:
            raise RdmaProtocolError(
                "record-stride-exceeded",
                "model record is larger than its reserved stride",
                actual=frame.dma_length,
                maximum=self.config.record_stride,
            )
        relative, slot, record_index = self._model_address(
            frame.address, frame.dma_length
        )
        context = ModelContext.unpack(frame.payload)
        if context.record_length != len(frame.payload):
            raise RdmaProtocolError(
                "dma-length-mismatch",
                "context record length does not equal the transmitted payload",
                actual=len(frame.payload),
                declared=context.record_length,
            )
        if context.release_slot != slot or context.record_index != record_index:
            raise RdmaProtocolError(
                "record-address-mismatch",
                "record context does not match its remote address",
                address_slot=slot,
                context_slot=context.release_slot,
                address_record=record_index,
                context_record=context.record_index,
            )
        if len(frame.payload[MODEL_CONTEXT_LEN:]) != context.original_length:
            raise RdmaProtocolError(
                "original-length-mismatch",
                "original frame does not match the context length",
            )
        if frame.address in self._model_records:
            raise RdmaProtocolError(
                "record-overwrite",
                "an unread record already occupies this remote address",
                address=frame.address,
            )
        self.memory[relative : relative + len(frame.payload)] = frame.payload
        self._model_records[frame.address] = bytes(frame.payload)
        self._advance_psn(frame.opcode)
        self._event(
            "model-write",
            frame_sha256=hashlib.sha256(raw).hexdigest(),
            address=frame.address,
            memory_offset=relative,
            record_length=len(frame.payload),
            packet_length=context.original_length,
            qpn=frame.qpn,
            rkey=frame.rkey,
            psn=frame.psn,
            link_id=context.link_id,
            release_slot=context.release_slot,
            record_index=context.record_index,
            drop_flag=context.flags & 1,
        )

    def _accept_model_read(
        self, frame: ParsedFrame, raw: bytes
    ) -> Optional[bytes]:
        self._validate_psn(frame.opcode, frame.psn)
        if frame.payload:
            raise RdmaProtocolError(
                "read-payload-length",
                "model READ request must end after RETH",
                actual=len(frame.payload),
                expected=0,
            )
        if frame.dma_length != self.config.record_stride:
            raise RdmaProtocolError(
                "dma-length-mismatch",
                "model READ must request exactly one record stride",
                actual=frame.dma_length,
                expected=self.config.record_stride,
            )
        relative, slot, record_index = self._model_address(
            frame.address, frame.dma_length
        )
        payload = self._model_records.get(frame.address)
        response = None
        if payload is not None:
            response = self._build_model_response(frame, payload)
            if self.config.consume_on_read:
                self.memory[relative : relative + len(payload)] = bytes(len(payload))
                del self._model_records[frame.address]
        self._advance_psn(frame.opcode)
        self._event(
            "model-read",
            frame_sha256=hashlib.sha256(raw).hexdigest(),
            address=frame.address,
            release_slot=slot,
            record_index=record_index,
            qpn=frame.qpn,
            rkey=frame.rkey,
            psn=frame.psn,
            response_count=0 if response is None else 1,
            consumed=bool(response is not None and self.config.consume_on_read),
        )
        return response

    def _build_model_response(self, request: ParsedFrame, payload: bytes) -> bytes:
        grh = (
            _GRH_PREFIX.pack(
                6 << 28,
                BTH_LEN + AETH_LEN + len(payload),
                GRH_NEXT_HEADER,
                0xFF,
            )
            + request.destination_gid
            + request.source_gid
        )
        bth = _BTH.pack(
            RDMA_READ_RESPONSE_ONLY,
            0,
            0xFFFF,
            0,
            _pack_u24(self.config.peer_qpn),
            0,
            _pack_u24(self._next_response_psn),
        )
        aeth = _AETH.pack(0, _pack_u24(self._next_response_psn))
        response = (
            _ETH.pack(
                request.source_mac,
                request.destination_mac,
                ETHERTYPE_ROCE,
            )
            + grh
            + bth
            + aeth
            + payload
        )
        self._next_response_psn = (self._next_response_psn + 1) & 0xFFFFFF
        return response

    def _accept_read(self, frame: ParsedFrame, raw: bytes) -> List[bytes]:
        self._validate_psn(frame.opcode, frame.psn)
        relative, slot = self._validate_address(frame.address, frame.dma_length)
        if frame.dma_length != self.config.slot_size:
            raise RdmaProtocolError(
                "dma-length-mismatch",
                "READ must request exactly one complete slot",
                actual=frame.dma_length,
                expected=self.config.slot_size,
            )
        if len(frame.payload) != CONTEXT_LEN:
            raise RdmaProtocolError(
                "read-payload-length",
                "READ request must contain exactly one emulation context",
                actual=len(frame.payload),
                expected=CONTEXT_LEN,
            )
        request_context = Context.unpack(frame.payload)
        if request_context.release_slot != slot:
            raise RdmaProtocolError(
                "release-slot-mismatch",
                "READ context slot does not match the RETH address",
                context_slot=request_context.release_slot,
                address_slot=slot,
            )
        records = list(self._records.get(frame.address, ()))
        responses: List[bytes] = []
        for record in records:
            start = relative + record.offset
            stored = bytes(self.memory[start : start + record.total_length])
            header, body = RecordHeader.decode(stored)
            if header != record.header:
                raise RdmaProtocolError(
                    "memory-record-mismatch", "record metadata differs from memory contents"
                )
            responses.append(self._build_response(frame, body))
        if self.config.consume_on_read and records:
            self._records[frame.address].clear()
            self._slot_tails[frame.address] = 0
            self.memory[relative : relative + self.config.slot_size] = bytes(
                self.config.slot_size
            )
        self._advance_psn(frame.opcode)
        self._event(
            "read",
            frame_sha256=hashlib.sha256(raw).hexdigest(),
            address=frame.address,
            release_slot=slot,
            qpn=frame.qpn,
            rkey=frame.rkey,
            psn=frame.psn,
            response_count=len(responses),
            record_sequences=[record.header.sequence for record in records],
            consumed=bool(self.config.consume_on_read and records),
        )
        return responses

    def _build_response(self, request: ParsedFrame, body: bytes) -> bytes:
        response = _build_frame(
            destination_mac=request.source_mac,
            source_mac=request.destination_mac,
            source_gid=request.destination_gid,
            destination_gid=request.source_gid,
            opcode=RDMA_READ_RESPONSE_ONLY,
            qpn=self.config.peer_qpn,
            psn=self._next_response_psn,
            address=request.address,
            rkey=self.config.rkey,
            dma_length=len(body),
            payload=body,
        )
        self._next_response_psn = (self._next_response_psn + 1) & 0xFFFFFF
        return response

    def inject_fault(
        self, frame: bytes, fault: Fault, value: Optional[int] = None
    ) -> bytes:
        """Return a corrupted copy for negative tests and record the mutation."""
        fault = Fault(fault)
        mutated = bytearray(frame)
        defaults = {
            Fault.OPCODE: 0xFF,
            Fault.QPN: 1,
            Fault.RKEY: 1,
            Fault.ADDRESS: 1,
            Fault.LENGTH: 1,
            Fault.PSN: 1,
            Fault.GRH_LENGTH: 1,
            Fault.TRUNCATE: 1,
        }
        amount = defaults.get(fault, 0) if value is None else value
        if fault == Fault.OPCODE:
            mutated[BTH_OFFSET] = amount & 0xFF
        elif fault == Fault.QPN:
            current = _u24(mutated[BTH_OFFSET + 5 : BTH_OFFSET + 8])
            mutated[BTH_OFFSET + 5 : BTH_OFFSET + 8] = _pack_u24(
                (current + amount) & 0xFFFFFF
            )
        elif fault == Fault.RKEY:
            current = int.from_bytes(mutated[RETH_OFFSET + 8 : RETH_OFFSET + 12], "big")
            mutated[RETH_OFFSET + 8 : RETH_OFFSET + 12] = ((current + amount) & 0xFFFFFFFF).to_bytes(4, "big")
        elif fault == Fault.ADDRESS:
            current = int.from_bytes(mutated[RETH_OFFSET : RETH_OFFSET + 8], "big")
            mutated[RETH_OFFSET : RETH_OFFSET + 8] = ((current + amount) & 0xFFFFFFFFFFFFFFFF).to_bytes(8, "big")
        elif fault == Fault.LENGTH:
            current = int.from_bytes(mutated[RETH_OFFSET + 12 : RETH_OFFSET + 16], "big")
            mutated[RETH_OFFSET + 12 : RETH_OFFSET + 16] = ((current + amount) & 0xFFFFFFFF).to_bytes(4, "big")
        elif fault == Fault.PSN:
            current = _u24(mutated[BTH_OFFSET + 9 : BTH_OFFSET + 12])
            mutated[BTH_OFFSET + 9 : BTH_OFFSET + 12] = _pack_u24(
                (current + amount) & 0xFFFFFF
            )
        elif fault == Fault.GRH_LENGTH:
            offset = ETH_LEN + 4
            current = int.from_bytes(mutated[offset : offset + 2], "big")
            mutated[offset : offset + 2] = ((current + amount) & 0xFFFF).to_bytes(2, "big")
        elif fault == Fault.RECORD_CRC:
            offset = PAYLOAD_OFFSET + 20
            if len(mutated) < offset + 4:
                raise ValueError("frame has no complete record CRC to corrupt")
            mutated[offset] ^= 0x01
        elif fault == Fault.TRUNCATE:
            if amount <= 0 or amount >= len(mutated):
                raise ValueError("truncate amount must leave a non-empty frame")
            del mutated[-amount:]
        result = bytes(mutated)
        self._event(
            "fault-injected",
            fault=fault.value,
            value=amount,
            before_sha256=hashlib.sha256(frame).hexdigest(),
            after_sha256=hashlib.sha256(result).hexdigest(),
        )
        return result

    def pending_records(self, address: int) -> int:
        if self.config.dialect == Dialect.MODEL_V1_1:
            return int(address in self._model_records)
        return len(self._records.get(address, ()))

    def memory_record(self, address: int, fifo_index: int = 0) -> bytes:
        """Expose the exact MR bytes of one queued record for test evidence."""
        if self.config.dialect == Dialect.MODEL_V1_1:
            if fifo_index != 0 or address not in self._model_records:
                raise IndexError("no such queued record")
            return self._model_records[address]
        relative, _ = self._validate_address(address, 1)
        try:
            record = list(self._records[address])[fifo_index]
        except (IndexError, KeyError):
            raise IndexError("no such queued record")
        start = relative + record.offset
        return bytes(self.memory[start : start + record.total_length])

    def evidence(self) -> dict:
        config = asdict(self.config)
        config["dialect"] = self.config.dialect.value
        return {
            "schema": self.EVIDENCE_SCHEMA,
            "generated_unix_ns": time.time_ns(),
            "config": config,
            "memory": {
                "size": len(self.memory),
                "sha256": hashlib.sha256(self.memory).hexdigest(),
                "pending_records": (
                    len(self._model_records)
                    if self.config.dialect == Dialect.MODEL_V1_1
                    else sum(len(records) for records in self._records.values())
                ),
            },
            "counters": {
                "accepted_writes": sum(
                    event["kind"] in ("write", "model-write")
                    for event in self.events
                ),
                "accepted_reads": sum(
                    event["kind"] in ("read", "model-read")
                    for event in self.events
                ),
                "rejections": sum(event["kind"] == "rejected" for event in self.events),
                "faults_injected": sum(event["kind"] == "fault-injected" for event in self.events),
            },
            "events": list(self.events),
        }

    def write_evidence(self, path: Path) -> None:
        Path(path).write_text(
            json.dumps(self.evidence(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def _event(self, kind: str, **fields: object) -> None:
        self.events.append(
            {"event_index": len(self.events), "timestamp_unix_ns": time.time_ns(), "kind": kind, **fields}
        )
