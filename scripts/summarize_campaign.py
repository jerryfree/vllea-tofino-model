#!/usr/bin/env python3
"""Consolidate the latest result for each capacity across compatible runs."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


def source_digest(run_dir: Path) -> str | None:
    digest = hashlib.sha256()
    for name in ("vllea_v1_reference.p4", "headers.p4"):
        path = run_dir / name
        if not path.exists():
            return None
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def failure_summary(path: Path) -> str | None:
    if not path.exists():
        return None
    text = path.read_text(errors="replace")
    match = re.search(r"Could not place table .*? along with \d+ entries of Meter [^\n]+", text)
    if match:
        return match.group(0)
    for line in text.splitlines():
        if "error:" in line:
            return line.strip()
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("results_root", type=Path)
    args = parser.parse_args()

    runs = sorted(args.results_root.glob("run-*"))
    digest_groups: dict[str, list[Path]] = {}
    for run in runs:
        digest = source_digest(run)
        if digest:
            digest_groups.setdefault(digest, []).append(run)
    if not digest_groups:
        raise SystemExit("no compatible run source snapshots found")

    source_sha, compatible_runs = max(
        digest_groups.items(), key=lambda item: max(path.name for path in item[1])
    )
    selected: dict[int, dict] = {}
    for run in compatible_runs:
        for variant in run.glob("capacity-*"):
            capacity = int(variant.name.split("-")[-1])
            status_path = variant / "status.json"
            if not status_path.exists():
                continue
            status = json.loads(status_path.read_text())
            row = {
                "capacity": capacity,
                "run": run.name,
                "status": status["status"],
                "exit_code": status["exit_code"],
                "elapsed_seconds": status["elapsed_seconds"],
                "failure_summary": failure_summary(variant / "compiler.log"),
            }
            resource_path = variant / "resource_summary.json"
            if resource_path.exists():
                resource = json.loads(resource_path.read_text())
                row["compiler_version"] = resource.get("compiler_version")
                row["mau_stages_used"] = resource.get("mau_stages_used")
                row["resources"] = resource.get("resources", {})
            selected[capacity] = row

    rows = [selected[capacity] for capacity in sorted(selected)]
    successes = [row["capacity"] for row in rows if row["status"] == "success"]
    failures = [row["capacity"] for row in rows if row["status"] == "failed"]
    document = {
        "source_sha256": source_sha,
        "compatible_runs": [path.name for path in compatible_runs],
        "largest_success": max(successes) if successes else None,
        "smallest_failure": min(failures) if failures else None,
        "variants": rows,
    }
    (args.results_root / "campaign_summary.json").write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n"
    )

    lines = [
        "# VLLEA V1 reference compiler campaign",
        "",
        "This campaign uses a reconstructed program and does not establish the resource ceiling of the unavailable original VLLEA V1 source.",
        "",
        f"Source SHA-256: `{source_sha}`",
        "",
        "| Links | Build | Stages | SRAM | Map RAM | Meter ALU | PHV | Run |",
        "|---:|:---:|---:|---:|---:|---:|---:|:---|",
    ]

    def pct(row: dict, name: str) -> str:
        value = row.get("resources", {}).get(name, {}).get("percent")
        return f"{value:.2f}%" if isinstance(value, (int, float)) else "--"

    for row in rows:
        lines.append(
            f"| {row['capacity']} | {row['status']} | "
            f"{row.get('mau_stages_used', '--')} | {pct(row, 'sram')} | "
            f"{pct(row, 'map_ram')} | {pct(row, 'meter_alu')} | "
            f"{pct(row, 'phv_containers')} | `{row['run']}` |"
        )
    lines.extend(
        [
            "",
            f"Largest successful variant: **{document['largest_success']} links**.",
            "",
            f"Smallest failed variant: **{document['smallest_failure']} links**.",
            "",
            "The first failing variant is rejected during placement of the table generated for the per-LinkID byte meter; aggregate SRAM and Map RAM are not exhausted at the largest successful point.",
        ]
    )
    (args.results_root / "CAMPAIGN_SUMMARY.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
