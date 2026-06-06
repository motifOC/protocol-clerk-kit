#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path
from typing import Any

from protocol_clerk import (
    build_model_prompt,
    build_packet,
    build_repair_prompt,
    call_model,
    load_config,
    packet_to_markdown,
    validate_output,
    write_json,
)


INFRASTRUCTURE_ERROR_MARKERS = (
    "model_load_failed_vision_tower",
    "Failed to load model",
    "Connection refused",
    "Operation not permitted",
)


def resolve_case_path(raw: str, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def is_infrastructure_error(message: str) -> bool:
    return any(marker in message for marker in INFRASTRUCTURE_ERROR_MARKERS)


def run_case(
    case: dict[str, Any],
    base_dir: Path,
    run_root: Path,
    config: dict[str, Any] | None,
    with_model: bool,
    max_steps: int,
    max_materials: int,
    max_flags: int,
    repair_attempts: int,
) -> dict[str, Any]:
    started = time.time()
    case_id = case["case_id"]
    case_dir = run_root / case_id
    case_dir.mkdir(parents=True, exist_ok=True)
    input_paths = [resolve_case_path(raw, base_dir) for raw in case["inputs"]]

    packet = build_packet(
        input_paths,
        task_note=case.get("task_note", ""),
        max_steps=max_steps,
        max_materials=max_materials,
        max_flags=max_flags,
    )
    packet_markdown = packet_to_markdown(packet)
    prompt = build_model_prompt(packet_markdown)

    write_json(case_dir / "deterministic_summary.json", packet)
    (case_dir / "deterministic_summary.md").write_text(packet_markdown, encoding="utf-8")
    (case_dir / "prompt_packet.md").write_text(prompt, encoding="utf-8")

    expected_min_steps = int(case.get("expected_min_steps", 1))
    expected_min_materials = int(case.get("expected_min_materials", 0))
    expected_min_critical_lines = int(case.get("expected_min_critical_lines", 0))
    parse_pass = (
        len(packet["documents"]) == len(input_paths)
        and not packet["parse_errors"]
        and packet["step_count"] >= expected_min_steps
        and packet["material_count"] >= expected_min_materials
        and packet["critical_line_count"] >= expected_min_critical_lines
    )

    validation_pass = ""
    errors = ""
    warnings = ""
    repairs_used = 0
    if with_model:
        if config is None:
            raise RuntimeError("with_model=True requires a loaded config")
        try:
            output = call_model(config, prompt)
        except Exception as exc:
            validation_pass = "False"
            errors = f"model_call_failed: {type(exc).__name__}: {exc}"
            (case_dir / "model_error.txt").write_text(errors + "\n", encoding="utf-8")
        else:
            validation = None
            for attempt in range(repair_attempts + 1):
                (case_dir / f"model_output_attempt{attempt}.md").write_text(output + "\n", encoding="utf-8")
                validation = validate_output(output, packet)
                write_json(case_dir / f"validation_report_attempt{attempt}.json", validation)
                if validation["passed"] or attempt >= repair_attempts:
                    break
                repairs_used += 1
                output = call_model(config, build_repair_prompt(prompt, output, validation))

            (case_dir / "model_output.md").write_text(output + "\n", encoding="utf-8")
            write_json(case_dir / "validation_report.json", validation)
            validation_pass = str(bool(validation["passed"]))
            errors = "; ".join(validation["errors"])
            warnings = "; ".join(validation["warnings"])

    return {
        "case_id": case_id,
        "document_count": str(len(packet["documents"])),
        "step_count": str(packet["step_count"]),
        "material_count": str(packet["material_count"]),
        "critical_line_count": str(packet["critical_line_count"]),
        "ambiguity_count": str(packet["ambiguity_count"]),
        "parse_pass": str(parse_pass),
        "validation_pass": validation_pass,
        "errors": errors,
        "warnings": warnings,
        "stop_suite": str(bool(errors and is_infrastructure_error(errors))),
        "repair_attempts": str(repairs_used),
        "wall_clock_s": f"{time.time() - started:.1f}",
        "output_dir": str(case_dir),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Run representative protocol clerk cases.")
    parser.add_argument("--cases", default="protocol_clerk_cases.json", help="Case manifest JSON.")
    parser.add_argument("--output-dir", default="", help="Suite output directory.")
    parser.add_argument("--results", default="", help="TSV results path. Defaults inside output dir.")
    parser.add_argument("--config", default="config/example_local_model_config.json", help="Model config for --with-model.")
    parser.add_argument("--model-url", default="", help="Override model_url from config.")
    parser.add_argument("--model", default="", help="Override model id from config.")
    parser.add_argument("--request-max-tokens", type=int, default=None, help="Override max_tokens from config.")
    parser.add_argument("--with-model", action="store_true", help="Call local model and validate model output.")
    parser.add_argument("--max-steps", type=int, default=80)
    parser.add_argument("--max-materials", type=int, default=80)
    parser.add_argument("--max-flags", type=int, default=80)
    parser.add_argument("--repair-attempts", type=int, default=1, help="Validation repair attempts per case.")
    args = parser.parse_args(argv)

    base_dir = Path(__file__).resolve().parent
    cases_path = resolve_case_path(args.cases, base_dir)
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    run_root = Path(args.output_dir).expanduser().resolve() if args.output_dir else base_dir / "runs" / f"suite_{timestamp}"
    run_root.mkdir(parents=True, exist_ok=True)
    results_path = Path(args.results).expanduser().resolve() if args.results else run_root / "suite_results.tsv"

    config = load_config(resolve_case_path(args.config, base_dir)) if args.with_model else None
    if config is not None:
        if args.model_url:
            config["model_url"] = args.model_url
        if args.model:
            config["model"] = args.model
        if args.request_max_tokens is not None:
            config["max_tokens"] = args.request_max_tokens

    rows = []
    for case in cases:
        print(f"Running {case['case_id']}...", flush=True)
        row = run_case(
            case,
            base_dir=base_dir,
            run_root=run_root,
            config=config,
            with_model=args.with_model,
            max_steps=args.max_steps,
            max_materials=args.max_materials,
            max_flags=args.max_flags,
            repair_attempts=args.repair_attempts,
        )
        rows.append(row)
        if row["stop_suite"] == "True":
            print(f"Stopping suite after infrastructure error: {row['errors']}")
            break

    with results_path.open("w", newline="", encoding="utf-8") as handle:
        fieldnames = [
            "case_id",
            "document_count",
            "step_count",
            "material_count",
            "critical_line_count",
            "ambiguity_count",
            "parse_pass",
            "validation_pass",
            "errors",
            "warnings",
            "stop_suite",
            "repair_attempts",
            "wall_clock_s",
            "output_dir",
        ]
        writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter="\t")
        writer.writeheader()
        writer.writerows(rows)

    parse_passes = sum(1 for row in rows if row["parse_pass"] == "True")
    validation_values = [row["validation_pass"] for row in rows if row["validation_pass"]]
    validation_passes = sum(1 for value in validation_values if value == "True")
    print(f"Parse pass: {parse_passes}/{len(rows)}")
    if validation_values:
        print(f"Validation pass: {validation_passes}/{len(validation_values)}")
    print(results_path)
    return 0 if parse_passes == len(rows) and (not validation_values or validation_passes == len(validation_values)) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
