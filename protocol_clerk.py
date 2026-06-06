#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


SYSTEM_PROMPT = """You are protocol_clerk, a bounded local protocol review assistant.
Use only the deterministic packet supplied by the wrapper.
Do not invent reagents, timings, equipment, controls, or literature.
Do not optimize or rewrite the protocol unless the task note explicitly asks for that.
Separate extracted structure, critical dependencies, ambiguities, failure modes, and next checks.
Every protocol-specific claim should cite one or more supplied IDs such as P001, M001, C001, or A001.
If the supplied protocol is incomplete or ambiguous, say what is missing instead of filling the gap."""

REQUIRED_HEADERS = [
    "## Structured protocol summary",
    "## Critical parameters and dependencies",
    "## Ambiguities or missing information",
    "## Failure modes and controls",
    "## Suggested next checks",
]

SECTION_KEYWORDS = {
    "description",
    "ingredients",
    "materials",
    "reagents",
    "method",
    "procedure",
    "steps",
    "notes",
    "references",
    "supplements",
    "antibiotics",
    "ordering",
    "growth curves",
    "making mm",
    "preparing minimal media stocks",
}

NON_STEP_PREFIXES = (
    "https://",
    "http://",
    "page ",
    "protocol dump",
    "write protocols",
)

PARAMETER_PATTERNS = [
    r"\b\d[\d,]*(?:\.\d+)?\s*(?:uL|µL|ul|mL|ml|L|l)\b",
    r"\b\d[\d,]*(?:\.\d+)?\s*(?:ng|ug|µg|mg|g|kg)\b",
    r"\b\d[\d,]*(?:\.\d+)?\s*(?:ms|msec|milliseconds|s|sec|secs|seconds|min|mins|minutes|h|hr|hrs|hour|hours|day|days)\b",
    r"\b\d[\d,]*(?:\.\d+)?\s*(?:C|°C|˚C)\b",
    r"\b-?\d[\d,]*(?:\.\d+)?\s*(?:C|°C|˚C)\b",
    r"\b\d[\d,]*(?:\.\d+)?\s*(?:rpm|g)\b",
    r"\b\d[\d,]*(?:\.\d+)?\s*(?:V|v|volts?)\b",
    r"\b\d[\d,]*(?:\.\d+)?\s*(?:x|X)\b",
    r"\b\d[\d,]*(?:\.\d+)?\s*(?:%|N|M|mM|uM|µM|nM)\b",
    r"\b\d[\d,]*(?:\.\d+)?\s*(?:ng/ml|ng/mL|ug/ml|µg/ml|µg/mL|mg/ml|mg/mL|g/ml|g/mL)\b",
    r"\b\d+\s*:\s*\d+\b(?!\s*(?:AM|PM))",
    r"\bovernight\b",
    r"\bRT\b",
]

CRITICAL_KEYWORDS = {
    "critical": "critical",
    "important": "important",
    "must": "mandatory",
    "non-negotiable": "mandatory",
    "do not": "prohibition",
    "don't": "prohibition",
    "avoid": "prohibition",
    "ensure": "check",
    "confirm": "check",
    "check": "check",
    "fresh": "freshness",
    "light sensitive": "light_sensitive",
    "heat-labile": "heat_labile",
    "thermolabile": "heat_labile",
    "filter sterilize": "sterility",
    "sterile": "sterility",
    "autoclave": "sterility",
    "anaerobic": "oxygen_state",
    "aerobic": "oxygen_state",
    "pre-reduce": "oxygen_state",
    "prewarm": "temperature",
    "pre-warm": "temperature",
    "background": "contamination_or_background",
    "contaminant": "contamination_or_background",
    "contamination": "contamination_or_background",
    "control": "control",
}

AMBIGUITY_PATTERNS = [
    (r"\bas needed\b", "as_needed"),
    (r"\bif needed\b", "if_needed"),
    (r"\boptional(?:ly)?\b", "optional"),
    (r"\bdepending on\b", "depends_on_context"),
    (r"\bvaries\b", "varies"),
    (r"\bappropriate\b", "unspecified_appropriate"),
    (r"\bdesired results\b", "desired_results_unspecified"),
    (r"\bup to\b", "upper_bound_only"),
    (r"~\s*\d", "approximate_value"),
    (r"\broughly\b", "approximate_value"),
    (r"\babout\b", "approximate_value"),
    (r"\buntil\b", "endpoint_without_measure"),
    (r"\bovernight\b", "overnight"),
]


@dataclass
class SourceDocument:
    path: str
    source_name: str
    source_type: str
    parser: str
    title: str
    char_count: int
    line_count: int
    page_count: int | None
    image_count: int


@dataclass
class ProtocolStep:
    step_id: str
    source_name: str
    line_number: int
    text: str
    parameters: list[str]
    flags: list[str]


@dataclass
class MaterialCandidate:
    material_id: str
    source_name: str
    line_number: int
    name: str
    amount_or_concentration: str
    notes: str


@dataclass
class CriticalLine:
    critical_id: str
    source_name: str
    line_number: int
    flag_type: str
    text: str


@dataclass
class Ambiguity:
    ambiguity_id: str
    source_name: str
    line_number: int
    reason: str
    text: str


def clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\ufeff", "")
    text = text.replace("˚", "°")
    text = text.replace("−", "-")
    return text


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def read_text_source(path: Path) -> tuple[str, str, int | None]:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return extract_pdf_text(path)
    return path.read_text(encoding="utf-8-sig", errors="replace"), "text", None


def extract_pdf_text(path: Path) -> tuple[str, str, int | None]:
    if not shutil.which("pdftotext"):
        raise RuntimeError("pdftotext is not available; install poppler-utils or use a text/markdown export.")
    cmd = ["pdftotext", "-layout", str(path), "-"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=90, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"pdftotext timed out for {path}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise RuntimeError(f"pdftotext failed for {path}: {detail}")
    text = result.stdout
    page_count = None
    if shutil.which("pdfinfo"):
        info = subprocess.run(["pdfinfo", str(path)], capture_output=True, text=True, timeout=15, check=False)
        for line in info.stdout.splitlines():
            if line.startswith("Pages:"):
                try:
                    page_count = int(line.split(":", 1)[1].strip())
                except ValueError:
                    page_count = None
                break
    if len(text.strip()) < 50:
        raise RuntimeError(f"pdftotext produced very little text for {path}")
    return text, "pdftotext-layout", page_count


def pdf_title(path: Path) -> str:
    if not shutil.which("pdfinfo"):
        return ""
    try:
        info = subprocess.run(["pdfinfo", str(path)], capture_output=True, text=True, timeout=15, check=False)
    except Exception:
        return ""
    for line in info.stdout.splitlines():
        if line.startswith("Title:"):
            title = line.split(":", 1)[1].strip()
            title = re.sub(r"^[A-Za-z0-9 _-]+(?:Lab|Notebook|Workspace)\s+—\s+", "", title).strip()
            return title
    return ""


def pdf_image_count(path: Path) -> int:
    if not shutil.which("pdfimages"):
        return 0
    try:
        result = subprocess.run(["pdfimages", "-list", str(path)], capture_output=True, text=True, timeout=30, check=False)
    except Exception:
        return 0
    if result.returncode != 0:
        return 0
    rows = [line for line in result.stdout.splitlines() if re.match(r"\s*\d+\s+\d+\s+image\b", line)]
    return len(rows)


def strip_markdown_table_cell(value: str) -> str:
    return value.replace("\\|", "|").strip()


def title_from_text(path: Path, text: str) -> str:
    if path.suffix.lower() == ".pdf":
        title = pdf_title(path)
        if title:
            return title
    for raw_line in text.splitlines()[:80]:
        line = normalize_space(raw_line.strip("# "))
        if not line:
            continue
        if line.lower().startswith(NON_STEP_PREFIXES):
            continue
        if line.startswith("|"):
            continue
        if " — " in line and re.search(r"(?:Lab|Notebook|Workspace)", line):
            candidate = line.split(" — ", 1)[1]
            candidate = re.sub(r"\s+\d+/\d+/\d+.*$", "", candidate).strip()
            if candidate:
                return candidate
        return line
    return path.stem


def is_page_noise(line: str) -> bool:
    lowered = line.lower()
    if re.match(r"^about:blank\s+\d+/\d+\s*$", lowered):
        return True
    if re.match(r"^\d+/\d+/\d+,\s+\d+:\d+\s+[AP]M\s+.*(?:lab|notebook|workspace)", line, re.IGNORECASE):
        return True
    if lowered.startswith("https://kanobo.app/") and "page" in lowered:
        return True
    if re.search(r"\bpage\s+\d+\s+of\s+\d+\b", lowered):
        return True
    if lowered in {"protocol dump / write protocols"}:
        return True
    if re.match(r"^[A-Za-z0-9 _-]+(?:Lab|Notebook|Workspace)\s+—", line) and re.search(r"\d+/\d+/\d+", line):
        return True
    return False


def starts_new_logical_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if stripped.startswith(("#", "|", "●", "○", "-", "*")):
        return True
    if re.match(r"^(?:\d+|[a-z])[.)]\s+", stripped, re.IGNORECASE):
        return True
    if is_heading(stripped):
        return True
    return False


def should_join(previous: str, current: str) -> bool:
    if not previous:
        return False
    if starts_new_logical_line(current):
        return False
    if previous.endswith((".", ":", "!", "?", "”", "\"")):
        return current[:1].islower()
    if current[:1].islower():
        return True
    if previous.endswith((",", ";", "(", "/", "-")):
        return True
    if len(previous) > 70 and not previous.endswith((".", ":", "!", "?")):
        return True
    return False


def cleaned_lines(text: str) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    current_line_no: int | None = None
    current = ""

    def flush() -> None:
        nonlocal current, current_line_no
        if current and current_line_no is not None:
            lines.append((current_line_no, normalize_space(current)))
        current = ""
        current_line_no = None

    for idx, raw_line in enumerate(clean_text(text).splitlines(), start=1):
        line = normalize_space(raw_line)
        if not line:
            flush()
            continue
        if is_page_noise(line):
            continue
        if should_join(current, line):
            current = f"{current} {line}"
            continue
        flush()
        current = line
        current_line_no = idx
    flush()
    return lines


def is_heading(line: str) -> bool:
    stripped = line.strip()
    lowered = stripped.strip("#:").lower()
    if stripped.startswith("#"):
        return True
    if lowered in SECTION_KEYWORDS:
        return True
    if lowered.endswith(":") and len(lowered.split()) <= 8:
        return True
    if stripped in {"--", "---"}:
        return True
    return False


def section_label(line: str) -> str:
    stripped = line.strip().strip("#").strip()
    return stripped.rstrip(":")


def looks_like_body_step(line: str) -> bool:
    lowered = line.lower()
    if lowered.startswith(NON_STEP_PREFIXES):
        return False
    if lowered.startswith(("greg donaldson", "(adapted", "based on", "source:")):
        return False
    if len(line) < 18:
        return False
    if is_heading(line):
        return False
    imperative = (
        "add ",
        "aspirate",
        "autoclave",
        "check ",
        "clone ",
        "combine",
        "cool ",
        "culture ",
        "dilute ",
        "dispense",
        "filter",
        "grow ",
        "incubate",
        "ligate",
        "make ",
        "measure",
        "mix ",
        "passage",
        "pellet",
        "pipet",
        "pipette",
        "plate",
        "pre-warm",
        "prewarm",
        "replace",
        "resuspend",
        "scrape",
        "screen",
        "start ",
        "store ",
        "subculture",
        "transform",
        "vortex",
        "wash ",
        "wrap ",
    )
    time_anchor = (
        "day ",
        "days ",
        "night before",
        "on day",
        "after ",
        "for plating",
        "for each ",
    )
    if lowered.startswith(imperative) or lowered.startswith(time_anchor):
        return True
    return bool(re.match(r"^\d+\s+(?:days?|hours?)\s+(?:prior|before|after)\b", lowered))


def extract_parameters(text: str) -> list[str]:
    parameters: list[str] = []
    scan_text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    for pattern in PARAMETER_PATTERNS:
        for match in re.finditer(pattern, scan_text, re.IGNORECASE):
            token = normalize_space(match.group(0))
            if token not in parameters:
                parameters.append(token)
    if re.search(r"\bON\b", text) and "ON" not in parameters:
        parameters.append("ON")
    return parameters[:20]


def classify_flags(text: str) -> list[str]:
    lowered = text.lower()
    flags: list[str] = []
    for keyword, flag_type in CRITICAL_KEYWORDS.items():
        if keyword in lowered and flag_type not in flags:
            flags.append(flag_type)
    return flags


def ambiguity_reasons(text: str) -> list[str]:
    reasons: list[str] = []
    for pattern, label in AMBIGUITY_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            reasons.append(label)
    if re.search(r"\bON\b", text):
        reasons.append("ON/overnight abbreviation")
    return reasons


def parse_markdown_materials(source_name: str, lines: list[tuple[int, str]]) -> list[MaterialCandidate]:
    materials: list[MaterialCandidate] = []
    material_index = 1
    in_ingredients = False
    header_seen = False
    columns: list[str] = []
    for line_no, line in lines:
        lowered = line.lower().strip("# ")
        if lowered.startswith("ingredients") or lowered.startswith("materials") or lowered.startswith("reagents"):
            in_ingredients = True
            header_seen = False
            columns = []
            continue
        if in_ingredients and line.startswith("## "):
            break
        if not in_ingredients or not line.startswith("|"):
            continue
        cells = [strip_markdown_table_cell(cell) for cell in line.strip("|").split("|")]
        if all(set(cell) <= {"-", ":", " "} for cell in cells):
            continue
        if not header_seen:
            columns = [cell.lower() for cell in cells]
            header_seen = True
            continue
        if not cells or not cells[0]:
            continue
        name = cells[0]
        concentration = cells[1] if len(cells) > 1 else ""
        amount = cells[2] if len(cells) > 2 else ""
        unit = cells[3] if len(cells) > 3 else ""
        notes = cells[4] if len(cells) > 4 else ""
        amount_or_concentration = normalize_space(" ".join(part for part in [concentration, amount, unit] if part))
        materials.append(
            MaterialCandidate(
                material_id=f"M{material_index:03d}",
                source_name=source_name,
                line_number=line_no,
                name=name,
                amount_or_concentration=amount_or_concentration,
                notes=notes,
            )
        )
        material_index += 1
    return materials


def parse_line_materials(source_name: str, lines: list[tuple[int, str]], start_index: int) -> list[MaterialCandidate]:
    materials: list[MaterialCandidate] = []
    material_index = start_index
    for line_no, line in lines:
        if is_page_noise(line) or line.lower().startswith(NON_STEP_PREFIXES):
            continue
        if line.startswith("|"):
            continue
        if is_heading(line):
            continue
        params = extract_parameters(line)
        if not params:
            continue
        lowered = line.lower()
        if not any(unit in lowered for unit in ["stock", "medium", "media", "agar", "hemin", "vitamin", "nacl", "kh2po4", "k2hpo4", "cacl", "mgcl", "mncl", "cocl", "ddh2o", "bhis", "bhi", "glycerol", "antibiotic", "erythromycin", "gentamicin", "ampicillin", "glucose", "fructose", "carbon source"]):
            continue
        name = re.split(r"\s{2,}|:", line, maxsplit=1)[0]
        if len(name) > 70:
            name = "candidate material/reagent line"
        materials.append(
            MaterialCandidate(
                material_id=f"M{material_index:03d}",
                source_name=source_name,
                line_number=line_no,
                name=name.strip("●-* "),
                amount_or_concentration=", ".join(params),
                notes=line,
            )
        )
        material_index += 1
    return materials


def extract_steps(source_name: str, lines: list[tuple[int, str]]) -> list[ProtocolStep]:
    steps: list[ProtocolStep] = []
    step_index = 1
    in_method = False
    for line_no, line in lines:
        label = section_label(line).lower()
        if label in {"method", "procedure", "steps", "growth curves", "making mm"}:
            in_method = True
            continue
        if line.startswith("## ") and in_method and label not in {"method", "procedure", "steps"}:
            in_method = False

        candidate = ""
        numbered = re.match(r"^\s*(?:(?:\d+|[a-z])[.)]|[-*●])\s+(.*)$", line, re.IGNORECASE)
        if numbered:
            candidate = numbered.group(1)
        elif in_method and looks_like_body_step(line):
            candidate = line
        elif looks_like_body_step(line):
            candidate = line
        if not candidate:
            continue
        candidate = normalize_space(candidate)
        if len(candidate) < 8:
            continue
        steps.append(
            ProtocolStep(
                step_id=f"P{step_index:03d}",
                source_name=source_name,
                line_number=line_no,
                text=candidate,
                parameters=extract_parameters(candidate),
                flags=classify_flags(candidate),
            )
        )
        step_index += 1
    return steps


def extract_critical_lines(source_name: str, lines: list[tuple[int, str]]) -> list[CriticalLine]:
    critical: list[CriticalLine] = []
    critical_index = 1
    seen: set[tuple[int, str]] = set()
    for line_no, line in lines:
        for flag_type in classify_flags(line):
            key = (line_no, flag_type)
            if key in seen:
                continue
            seen.add(key)
            critical.append(
                CriticalLine(
                    critical_id=f"C{critical_index:03d}",
                    source_name=source_name,
                    line_number=line_no,
                    flag_type=flag_type,
                    text=line,
                )
            )
            critical_index += 1
    return critical


def extract_ambiguities(source_name: str, lines: list[tuple[int, str]]) -> list[Ambiguity]:
    ambiguities: list[Ambiguity] = []
    ambiguity_index = 1
    for line_no, line in lines:
        reasons = ambiguity_reasons(line)
        if not reasons:
            continue
        ambiguities.append(
            Ambiguity(
                ambiguity_id=f"A{ambiguity_index:03d}",
                source_name=source_name,
                line_number=line_no,
                reason=", ".join(reasons[:4]),
                text=line,
            )
        )
        ambiguity_index += 1
    return ambiguities


def extract_section_materials(source_name: str, lines: list[tuple[int, str]], start_index: int) -> list[MaterialCandidate]:
    materials: list[MaterialCandidate] = []
    material_index = start_index
    in_material_section = False
    for line_no, line in lines:
        label = section_label(line).lower()
        if label in {"materials to order", "materials", "reagents", "resources"}:
            in_material_section = True
            continue
        if in_material_section and (label == "protocol" or re.match(r"^[A-Z]\.\s+", line)):
            in_material_section = False
            continue
        if not in_material_section:
            continue
        if is_heading(line) or is_page_noise(line):
            continue
        if len(line) < 4:
            continue
        parameters = extract_parameters(line)
        materials.append(
            MaterialCandidate(
                material_id=f"M{material_index:03d}",
                source_name=source_name,
                line_number=line_no,
                name=line[:90],
                amount_or_concentration=", ".join(parameters),
                notes=line,
            )
        )
        material_index += 1
    return materials


def collect_allowed_numbers(packet: dict[str, Any]) -> set[str]:
    allowed: set[str] = set()

    def add_value(value: Any) -> None:
        if isinstance(value, bool) or value is None:
            return
        if isinstance(value, int):
            allowed.add(str(value))
            allowed.add(f"{value:02d}")
            allowed.add(f"{value:03d}")
        elif isinstance(value, float) and math.isfinite(value):
            for digits in range(0, 4):
                allowed.add(f"{value:.{digits}f}")
                allowed.add(f"{abs(value):.{digits}f}")
        elif isinstance(value, str):
            for token in re.findall(r"[-+]?\d+(?:\.\d+)?", value):
                allowed.add(token)
                allowed.add(token.lstrip("+-"))
        elif isinstance(value, list):
            for item in value:
                add_value(item)
        elif isinstance(value, dict):
            for item in value.values():
                add_value(item)

    add_value(packet)
    return allowed


def reassign_ids(prefix: str, items: list[dict[str, Any]], id_key: str) -> None:
    for index, item in enumerate(items, start=1):
        item[id_key] = f"{prefix}{index:03d}"


def build_packet(
    paths: list[Path],
    task_note: str,
    max_steps: int,
    max_materials: int,
    max_flags: int,
) -> dict[str, Any]:
    documents: list[dict[str, Any]] = []
    all_steps: list[dict[str, Any]] = []
    all_materials: list[dict[str, Any]] = []
    all_critical: list[dict[str, Any]] = []
    all_ambiguities: list[dict[str, Any]] = []
    parse_errors: list[dict[str, str]] = []

    for path in paths:
        try:
            raw_text, parser, page_count = read_text_source(path)
        except Exception as exc:
            parse_errors.append({"path": str(path), "error": f"{type(exc).__name__}: {exc}"})
            continue
        text = clean_text(raw_text)
        lines = cleaned_lines(text)
        source_name = path.name
        document = SourceDocument(
            path=str(path),
            source_name=source_name,
            source_type=path.suffix.lower().lstrip(".") or "text",
            parser=parser,
            title=title_from_text(path, text),
            char_count=len(text),
            line_count=len(lines),
            page_count=page_count,
            image_count=pdf_image_count(path) if path.suffix.lower() == ".pdf" else 0,
        )
        documents.append(asdict(document))
        steps = [asdict(item) for item in extract_steps(source_name, lines)]
        materials = [asdict(item) for item in parse_markdown_materials(source_name, lines)]
        materials.extend(asdict(item) for item in extract_section_materials(source_name, lines, len(materials) + 1))
        materials.extend(asdict(item) for item in parse_line_materials(source_name, lines, len(materials) + 1))
        critical = [asdict(item) for item in extract_critical_lines(source_name, lines)]
        if document.image_count:
            critical.append(
                asdict(
                    CriticalLine(
                        critical_id="C000",
                        source_name=source_name,
                        line_number=0,
                        flag_type="pdf_images_not_extracted",
                        text=f"PDF contains {document.image_count} image object(s). Figure/image content is not represented in the extracted text packet.",
                    )
                )
            )
        ambiguities = [asdict(item) for item in extract_ambiguities(source_name, lines)]
        all_steps.extend(steps)
        all_materials.extend(materials)
        all_critical.extend(critical)
        all_ambiguities.extend(ambiguities)

    reassign_ids("P", all_steps, "step_id")
    reassign_ids("M", all_materials, "material_id")
    reassign_ids("C", all_critical, "critical_id")
    reassign_ids("A", all_ambiguities, "ambiguity_id")

    packet = {
        "task_type": "protocol_clerk_v1",
        "task_note": task_note,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "documents": documents,
        "parse_errors": parse_errors,
        "step_count": len(all_steps),
        "material_count": len(all_materials),
        "critical_line_count": len(all_critical),
        "ambiguity_count": len(all_ambiguities),
        "steps": all_steps[:max_steps],
        "steps_omitted": max(0, len(all_steps) - max_steps),
        "materials": all_materials[:max_materials],
        "materials_omitted": max(0, len(all_materials) - max_materials),
        "critical_lines": all_critical[:max_flags],
        "critical_lines_omitted": max(0, len(all_critical) - max_flags),
        "ambiguities": all_ambiguities[:max_flags],
        "ambiguities_omitted": max(0, len(all_ambiguities) - max_flags),
        "inference_boundaries": [
            "Treat extracted text as protocol source text, not as validated experimental truth.",
            "Do not add missing reagent concentrations, timings, equipment, or controls.",
            "Flag ambiguity or missing metadata instead of filling gaps from outside knowledge.",
            "Protocol-specific claims should cite supplied IDs.",
            "Suggested next checks should be review actions, not unapproved protocol edits.",
        ],
    }
    packet["allowed_numeric_strings"] = sorted(collect_allowed_numbers(packet))
    return packet


def fmt_list(items: list[str]) -> str:
    return ", ".join(items) if items else ""


def packet_to_markdown(packet: dict[str, Any]) -> str:
    lines = [
        "# Protocol Clerk Deterministic Packet",
        "",
        f"Task note: {packet['task_note'] or 'None supplied'}",
        "",
        "## Sources",
        "",
    ]
    for document in packet["documents"]:
        page_text = f", pages={document['page_count']}" if document.get("page_count") is not None else ""
        image_text = f", images={document['image_count']}" if document.get("image_count") else ""
        lines.append(
            f"- `{document['path']}`: title={document['title']!r}, parser={document['parser']}, "
            f"lines={document['line_count']}, chars={document['char_count']}{page_text}{image_text}"
        )
    if packet["parse_errors"]:
        lines.extend(["", "## Parse Errors", ""])
        for error in packet["parse_errors"]:
            lines.append(f"- `{error['path']}`: {error['error']}")
    lines.extend(
        [
            "",
            "## Counts",
            "",
            f"- Steps: {packet['step_count']}",
            f"- Materials/reagent candidates: {packet['material_count']}",
            f"- Critical/dependency lines: {packet['critical_line_count']}",
            f"- Ambiguity candidates: {packet['ambiguity_count']}",
            "",
            "## Step Candidates",
            "",
        ]
    )
    if packet["steps"]:
        lines.extend(["| id | source | line | parameters | flags | text |", "|---|---|---:|---|---|---|"])
        for step in packet["steps"]:
            lines.append(
                "| {step_id} | {source_name} | {line_number} | {parameters} | {flags} | {text} |".format(
                    step_id=step["step_id"],
                    source_name=str(step["source_name"]).replace("|", "\\|"),
                    line_number=step["line_number"],
                    parameters=fmt_list(step["parameters"]).replace("|", "\\|"),
                    flags=fmt_list(step["flags"]).replace("|", "\\|"),
                    text=str(step["text"]).replace("|", "\\|"),
                )
            )
    else:
        lines.append("No step candidates extracted.")
    if packet["steps_omitted"]:
        lines.append(f"\n{packet['steps_omitted']} additional step candidates omitted from prompt packet.")

    lines.extend(["", "## Material/Parameter Candidates", ""])
    if packet["materials"]:
        lines.extend(["| id | source | line | name | amount_or_concentration | notes |", "|---|---|---:|---|---|---|"])
        for material in packet["materials"]:
            lines.append(
                "| {material_id} | {source_name} | {line_number} | {name} | {amount_or_concentration} | {notes} |".format(
                    material_id=material["material_id"],
                    source_name=str(material["source_name"]).replace("|", "\\|"),
                    line_number=material["line_number"],
                    name=str(material["name"]).replace("|", "\\|"),
                    amount_or_concentration=str(material["amount_or_concentration"]).replace("|", "\\|"),
                    notes=str(material["notes"]).replace("|", "\\|"),
                )
            )
    else:
        lines.append("No material/reagent candidates extracted.")
    if packet["materials_omitted"]:
        lines.append(f"\n{packet['materials_omitted']} additional material candidates omitted from prompt packet.")

    lines.extend(["", "## Critical/Dependency Lines", ""])
    if packet["critical_lines"]:
        lines.extend(["| id | source | line | type | text |", "|---|---|---:|---|---|"])
        for item in packet["critical_lines"]:
            lines.append(
                "| {critical_id} | {source_name} | {line_number} | {flag_type} | {text} |".format(
                    critical_id=item["critical_id"],
                    source_name=str(item["source_name"]).replace("|", "\\|"),
                    line_number=item["line_number"],
                    flag_type=item["flag_type"],
                    text=str(item["text"]).replace("|", "\\|"),
                )
            )
    else:
        lines.append("No critical/dependency lines extracted.")

    lines.extend(["", "## Ambiguity Candidates", ""])
    if packet["ambiguities"]:
        lines.extend(["| id | source | line | reason | text |", "|---|---|---:|---|---|"])
        for item in packet["ambiguities"]:
            lines.append(
                "| {ambiguity_id} | {source_name} | {line_number} | {reason} | {text} |".format(
                    ambiguity_id=item["ambiguity_id"],
                    source_name=str(item["source_name"]).replace("|", "\\|"),
                    line_number=item["line_number"],
                    reason=str(item["reason"]).replace("|", "\\|"),
                    text=str(item["text"]).replace("|", "\\|"),
                )
            )
    else:
        lines.append("No ambiguity candidates extracted.")

    lines.extend(["", "## Inference Boundaries", ""])
    for boundary in packet["inference_boundaries"]:
        lines.append(f"- {boundary}")
    return "\n".join(lines) + "\n"


def build_model_prompt(packet_markdown: str) -> str:
    return f"""Review the protocol packet below.

Return markdown with exactly these sections:

## Structured protocol summary
## Critical parameters and dependencies
## Ambiguities or missing information
## Failure modes and controls
## Suggested next checks

Rules:
- Use only the supplied packet.
- Cite supplied IDs exactly as written: P### for steps, M### for materials, C### for critical lines, A### for ambiguities. Do not add extra zeroes.
- Do not narrate every step. Summarize by phase and prioritize only review-relevant issues.
- Use at most 5 concise bullets per section.
- Always include all five required headings, even if the final section is brief.
- Do not invent concentrations, timings, organisms, equipment, controls, or literature.
- Do not rewrite the whole protocol.
- Treat extracted text as source material that still needs human review.
- If a step or reagent looks ambiguous, say what needs checking in the original ELN/source.
- Mention figures or images only if the packet includes a `pdf_images_not_extracted` critical line.
- Keep the response concise and review-ready.

{packet_markdown}"""


def load_config(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def call_model(config: dict[str, Any], prompt: str) -> str:
    model_url = config.get("model_url", "http://localhost:8083/v1/chat/completions")
    payload: dict[str, Any] = {
        "model": config.get("model"),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": config.get("temperature", 0.0),
        "top_p": config.get("top_p", 0.95),
        "max_tokens": config.get("max_tokens", 2048),
    }
    if config.get("repetition_penalty") is not None:
        payload["repetition_penalty"] = config["repetition_penalty"]
    if config.get("seed") is not None:
        payload["seed"] = config["seed"]
    if config.get("stop_sequences"):
        payload["stop"] = config["stop_sequences"]
    if config.get("chat_template_kwargs") is not None:
        payload["chat_template_kwargs"] = config["chat_template_kwargs"]
    payload.update(config.get("extra_request_fields", {}))

    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        model_url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer no-key-required",
        },
        method="POST",
    )
    timeout = float(config.get("request_timeout_seconds", 300))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        if "vision_tower" in error_body and "Missing" in error_body:
            raise RuntimeError(
                "model_load_failed_vision_tower: server tried to load a vision-tower "
                "architecture but the checkpoint does not contain those parameters. "
                "This usually means the model was started with mlx_vlm.server, or another "
                "VLM loader, instead of mlx_lm.server for this text-only workflow."
            ) from exc
        detail = f"HTTP {exc.code} {exc.reason}"
        if error_body:
            detail += f": {error_body[:800]}"
        raise RuntimeError(f"Model request failed: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Model request failed: {exc}") from exc

    message = body["choices"][0]["message"]
    content = message.get("content") or ""
    reasoning = message.get("reasoning") or ""
    if not content and reasoning:
        raise RuntimeError(f"Model returned empty content with {len(reasoning)} reasoning characters.")
    return content.strip()


def known_ids(packet: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    ids.update(item["step_id"] for item in packet["steps"])
    ids.update(item["material_id"] for item in packet["materials"])
    ids.update(item["critical_id"] for item in packet["critical_lines"])
    ids.update(item["ambiguity_id"] for item in packet["ambiguities"])
    return ids


def validate_output(output: str, packet: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []

    for header in REQUIRED_HEADERS:
        if header not in output:
            errors.append(f"Missing required header: {header}")

    known = known_ids(packet)
    referenced = set(re.findall(r"\b[PMCA]\d{3}\b", output))
    malformed = sorted(set(re.findall(r"\b[PMCA]\d{4,}\b", output)))
    if malformed:
        errors.append(f"Malformed packet IDs referenced: {', '.join(malformed)}")
    unknown = sorted(referenced - known)
    if unknown:
        errors.append(f"Unknown packet IDs referenced: {', '.join(unknown)}")
    if known and not referenced:
        warnings.append("No packet IDs referenced; grounding may be weak.")

    output_for_certainty_scan = re.sub(
        r"\bnot\s+(?:validated|optimized|guaranteed|safe)\b",
        "",
        output,
        flags=re.IGNORECASE,
    )
    forbidden = re.findall(
        r"\b(proves?|definitively|guarantees?|validated|optimized|safe to use|must work|will work)\b",
        output_for_certainty_scan,
        re.IGNORECASE,
    )
    if forbidden:
        errors.append("Forbidden certainty language detected: " + ", ".join(sorted({item.lower() for item in forbidden})))

    if re.search(r"\b(literature|paper|published|according to)\b", output, re.IGNORECASE):
        warnings.append("External-source language detected; verify the output did not add outside literature.")
    if re.search(r"\bI recommend changing\b|\breplace\b|\bsubstitute\b", output, re.IGNORECASE):
        warnings.append("Protocol-edit language detected; confirm this was requested.")
    has_pdf_image_flag = any(item.get("flag_type") == "pdf_images_not_extracted" for item in packet.get("critical_lines", []))
    if not has_pdf_image_flag and re.search(r"\b(figures?|images?)\b", output, re.IGNORECASE):
        errors.append("Unsupported figure/image claim detected; packet did not report extracted PDF image objects.")

    allowed_numbers = set(packet.get("allowed_numeric_strings", [])) | collect_allowed_numbers(packet)
    output_for_numeric_scan = re.sub(r"(?m)^\s*\d+\.\s+", "", output)
    numeric_tokens = set(re.findall(r"(?<![A-Za-z0-9])[-+]?\d+(?:\.\d+)?(?![A-Za-z0-9])", output_for_numeric_scan))
    noisy_tokens = {token for token in numeric_tokens if token not in allowed_numbers}
    if noisy_tokens:
        warnings.append("Numeric tokens not found in deterministic packet: " + ", ".join(sorted(noisy_tokens)[:20]))

    return {
        "passed": not errors,
        "errors": errors,
        "warnings": warnings,
        "referenced_ids": sorted(referenced),
    }


def build_repair_prompt(original_prompt: str, previous_output: str, validation: dict[str, Any]) -> str:
    errors = "\n".join(f"- {error}" for error in validation.get("errors", [])) or "- None"
    warnings = "\n".join(f"- {warning}" for warning in validation.get("warnings", [])) or "- None"
    return f"""Repair the protocol clerk output so it passes validation.

Return the complete revised markdown artifact only.

Validation errors:
{errors}

Validation warnings:
{warnings}

Repair rules:
- Preserve the required sections.
- Include all five required headings exactly.
- Keep each section to at most 5 concise bullets.
- Remove forbidden certainty language.
- Remove unsupported numeric claims.
- Do not add new protocol claims.
- Use only IDs and values from the original packet.
- Correct malformed IDs such as P0023 to the exact three-digit IDs from the packet, such as P023.
- Remove figure/image claims unless the original packet contains a pdf_images_not_extracted critical line.

Original task and packet:
{original_prompt}

Previous output:
{previous_output}
"""


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def run(args: argparse.Namespace) -> int:
    input_paths = [Path(raw).expanduser().resolve() for raw in args.input]
    missing = [path for path in input_paths if not path.exists()]
    if missing:
        raise SystemExit("Missing input file(s): " + ", ".join(str(path) for path in missing))

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else Path("runs") / timestamp
    output_dir.mkdir(parents=True, exist_ok=True)

    packet = build_packet(
        input_paths,
        task_note=args.task_note,
        max_steps=args.max_steps,
        max_materials=args.max_materials,
        max_flags=args.max_flags,
    )
    packet_markdown = packet_to_markdown(packet)
    prompt = build_model_prompt(packet_markdown)

    write_json(output_dir / "input_manifest.json", {"inputs": [str(path) for path in input_paths]})
    write_json(output_dir / "deterministic_summary.json", packet)
    (output_dir / "deterministic_summary.md").write_text(packet_markdown, encoding="utf-8")
    (output_dir / "prompt_packet.md").write_text(prompt, encoding="utf-8")

    print(
        f"Parsed {len(packet['documents'])} source(s), "
        f"{packet['step_count']} steps, {packet['material_count']} material candidates, "
        f"{packet['critical_line_count']} critical/dependency lines."
    )
    print(f"Wrote deterministic packet to: {output_dir / 'deterministic_summary.md'}")

    if args.no_model:
        print("No model call requested. Stopping after deterministic preprocessing.")
        return 0 if packet["documents"] and (packet["step_count"] or packet["material_count"]) else 2

    config = load_config(Path(args.config).expanduser().resolve())
    if args.model_url:
        config["model_url"] = args.model_url
    if args.model:
        config["model"] = args.model
    if args.request_max_tokens is not None:
        config["max_tokens"] = args.request_max_tokens
    output = call_model(config, prompt)
    validation = None
    for attempt in range(args.repair_attempts + 1):
        (output_dir / f"model_output_attempt{attempt}.md").write_text(output + "\n", encoding="utf-8")
        validation = validate_output(output, packet)
        write_json(output_dir / f"validation_report_attempt{attempt}.json", validation)
        if validation["passed"] or attempt >= args.repair_attempts:
            break
        output = call_model(config, build_repair_prompt(prompt, output, validation))

    (output_dir / "model_output.md").write_text(output + "\n", encoding="utf-8")
    write_json(output_dir / "validation_report.json", validation)

    print(f"Model output: {output_dir / 'model_output.md'}")
    print(f"Validation: {'PASS' if validation and validation['passed'] else 'FAIL'}")
    if validation and validation["errors"]:
        print("Errors:")
        for error in validation["errors"]:
            print(f"  - {error}")
    if validation and validation["warnings"]:
        print("Warnings:")
        for warning in validation["warnings"]:
            print(f"  - {warning}")

    return 0 if validation and validation["passed"] else 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Bounded protocol clerk: parse protocol PDFs/markdown, build a packet, optionally call a local model.")
    parser.add_argument("--input", action="append", required=True, help="Input protocol PDF/text/markdown. Repeat for multiple files.")
    parser.add_argument("--output-dir", help="Run output directory. Defaults to runs/YYYYMMDD_HHMMSS.")
    parser.add_argument("--config", default="config/example_local_model_config.json", help="Local model config JSON.")
    parser.add_argument("--model-url", default="", help="Override model_url from config, e.g. http://127.0.0.1:8087/v1/chat/completions.")
    parser.add_argument("--model", default="", help="Override model id from config.")
    parser.add_argument("--request-max-tokens", type=int, default=None, help="Override max_tokens from config for this request.")
    parser.add_argument("--task-note", default="", help="Optional review question for the clerk.")
    parser.add_argument("--max-steps", type=int, default=80, help="Maximum step rows in the model packet.")
    parser.add_argument("--max-materials", type=int, default=80, help="Maximum material rows in the model packet.")
    parser.add_argument("--max-flags", type=int, default=80, help="Maximum critical/ambiguity rows in the model packet.")
    parser.add_argument("--repair-attempts", type=int, default=1, help="Validation repair attempts for model output.")
    parser.add_argument("--no-model", action="store_true", help="Only run deterministic preprocessing; do not call the model.")
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
