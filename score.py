from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from sreagent.data import build_host_minute_table, load_exports
from sreagent.features import build_features
from sreagent.model import load_bundle, score_bundle


def main() -> None:
    parser = argparse.ArgumentParser(description="Score incoming telemetry")
    parser.add_argument("--input-dir", required=True, help="Directory containing recent metric exports")
    parser.add_argument("--model", default="artifacts/telemetry_model.joblib")
    parser.add_argument("--output", default="predictions.csv")
    args = parser.parse_args()

    exports = load_exports(args.input_dir)
    table = build_host_minute_table(exports)
    features, _ = build_features(table)
    predictions = score_bundle(load_bundle(args.model), features)
    predictions.to_csv(args.output, index=False)
    print(predictions.tail(20).to_string(index=False))


if __name__ == "__main__":
    main()

