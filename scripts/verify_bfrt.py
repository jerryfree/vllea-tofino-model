#!/usr/bin/env python3
"""Fail closed if a successful build omits a required VLLEA component."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("bf_rt_json", type=Path)
    parser.add_argument("--capacity", type=int, required=True)
    parser.add_argument("--lut-entries", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    document = json.loads(args.bf_rt_json.read_text())
    tables = {table["name"].split(".")[-1]: table for table in document["tables"]}
    expected = {
        "flow_to_link": (args.capacity, "MatchAction_Direct"),
        "link_profile": (args.capacity, "MatchAction_Direct"),
        "rdma_write_profile": (args.capacity, "MatchAction_Direct"),
        "rate_meter": (args.capacity, "Meter"),
        "psn_register": (args.capacity, "Register"),
        "last_seen_register": (args.capacity, "Register"),
        "token_register": (args.capacity, "Register"),
        "front_slot_register": (1, "Register"),
        "slot_boundary_register": (1, "Register"),
        "loss_compare_lut": (65536, "MatchAction_Direct"),
        "log_rate_lut": (args.lut_entries, "MatchAction_Direct"),
        "log_elapsed_lut": (args.lut_entries, "MatchAction_Direct"),
        "exp_lut": (args.lut_entries, "MatchAction_Direct"),
        "target_slot_stage": (1, "MatchAction_Direct"),
        "slot_offset_stage": (1, "MatchAction_Direct"),
        "timer_slot_offset_stage": (1, "MatchAction_Direct"),
        "timer_read_profile": (1, "MatchAction_Direct"),
        "slot_write_index_register": (65536, "Register"),
        "slot_read_index_register": (65536, "Register"),
        "slot_record_count_register": (65536, "Register"),
    }
    verified = {}
    errors = []
    for name, (size, table_type) in expected.items():
        table = tables.get(name)
        if table is None:
            errors.append(f"missing {name}")
            continue
        observed = {"size": table.get("size"), "table_type": table.get("table_type")}
        verified[name] = observed
        if observed["size"] != size:
            errors.append(f"{name}: size {observed['size']} != {size}")
        if observed["table_type"] != table_type:
            errors.append(
                f"{name}: table_type {observed['table_type']} != {table_type}"
            )

    result = {
        "status": "success" if not errors else "failed",
        "capacity": args.capacity,
        "lut_entries": args.lut_entries,
        "verified": verified,
        "errors": errors,
    }
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    if errors:
        raise SystemExit("; ".join(errors))


if __name__ == "__main__":
    main()
