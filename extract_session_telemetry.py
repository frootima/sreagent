from __future__ import annotations

import argparse
import json
from pathlib import Path


SECTION_MARKERS = (
    ("cpu", "cpu:\n", "Memory:"),
    ("memory", "Memory:", "Rtt:"),
    ("rtt", "Rtt:", "Pending_bytes:"),
    ("availability", "Pending_bytes:", " let me first work"),
)


def find_telemetry_message(session_path: Path) -> str:
    for line in session_path.open(encoding="utf-8"):
        if "lgcj2nmq7235" not in line or "Pending_bytes:" not in line:
            continue
        record = json.loads(line)
        payload = record.get("payload", {})
        if record.get("type") != "response_item" or payload.get("role") != "user":
            continue
        for content in payload.get("content", []):
            text = content.get("text", "")
            if all(marker in text for marker in ("cpu:\n", "Memory:", "Rtt:", "Pending_bytes:")):
                return text
    raise ValueError(f"Could not find the telemetry message in {session_path}")


def extract_sections(text: str) -> dict[str, str]:
    sections: dict[str, str] = {}
    for metric, start_marker, end_marker in SECTION_MARKERS:
        start = text.index(start_marker) + len(start_marker)
        end = text.index(end_marker, start)
        section = text[start:end].strip()
        if "dimension-1" not in section or "2026-06-16T09:00:00" not in section:
            raise ValueError(f"Extracted {metric} section does not look like Dynatrace telemetry")
        sections[metric] = section + "\n"
    return sections


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract telemetry from a local Codex session log")
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=Path("data/raw"))
    args = parser.parse_args()

    sections = extract_sections(find_telemetry_message(args.session))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for metric, section in sections.items():
        (args.output_dir / f"{metric}.txt").write_text(section, encoding="utf-8")
        print(f"extracted {metric}: {len(section):,} characters")


if __name__ == "__main__":
    main()

