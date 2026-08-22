#!/usr/bin/env python3
"""Aggregate successful and failed capacity builds into JSON and Markdown."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


RESOURCE_ORDER = [
    "sram",
    "map_ram",
    "tcam",
    "meter_alu",
    "hash_bits",
    "vliw_instructions",
    "phv_containers",
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    rows = []
    for variant in sorted(
        args.run_dir.glob("capacity-*"),
        key=lambda path: int(path.name.split("-")[-1]),
    ):
        capacity = int(variant.name.split("-")[-1])
        status_path = variant / "status.json"
        status = json.loads(status_path.read_text()) if status_path.exists() else {}
        row = {
            "capacity": capacity,
            "status": status.get("status", "missing"),
            "exit_code": status.get("exit_code"),
            "elapsed_seconds": status.get("elapsed_seconds"),
        }
        summary_path = variant / "resource_summary.json"
        if summary_path.exists():
            summary = json.loads(summary_path.read_text())
            row["compiler_version"] = summary.get("compiler_version")
            row["mau_stages_used"] = summary.get("mau_stages_used")
            row["resources"] = summary.get("resources", {})
        rows.append(row)

    aggregate = {"run_dir": str(args.run_dir), "variants": rows}
    (args.run_dir / "summary.json").write_text(
        json.dumps(aggregate, indent=2, sort_keys=True) + "\n"
    )

    lines = [
        "# VLLEA V1 reference compilation summary",
        "",
        "These figures describe the reconstructed reference program, not the unavailable original VLLEA V1 source.",
        "",
        "| Configured links | Build | Stages | SRAM | Map RAM | TCAM | Meter ALU | Hash bits | VLIW | PHV | Time (s) |",
        "|---:|:---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        resources = row.get("resources", {})

        def pct(name: str) -> str:
            value = resources.get(name, {}).get("percent")
            return f"{value:.2f}%" if isinstance(value, (int, float)) else "--"

        elapsed = row.get("elapsed_seconds")
        elapsed_text = f"{elapsed:.2f}" if isinstance(elapsed, (int, float)) else "--"
        lines.append(
            "| {capacity} | {status} | {stages} | {sram} | {map_ram} | {tcam} | "
            "{meter} | {hash_bits} | {vliw} | {phv} | {elapsed} |".format(
                capacity=row["capacity"],
                status=row["status"],
                stages=row.get("mau_stages_used", "--"),
                sram=pct("sram"),
                map_ram=pct("map_ram"),
                tcam=pct("tcam"),
                meter=pct("meter_alu"),
                hash_bits=pct("hash_bits"),
                vliw=pct("vliw_instructions"),
                phv=pct("phv_containers"),
                elapsed=elapsed_text,
            )
        )
    lines.extend(
        [
            "",
            "Percentages are computed from the capacities embedded in each compiler stage of `resources.json`; no external hardware-capacity constants are assumed.",
        ]
    )
    (args.run_dir / "SUMMARY.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
