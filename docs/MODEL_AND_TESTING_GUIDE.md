# Telemetry ML Model and Testing Guide

## 1. Purpose of this document

This guide explains the machine-learning portion of the SRE observability project in a way that a new engineer can use without needing the earlier design discussions.

The current implementation is a **hybrid binary detection system**:

- **LightGBM** detects telemetry patterns that resemble previously observed degradation.
- **Isolation Forest** detects telemetry patterns that look unusual compared with the healthy training baseline.
- The combined result can later trigger a LangGraph/MCP evidence-collection and RCA workflow.

The current model does **not** yet classify root causes such as `Slow Consumer`, `CPU Saturation`, or `Deployment Issue`. It currently predicts whether the telemetry resembles a minute with degraded end-to-end availability. Root-cause classification requires reliable incident-type labels, and root-cause analysis remains the responsibility of the later evidence and LLM workflow.

## 2. End-to-end flow

```text
Dynatrace metric exports
        |
        v
Parse and normalize CPU, memory, RTT, and availability
        |
        v
Join one row per host and minute
        |
        v
Create current, lag, delta, rolling, and baseline features
        |
        +-----------------------------+
        |                             |
        v                             v
LightGBM                       Isolation Forest
known degradation             novel behavior
probability-like score        percentile score
        |                             |
        +--------------+--------------+
                       |
                       v
           Combined alert = either model alerts
                       |
                       v
          LangGraph/MCP evidence collection
                       |
                       v
                    LLM RCA
```

Both models are trained and saved in one artifact. Both models score every incoming host-minute row.

## 3. Current input data

### 3.1 Expected files

The loader supports CSV, TSV, and the concatenated Dynatrace text format used in the supplied telemetry.

```text
data/raw/
    cpu.csv or cpu.txt
    memory.csv or memory.txt
    rtt.csv or rtt.txt
    pending_bytes.csv or pending_bytes.txt       # optional until truly exported
    throughput.csv or throughput.txt             # optional until exported
    availability.csv or availability.txt
```

Each metric record is expected to contain:

```text
dimension-1, series, unit, start, end, value
```

For host metrics, `dimension-1` becomes the host identifier. Availability is treated as a global minute-level measurement and is joined to every host at that timestamp.

The loader averages duplicate records with the same host and timestamp. Production ingestion should still reject or report unexpected duplicates because silently averaging them can hide an upstream data problem.

### 3.2 Data actually used by the current artifact

The trained artifact uses:

| Item | Current value |
|---|---:|
| Hosts | 14 |
| Minutes | 45 |
| Host-minute rows | 630 |
| CPU rows | 630 |
| Memory rows | 630 |
| RTT rows in the stored training export | 630 |
| Availability rows | 45 global timestamps |
| Degraded timestamps | 4 |
| Positive host-minute labels | 56 |
| Engineered model features | 45 |

The actual model inputs are currently **CPU, memory, and RTT only**. The block originally named `Pending_bytes` contains the series `nats.endtoend.availability`, so the loader correctly uses it as the label source rather than pretending it is pending bytes. No real pending-bytes or throughput export has been supplied yet.

CPU and memory have a `percent` unit. The RTT unit is blank in the supplied export. RTT can still be modeled numerically, especially through relative and rolling features, but its physical meaning cannot be fully validated until the Dynatrace metric definition confirms whether it is nanoseconds, microseconds, milliseconds, or another unit.

### 3.3 Latest pasted-data audit

The later telemetry paste was also checked separately:

| Metric | Rows received | Expected | Result |
|---|---:|---:|---|
| CPU | 630 | 630 | Complete and identical to stored training data |
| Memory | 630 | 630 | Complete and identical to stored training data |
| RTT | 94 | 630 | Truncated: two complete hosts and four minutes of a third host |

All 94 later RTT values match their corresponding stored values, but 536 host-minute RTT values are absent from that later paste. It must not replace the complete stored RTT export.

## 4. Dataset construction and labels

### 4.1 Host-minute table

The CPU, memory, and RTT exports are outer-joined using:

```text
(timestamp, host)
```

This creates one row per host per minute. Host identity is retained in the output but is not itself sent into either model. Features are calculated separately within each host, allowing the same model to learn patterns shared across hosts while preserving host-specific history.

### 4.2 Current supervised label

The current binary target is:

```text
degraded = 1 when availability < 0.999
healthy  = 0 otherwise
```

Availability is excluded from the model feature list. This prevents the obvious leakage where the model could simply read the value used to generate its own label.

There are still two label limitations:

1. Global availability is copied to every host at that minute. If only one host caused the degradation, all 14 hosts are currently labeled positive. This introduces label noise.
2. The label is for the same minute as the telemetry. Therefore, the current model is a degradation detector, not yet a proven early-warning predictor. A five-minute-ahead model should label row `t` using availability at `t + 5 minutes`.

## 5. Feature engineering

Raw telemetry values alone do not describe direction, persistence, or deviation from a host's normal behavior. The pipeline creates 15 features for every non-negative metric. With CPU, memory, and RTT, that produces 45 features.

For each metric, the features are:

| Feature type | Examples | Purpose |
|---|---|---|
| Current value | `cpu_current` | Present state |
| Log transform | `rtt_log1p` | Compresses very large positive values and spikes |
| Lags | `cpu_lag_1m`, `cpu_lag_5m` | Recent history |
| Deltas | `rtt_delta_1m`, `rtt_delta_5m` | Amount of change |
| Five-minute slope | `memory_slope_5m` | Direction and speed of change |
| Rolling mean | `cpu_mean_5m`, `cpu_mean_15m` | Sustained level |
| Rolling maximum | `rtt_max_5m`, `rtt_max_15m` | Recent peaks |
| Rolling standard deviation | `rtt_std_5m`, `rtt_std_15m` | Volatility |
| Baseline ratio | `memory_vs_baseline` | Current value divided by the preceding 15-minute median |
| Missing flag | `cpu_missing` | Signals unavailable telemetry |

The baseline deliberately uses prior values through `shift(1)`, so the current measurement is not included in its own reference baseline.

The first rows for a host naturally have missing lag and rolling features. LightGBM handles missing values directly. Isolation Forest receives median-imputed values. Incoming scoring should provide at least 15 minutes of history so the rolling and baseline features are meaningful.

If a new metric such as pending bytes is introduced, it must be present during retraining. Metrics that appear only during scoring are ignored because they are not part of the artifact's saved feature schema. If a metric used during training is missing during scoring, its expected feature columns become missing; this is tolerated technically, but should raise an operational data-quality warning.

## 6. LightGBM: known-pattern detector

### 6.1 What LightGBM is

LightGBM is a gradient-boosted decision-tree algorithm. It builds many small decision trees sequentially:

1. The first trees make a rough prediction.
2. Later trees focus on errors made by earlier trees.
3. The final output combines all tree contributions into a binary score.

Decision trees are well suited to telemetry because they can learn nonlinear rules and interactions such as:

```text
RTT volatility is high
AND CPU recently increased
AND memory is above its host baseline
```

LightGBM does not require feature scaling and can route missing values through learned tree branches.

### 6.2 What it learns here

The model learns the relationship between the 45 engineered telemetry features and the availability-derived binary label. It answers:

> Does this host-minute telemetry resemble the patterns seen at degraded-availability timestamps?

It does not establish causality. A high RTT feature may be predictive without proving RTT caused the incident.

### 6.3 Current configuration

Important parameters are:

| Parameter | Value | Meaning |
|---|---:|---|
| Objective | `binary` | Healthy versus degraded |
| Maximum candidate trees | 600 | Upper limit during cross-validation |
| Learning rate | 0.03 | Small contribution from each tree |
| Leaves | 31 | Tree complexity |
| Minimum child samples | 20 | Reduces very small, overfitted leaves |
| Row sampling | 0.8 | Regularization |
| Feature sampling | 0.8 | Regularization |
| L1/L2 regularization | 0.1 / 1.0 | Penalizes excessive complexity |
| Class weight | `balanced` | Gives the rare degraded class more influence |
| Random seed | 42 | Reproducibility |

Early stopping is used in cross-validation. The median best iteration count is used to fit the final model; the current artifact contains 225 fitted trees.

Because class balancing changes the effective training distribution, `known_risk_probability` should be treated as a model score until probability calibration is performed on a larger independent validation set. A value of `0.80` is not yet proven to mean an 80% real-world incident probability.

### 6.4 Alert threshold

The code does not assume a threshold of `0.50`. It produces grouped out-of-fold predictions, evaluates the precision-recall curve, and selects the threshold that maximizes F1 on those predictions.

The current saved threshold is:

```text
0.233557709627217
```

This threshold is low because degraded samples are rare, classes are balanced during training, and the selected operating point favors a compromise between precision and recall. Production should choose the threshold based on the acceptable alert volume and missed-incident cost, not F1 alone.

## 7. Isolation Forest: novel-pattern detector

### 7.1 What Isolation Forest is

Isolation Forest is an unsupervised anomaly-detection algorithm. Each tree repeatedly:

1. Selects a feature at random.
2. Selects a split value at random.
3. Continues splitting until observations are isolated.

Unusual observations tend to be isolated in fewer splits, producing shorter tree paths. Normal observations are surrounded by similar observations and usually require more splits.

Unlike LightGBM, Isolation Forest does not need incident labels and does not name an issue type.

### 7.2 What it learns here

Isolation Forest is fitted only on rows labeled healthy by availability. Before fitting:

1. Missing feature values are replaced with the healthy median.
2. Features are transformed using `RobustScaler`, which centers them using the median and scales them using robust quantiles.
3. The forest learns the distribution of healthy engineered telemetry.

The current forest uses:

| Parameter | Value |
|---|---:|
| Trees | 400 |
| Samples per tree | Up to 256 healthy rows |
| Contamination | `auto` |
| Random seed | 42 |

The healthy training anomaly scores are saved as the reference distribution.

### 7.3 Novelty percentile

For an incoming row, the raw Isolation Forest score is converted to an empirical percentile against healthy reference scores:

```text
novelty_percentile = fraction of healthy reference scores
                     less extreme than or equal to the incoming score
```

The default novel-pattern alert is:

```text
novelty_percentile >= 0.99
```

A percentile of `0.99` means the row is at least as extreme as approximately 99% of the stored healthy baseline. It does **not** mean there is a 99% probability of an incident.

### 7.4 Incoming data does not automatically retrain it

Isolation Forest does not continuously learn from each incoming row. Automatically learning from live traffic could teach an ongoing incident as normal. The deployed forest remains frozen and only scores incoming features. The planned weekly retraining process rebuilds it from newly reviewed healthy data.

## 8. How the two models work together

For every host-minute row, scoring creates:

```text
known_risk_probability   LightGBM output
novelty_percentile       Isolation Forest output
known_pattern_alert      known score >= saved LightGBM threshold
novel_pattern_alert      novelty percentile >= 0.99
alert                    known alert OR novel alert
```

Typical interpretations are:

| LightGBM | Isolation Forest | Interpretation |
|---|---|---|
| Low | Low | Resembles healthy historical behavior |
| High | Low | Resembles a known degradation pattern |
| Low | High | Novel behavior not strongly associated with learned degradation |
| High | High | Known degradation resemblance and highly unusual behavior |

The combined `OR` rule maximizes coverage but can increase false alerts. A production policy can require persistence, such as two alerts within three minutes, and can route the two alert types differently in LangGraph.

## 9. Exactly what has been tested

There are four different kinds of checks. They answer different questions and must not be confused with one another.

### 9.1 Parser unit test

`test_concatenated_dynatrace_text` creates a small two-row Dynatrace text sample with the header and first row concatenated. It verifies that:

- The text parser finds both records.
- CPU is identified correctly.
- The host name is preserved.
- The copied-header `valuehost-a` condition is corrected.

This proves that the supplied pasted-text format can be parsed. It does not test model accuracy.

### 9.2 Synthetic pipeline integration test

`test_hybrid_training_and_scoring` generates:

- Four hosts.
- Forty-five minutes per host.
- CPU, memory, and RTT telemetry.
- Four synthetic degraded timestamps.
- CPU and RTT changes at those degraded timestamps.
- A file named `pending_bytes.csv` that actually contains availability.

It verifies that:

- The mislabeled file is detected as availability.
- It is not incorrectly loaded as pending bytes.
- The host-minute table and features can be built.
- Both models train and the artifact is saved.
- Both models can score all input rows.
- The output contains the known-risk and novelty fields.

This proves end-to-end software behavior on controlled data. It does not prove accuracy on real incidents.

### 9.3 Real telemetry data-integrity checks

The supplied real telemetry was checked for:

- Parseable rows.
- Host count.
- Timestamp range.
- Expected 45 points per host.
- Duplicate host/timestamp records.
- Missing host-minutes.
- Units.
- Agreement between the later paste and the stored training exports.

The stored CPU, memory, and RTT exports each have 630 rows, 14 hosts, 45 minutes, and no missing host-minutes. The later RTT paste is truncated, as described in section 3.3.

### 9.4 Grouped cross-validation on the real telemetry

The LightGBM evaluation uses stratified grouped cross-validation. The group is the timestamp, so all 14 hosts from one minute remain together in either training or validation.

This matters because the same global availability label is copied to all hosts. A random row split would allow hosts from the same incident minute into both sides, creating severe leakage and unrealistically high results.

The number of folds is limited by the number of degraded and healthy timestamps. With four degraded timestamps, the current run uses three folds. Every row receives an out-of-fold prediction, and the reported metrics use those predictions.

Threshold selection and metric reporting currently use the same out-of-fold predictions. With more incidents, this should be replaced by nested threshold selection or a completely separate chronological test period.

### 9.5 Scoring replay

The final fitted artifact was run against the same 630 host-minute rows to verify that model loading, feature alignment, scoring, and CSV output work:

| Replay result | Count |
|---|---:|
| Rows scored | 630 |
| LightGBM known-pattern alerts | 70 |
| Isolation Forest novel-pattern alerts | 8 |
| Alerts from either model | 76 |
| Rows alerted by both | 2 |

This is a deployment smoke test, not an accuracy test, because these rows were used to fit the final artifact.

## 10. Current measured LightGBM results

The grouped out-of-fold evaluation produced:

| Metric | Value | Meaning |
|---|---:|---|
| Positive prevalence | 8.89% | 56 of 630 host-minute rows are labeled degraded |
| Average precision / PR-AUC | 0.2340 | Better than the 0.0889 no-skill baseline, but still modest |
| ROC-AUC | 0.7895 | A randomly selected positive is generally ranked above a negative about 79% of the time |
| Precision | 0.2752 | About 28% of thresholded known-pattern alerts are true positives in this evaluation |
| Recall | 0.5357 | About 54% of labeled positive rows are detected |
| F1 | 0.3636 | Harmonic mean of precision and recall |

The corresponding out-of-fold confusion matrix is:

| | Predicted healthy | Predicted degraded |
|---|---:|---:|
| Actually healthy | 495 | 79 |
| Actually degraded | 26 | 30 |

In plain language, the current validation found 30 of 56 positive rows, missed 26, and generated 79 false positive rows.

These values show that the model is learning a signal, but it is **not production-accurate**. There are only four independent degraded timestamps. The 56 positive rows are repeated host views of those four timestamps, not 56 independent incidents. The saved metrics therefore set `production_validated` to `false`.

Isolation Forest has no ground-truth anomaly labels in this dataset, so no valid precision or recall can currently be reported for it. Its eight replay alerts only show which training rows exceed the chosen healthy-reference percentile.

## 11. Current feature importance

The largest LightGBM gain importances in the fitted artifact are:

| Rank | Feature | Gain importance |
|---:|---|---:|
| 1 | `rtt_std_5m` | 1214.37 |
| 2 | `memory_vs_baseline` | 1060.07 |
| 3 | `memory_std_15m` | 1035.17 |
| 4 | `memory_std_5m` | 894.80 |
| 5 | `cpu_delta_1m` | 756.46 |
| 6 | `rtt_delta_5m` | 727.19 |
| 7 | `rtt_std_15m` | 723.15 |
| 8 | `cpu_std_5m` | 519.30 |
| 9 | `memory_delta_5m` | 481.53 |
| 10 | `cpu_vs_baseline` | 475.34 |

Importance means a feature helped the model split the training data. It does not prove that feature caused degradation. SHAP explanations should be added later for individual predictions.

## 12. How to run the project

### 12.1 Install dependencies

```bash
python3 -m pip install -r requirements.txt
```

### 12.2 Run automated tests

```bash
python3 -m unittest discover -s tests -v
```

### 12.3 Train both models

```bash
python3 train.py \
  --input-dir data/raw \
  --output artifacts/telemetry_model.joblib
```

Training creates:

```text
artifacts/telemetry_model.joblib
artifacts/telemetry_model.metrics.json
```

The joblib bundle contains the feature schema, final LightGBM model, selected LightGBM alert threshold, Isolation Forest preprocessing, Isolation Forest model, healthy reference scores, and training summary.

### 12.4 Score incoming telemetry

Place recent exports in a separate directory and retain at least 15 minutes of history:

```bash
python3 score.py \
  --input-dir data/incoming \
  --model artifacts/telemetry_model.joblib \
  --output predictions.csv
```

Do not score a single isolated minute if rolling behavior matters. A production service should maintain a per-host rolling feature buffer and emit only the newest completed minute.

## 13. File ownership map

| File | Responsibility |
|---|---|
| `src/sreagent/data.py` | Parse exports, identify availability, aggregate duplicates, and build the host-minute table |
| `src/sreagent/features.py` | Generate lags, deltas, rolling features, baseline ratios, and missing flags |
| `src/sreagent/model.py` | Train, validate, save, load, and score LightGBM and Isolation Forest |
| `train.py` | Training command-line entry point |
| `score.py` | Incoming scoring command-line entry point |
| `live_evaluator.py` | Poll Dynatrace through MCP, score rolling host windows, persist predictions, and deliver alerts |
| `src/sreagent/dynatrace_metrics.py` | Safe metric mapping plus Grail/Classic response normalization |
| `dashboard.py` | Live evaluator status and prediction UI/API on port 8080 |
| `tests/test_pipeline.py` | Parser and hybrid-pipeline automated tests |
| `tests/test_live_model.py` | Dynatrace normalization, live inference, deduplication, and workflow-delivery tests |
| `artifacts/telemetry_model.metrics.json` | Metrics from the latest training run |
| `predictions.csv` | Latest scoring output |

## 14. What must happen before production

At minimum:

1. Collect several weeks of telemetry across healthy periods, incidents, and recoveries.
2. Obtain at least 20 independent degraded timestamps as the code's minimum gate, and preferably many independent incidents across different days and causes.
3. Export real pending bytes and throughput with confirmed units and metric definitions.
4. Map incidents to affected hosts or services instead of copying every global degradation label to every host.
5. Define the actual prediction horizon, such as degradation within the next 5 or 15 minutes.
6. Reserve later incidents as a chronological holdout that is never used for feature decisions, threshold selection, or training.
7. Evaluate precision, recall, PR-AUC, false alerts per day, detection lead time, and recall by incident—not only by host-minute row.
8. Calibrate the LightGBM output if it will be shown as a probability.
9. Label novel anomalies so Isolation Forest precision and recall can be measured.
10. Add drift monitoring, missing-metric alerts, schema validation, model versioning, and rollback.
11. Add alert persistence and deduplication so 14 affected host rows do not create 14 operator notifications.
12. Add SHAP-based prediction explanations before passing the signal to the RCA workflow.

The runtime now provides durable alert delivery, per-host cooldown, and workflow
deduplication. The remaining production-readiness items in this list concern model
quality, labels, drift, explainability, and operating-policy validation.

## 15. Recommended weekly retraining lifecycle

```text
Collect new telemetry and incident records
        |
        v
Review labels and affected entities
        |
        v
Append to the historical dataset
        |
        v
Rebuild features from raw history
        |
        v
Train LightGBM and Isolation Forest from scratch
        |
        v
Evaluate on untouched chronological incidents
        |
        v
Compare with the currently deployed artifact
        |
        v
Promote only if quality and alert-budget gates pass
```

Retraining from scratch is intentional. Neither model should silently absorb unreviewed live data.

## 16. Summary for a new joiner

- LightGBM is the supervised known-pattern detector.
- Isolation Forest is the unsupervised healthy-baseline novelty detector.
- Both score every incoming row; Isolation Forest does not automatically update from incoming data.
- The current model is binary and contemporaneous, not yet multiclass RCA or proven early warning.
- The model currently uses CPU, memory, and RTT; real pending bytes and throughput are still missing.
- Software parsing, training, persistence, and scoring have been tested.
- Grouped cross-validation shows a useful but insufficient signal.
- Four degraded timestamps are not enough to claim production accuracy.
- The next major task is collecting correctly labeled, independent incident history and evaluating on future chronological incidents.
