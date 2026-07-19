"""Compatibility exports for SREAgent's structured observability layer."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from sreagent.telemetry import (
    configure_optional_observability,
    get_logger,
    metrics,
    span,
)


def trace(event: str, payload: dict):
    logger = get_logger("sreagent.compat")
    logger.info("%s %s", event, payload)
