# SRE Telemetry Hybrid Model

This project trains two complementary models from Dynatrace/NATS telemetry:

- **LightGBM** learns telemetry patterns associated with degraded end-to-end availability.
- **Isolation Forest** learns the healthy feature distribution and flags novel incoming behavior.

The two scores remain separate. An Isolation Forest percentile is not presented as a calibrated
probability, and it does not replace the supervised LightGBM outcome.

For a detailed new-joiner explanation of both algorithms, the feature pipeline, exact tests,
current metrics, limitations, and the production-readiness plan, see
[Telemetry ML Model and Testing Guide](docs/MODEL_AND_TESTING_GUIDE.md).

## Input

Place the Dynatrace exports in `data/raw/`:

```text
cpu.csv
memory.csv
rtt.csv
pending_bytes.csv       # optional until the real metric is exported
throughput.csv          # optional until exported
availability.csv
```

CSV, TSV, and the concatenated Dynatrace text format pasted into chat are supported. Files must
contain `dimension-1`, `series`, `unit`, `start`, `end`, and `value` fields. If a file called
`pending_bytes.csv` actually contains the `nats.endtoend.availability` series, the loader detects
and correctly treats it as availability.

The initial supervised label is:

```text
availability_degraded = availability < 0.999
```

Availability is never included among the model inputs, preventing direct target leakage.

## Train

```bash
python3 -m pip install -r requirements.txt
python3 train.py --input-dir data/raw --output artifacts/telemetry_model.joblib
```

Training produces:

```text
artifacts/telemetry_model.joblib
artifacts/telemetry_model.metrics.json
```

Validation keeps all hosts for the same timestamp in the same fold. With the supplied sample,
only four unique degraded timestamps exist, so the output is explicitly marked as not
production-validated.

## Score incoming telemetry

Provide at least 15 minutes of recent telemetry so rolling features have history:

```bash
python3 score.py \
  --input-dir data/incoming \
  --model artifacts/telemetry_model.joblib \
  --output predictions.csv
```

The output contains:

```text
known_risk_probability  # LightGBM probability of an availability pattern already learned
novelty_percentile      # Isolation Forest extremeness relative to healthy training telemetry
known_pattern_alert
novel_pattern_alert
alert
```

The default novel-pattern alert is the 99th healthy-baseline percentile. The LightGBM threshold
is selected from grouped out-of-fold predictions and saved with the artifact.
