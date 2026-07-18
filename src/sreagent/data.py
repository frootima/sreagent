from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

import pandas as pd


METRIC_FILES = {
    "cpu": ("cpu.csv", "cpu.txt", "cpu.tsv"),
    "memory": ("memory.csv", "memory.txt", "memory.tsv"),
    "rtt": ("rtt.csv", "rtt.txt", "rtt.tsv"),
    "pending_bytes": ("pending_bytes.csv", "pending_bytes.txt", "pending_bytes.tsv"),
    "throughput": ("throughput.csv", "throughput.txt", "throughput.tsv"),
    "availability": ("availability.csv", "availability.txt", "availability.tsv"),
}

_TS = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z"
_NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_TOKEN = r"[^\s]+"
_RAW_ROW = re.compile(
    rf"(?P<dimension>{_TOKEN})\s+"
    rf"(?P<series>{_TOKEN})\s+"
    rf"(?:(?P<unit>percent|bytes?|byte|count|ms|us|ns|second|seconds|per_second)\s+)?"
    rf"(?P<start>{_TS})\s+"
    rf"(?P<end>{_TS})\s+"
    rf"(?P<value>{_NUM})",
    re.IGNORECASE,
)


def _standardize_frame(frame: pd.DataFrame) -> pd.DataFrame | None:
    normalized = {str(column).strip().lower(): column for column in frame.columns}
    aliases = {
        "dimension": ("dimension-1", "dimension", "host"),
        "series": ("series",),
        "unit": ("unit",),
        "start": ("start", "timestamp", "time"),
        "end": ("end",),
        "value": ("value", "avg", "measurement"),
    }
    selected: dict[str, object] = {}
    for target, candidates in aliases.items():
        for candidate in candidates:
            if candidate in normalized:
                selected[target] = normalized[candidate]
                break

    if not {"start", "value"}.issubset(selected):
        return None

    output = pd.DataFrame()
    output["dimension"] = (
        frame[selected["dimension"]].astype(str)
        if "dimension" in selected
        else "global"
    )
    output["series"] = (
        frame[selected["series"]].astype(str)
        if "series" in selected
        else output["dimension"]
    )
    output["unit"] = (
        frame[selected["unit"]].astype(str)
        if "unit" in selected
        else ""
    )
    output["start"] = frame[selected["start"]]
    output["end"] = (
        frame[selected["end"]]
        if "end" in selected
        else frame[selected["start"]]
    )
    output["value"] = frame[selected["value"]]
    return output


def _parse_delimited(path: Path) -> pd.DataFrame | None:
    for separator in (None, "\t", ","):
        try:
            frame = pd.read_csv(path, sep=separator, engine="python")
        except (pd.errors.ParserError, UnicodeDecodeError, ValueError):
            continue
        standardized = _standardize_frame(frame)
        if standardized is not None and not standardized.empty:
            return standardized
    return None


def _parse_concatenated_text(path: Path) -> pd.DataFrame:
    text = path.read_text(encoding="utf-8", errors="replace")
    records = [match.groupdict() for match in _RAW_ROW.finditer(text)]
    if not records:
        raise ValueError(
            f"Could not parse telemetry rows from {path}. Expected Dynatrace columns "
            "dimension-1, series, unit, start, end, value."
        )
    return pd.DataFrame.from_records(records)


def read_export(path: str | Path, requested_metric: str) -> tuple[str, pd.DataFrame]:
    path = Path(path)
    frame = _parse_delimited(path)
    if frame is None:
        frame = _parse_concatenated_text(path)

    frame["timestamp"] = pd.to_datetime(frame["start"], utc=True, errors="coerce")
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
    frame["dimension"] = frame["dimension"].astype(str).str.strip()
    frame["series"] = frame["series"].astype(str).str.strip()
    # Dynatrace text copied from a browser can concatenate the header's final
    # "value" token directly onto the first dimension value.
    glued_header = frame["dimension"] == ("value" + frame["series"])
    frame.loc[glued_header, "dimension"] = frame.loc[glued_header, "series"]
    frame = frame.dropna(subset=["timestamp", "value"])

    is_availability = frame["series"].str.contains("availability", case=False).all()
    actual_metric = "availability" if is_availability else requested_metric
    if actual_metric == "availability":
        frame["host"] = "__global__"
    else:
        frame["host"] = frame["dimension"]

    frame = (
        frame.groupby(["timestamp", "host"], as_index=False, observed=True)["value"]
        .mean()
        .sort_values(["host", "timestamp"])
    )
    if frame.empty:
        raise ValueError(f"No valid rows remained after parsing {path}")
    return actual_metric, frame


def _first_existing(directory: Path, names: Iterable[str]) -> Path | None:
    for name in names:
        candidate = directory / name
        if candidate.exists():
            return candidate
    return None


def load_exports(directory: str | Path) -> dict[str, pd.DataFrame]:
    directory = Path(directory)
    if not directory.exists():
        raise FileNotFoundError(f"Telemetry directory does not exist: {directory}")

    exports: dict[str, pd.DataFrame] = {}
    for requested_metric, names in METRIC_FILES.items():
        path = _first_existing(directory, names)
        if path is None:
            continue
        actual_metric, frame = read_export(path, requested_metric)
        if actual_metric in exports:
            raise ValueError(
                f"Multiple files resolved to metric '{actual_metric}'. "
                "Remove the duplicate or rename the files."
            )
        exports[actual_metric] = frame

    host_metrics = [name for name in exports if name != "availability"]
    if len(host_metrics) < 2:
        raise ValueError(
            "At least two host-level metric exports are required. "
            f"Found: {host_metrics or 'none'}"
        )
    return exports


def build_host_minute_table(exports: dict[str, pd.DataFrame]) -> pd.DataFrame:
    host_metrics = {name: frame for name, frame in exports.items() if name != "availability"}
    table: pd.DataFrame | None = None
    for metric, frame in host_metrics.items():
        current = frame[["timestamp", "host", "value"]].rename(columns={"value": metric})
        table = current if table is None else table.merge(
            current,
            on=["timestamp", "host"],
            how="outer",
            validate="one_to_one",
        )

    if table is None:
        raise ValueError("No host-level telemetry was loaded")

    availability = exports.get("availability")
    if availability is not None:
        global_availability = (
            availability.groupby("timestamp", as_index=False, observed=True)["value"]
            .mean()
            .rename(columns={"value": "availability"})
        )
        table = table.merge(global_availability, on="timestamp", how="left", validate="many_to_one")

    return table.sort_values(["host", "timestamp"]).reset_index(drop=True)
