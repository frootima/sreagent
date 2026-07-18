from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from sreagent.data import build_host_minute_table, load_exports
from sreagent.features import build_features
from sreagent.model import train_hybrid_model


def main() -> None:
    parser = argparse.ArgumentParser(description="Train LightGBM + Isolation Forest telemetry models")
    parser.add_argument("--input-dir", default="data/raw", help="Directory containing metric exports")
    parser.add_argument("--output", default="artifacts/telemetry_model.joblib")
    parser.add_argument("--availability-threshold", type=float, default=0.999)
    args = parser.parse_args()

    exports = load_exports(args.input_dir)
    table = build_host_minute_table(exports)
    features, feature_columns = build_features(table)
    summary = train_hybrid_model(
        features,
        feature_columns,
        args.output,
        availability_threshold=args.availability_threshold,
    )
    print(json.dumps(summary.__dict__, indent=2))


if __name__ == "__main__":
    main()

