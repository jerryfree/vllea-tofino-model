#!/usr/bin/env python3
"""Summarize a Tofino resources.json without vendor-capacity guesswork."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable


def ratio(used: int, total: int) -> dict[str, float | int | None]:
    return {
        "used": used,
        "total": total,
        "percent": round(100.0 * used / total, 4) if total else None,
    }


def sum_stage_resource(
    stages: list[dict[str, Any]],
    total_stages: int,
    section: str,
    items: str,
    capacity: Callable[[dict[str, Any]], int],
) -> dict[str, float | int | None]:
    used = sum(len(stage[section][items]) for stage in stages)
    per_stage = max(capacity(stage[section]) for stage in stages)
    total = total_stages * per_stage
    return ratio(used, total)


def summarize(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text())
    resources = document["resources"]
    mau = resources["mau"]
    stages = mau["mau_stages"]
    total_stages = mau["nStages"]

    summary: dict[str, Any] = {
        "source": str(path),
        "program_name": document.get("program_name"),
        "compiler_version": document.get("compiler_version"),
        "build_date": document.get("build_date"),
        "run_id": document.get("run_id"),
        "mau_stages_used": 1 + max(stage["stage_number"] for stage in stages),
        "target_mau_stages": total_stages,
        "resources": {},
    }
    output = summary["resources"]
    output["sram"] = sum_stage_resource(
        stages,
        total_stages,
        "rams",
        "srams",
        lambda value: value["nRows"] * value["nColumns"],
    )
    output["map_ram"] = sum_stage_resource(
        stages,
        total_stages,
        "map_rams",
        "maprams",
        lambda value: value["nRows"] * value["nUnits"],
    )
    output["tcam"] = sum_stage_resource(
        stages,
        total_stages,
        "tcams",
        "tcams",
        lambda value: value["nRows"] * value["nColumns"],
    )
    output["meter_alu"] = sum_stage_resource(
        stages,
        total_stages,
        "meter_alus",
        "meters",
        lambda value: value["nAlus"],
    )
    output["statistic_alu"] = sum_stage_resource(
        stages,
        total_stages,
        "statistic_alus",
        "stats",
        lambda value: value["nAlus"],
    )
    output["hash_bits"] = sum_stage_resource(
        stages,
        total_stages,
        "hash_bits",
        "bits",
        lambda value: value["nBits"] * value["nFunctions"],
    )
    output["vliw_instructions"] = sum_stage_resource(
        stages,
        total_stages,
        "vliw",
        "instructions",
        lambda value: value["size"],
    )
    output["action_bus_bytes"] = sum_stage_resource(
        stages,
        total_stages,
        "action_bus_bytes",
        "bytes",
        lambda value: value["size"],
    )
    output["exact_search_buses"] = sum_stage_resource(
        stages,
        total_stages,
        "exm_search_buses",
        "ids",
        lambda value: value["size"],
    )
    output["exact_result_buses"] = sum_stage_resource(
        stages,
        total_stages,
        "exm_result_buses",
        "ids",
        lambda value: value["size"],
    )
    output["logical_tables"] = sum_stage_resource(
        stages,
        total_stages,
        "logical_tables",
        "ids",
        lambda value: value["size"],
    )
    output["input_xbar_bytes"] = sum_stage_resource(
        stages,
        total_stages,
        "xbar_bytes",
        "bytes",
        lambda value: value["size"],
    )

    action_slots_used = 0
    action_slots_per_stage = sum(
        slot_class["maximum_slots"] for slot_class in stages[0]["action_slots"]
    )
    for stage in stages:
        for slot_class in stage["action_slots"]:
            action_slots_used += slot_class["number_used"]
    action_slots_total = total_stages * action_slots_per_stage
    output["action_slots"] = ratio(action_slots_used, action_slots_total)

    phv_capacity = resources.get("phv_containers", {}).get("normal", [])
    phv_path = path.with_name("phv.json")
    if phv_capacity and phv_path.exists():
        phv_document = json.loads(phv_path.read_text())
        used = sum(
            1
            for container in phv_document.get("containers", [])
            if container.get("container_type") == "normal"
        )
        total = sum(item["units"] for item in phv_capacity)
        output["phv_containers"] = ratio(used, total)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("resources_json", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    summary = summarize(args.resources_json)
    rendered = json.dumps(summary, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered)
    else:
        print(rendered, end="")


if __name__ == "__main__":
    main()
