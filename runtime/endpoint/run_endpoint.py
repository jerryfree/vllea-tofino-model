#!/usr/bin/env python3
"""AF_PACKET wrapper that connects the memory endpoint to Tofino Model veth5."""

from __future__ import annotations

import argparse
import json
import signal
import socket
import time
from pathlib import Path

from rdma_endpoint import Dialect, MemoryEndpoint, ProtocolConfig, RdmaProtocolError


PACKET_OUTGOING = 4


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--interface", default="veth5")
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path)
    parser.add_argument("--base-address", type=lambda value: int(value, 0), default=0x100000000)
    parser.add_argument("--mr-size", type=lambda value: int(value, 0), default=4 * 65536)
    parser.add_argument("--qpn", type=lambda value: int(value, 0), default=0x010203)
    parser.add_argument("--peer-qpn", type=lambda value: int(value, 0), default=0x010203)
    parser.add_argument("--rkey", type=lambda value: int(value, 0), default=0xA1B2C3D4)
    parser.add_argument("--expected-requests", type=int, default=0)
    parser.add_argument("--idle-timeout", type=float, default=30.0)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    endpoint = MemoryEndpoint(
        ProtocolConfig(
            base_address=args.base_address,
            mr_size=args.mr_size,
            qpn=args.qpn,
            peer_qpn=args.peer_qpn,
            rkey=args.rkey,
            dialect=Dialect.MODEL_V1_1,
            expected_write_psn=None,
            expected_read_psn=None,
        )
    )
    running = True

    def stop(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x8915))
    sock.bind((args.interface, 0))
    sock.settimeout(0.25)
    if args.ready_file:
        args.ready_file.parent.mkdir(parents=True, exist_ok=True)
        args.ready_file.write_text(
            json.dumps({"interface": args.interface, "pid": __import__("os").getpid()})
            + "\n"
        )
    accepted = 0
    last_activity = time.monotonic()
    try:
        while running:
            if args.expected_requests and accepted >= args.expected_requests:
                break
            if time.monotonic() - last_activity > args.idle_timeout:
                endpoint._event("idle-timeout", seconds=args.idle_timeout)
                break
            try:
                frame, address = sock.recvfrom(65535)
            except socket.timeout:
                continue
            if len(address) > 2 and address[2] == PACKET_OUTGOING:
                continue
            last_activity = time.monotonic()
            try:
                responses = endpoint.process(frame)
            except RdmaProtocolError:
                continue
            accepted += 1
            for response in responses:
                sock.send(response)
    finally:
        endpoint.write_evidence(args.evidence)
        if args.ready_file:
            args.ready_file.unlink(missing_ok=True)
        sock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
