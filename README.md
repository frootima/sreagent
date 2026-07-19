# SREAgent Operations Intelligence Platform

SREAgent combines the existing LightGBM + Isolation Forest telemetry model with a
production-shaped RCA platform:

- A real LangGraph workflow with ordered guardrail, Remedy, Dynatrace, historical
  RAG, LLM synthesis, and persistence nodes.
- Separate Dynatrace and BMC Remedy-compatible MCP servers using streamable HTTP.
- A Dynatrace-backed rolling evaluator that persists live predictions and sends
  model alerts directly to the workflow through a durable retry outbox.
- Alerts from the model, generic webhooks, email webhooks, or manual UI tests.
- Cross-source deduplication and a PostgreSQL incident/workflow/memory store.
- SREBot with short-term messages, compressed long-term summaries, and episodic
  incident memory.
- A React operator console with live workflow events, evidence inspection,
  incident tracking, chatbot, and Remedy mock-data management.
- Evidence-only guardrails, structured metrics, JSON tracing, optional LangSmith,
  AgentOps hooks, and OTLP export.

Start the complete local stack:

```bash
cp .env.example .env       # keep secrets local and fill only the integrations used
docker compose -f docker-compose.full.yml up -d --build
```

Open:

```text
Operator console       http://localhost:8001
ML model dashboard     http://localhost:8080
OpenAPI documentation  http://localhost:8001/docs
Dynatrace MCP           http://localhost:8002/mcp
Remedy MCP              http://localhost:8003/mcp
NATS monitoring         http://localhost:8222
Prometheus metrics      http://localhost:8001/metrics
Model status API        http://localhost:8001/api/model/status
Model predictions API   http://localhost:8001/api/model/predictions
```

When Dynatrace credentials are absent, the NATS exporter explicitly operates in
spool-only mode and the Dynatrace MCP agent returns `unavailable` evidence rather
than inventing telemetry. Set `DYNATRACE_MOCK_MODE=true` only for demonstrations.

See [End-to-End Architecture](docs/END_TO_END_ARCHITECTURE.md) and
[RCA Workflow](docs/RCA_WORKFLOW.md) for the implementation details. For a single
consolidated operations, architecture, API, deployment, validation, and
troubleshooting reference, see the
[SREAgent System Guide](docs/SRE_AGENT_SYSTEM_GUIDE.md).

## Telemetry hybrid model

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

## Live NATS/Dynatrace flow

`streaming_runtime.py` provides the live exporter boundary. It consumes JSON events from NATS,
fans each event into independent `export`, `alert`, and `audit` branches, spools an audit copy,
and publishes Dynatrace Metrics v2 line protocol. Export is opt-in and requires
`DYNATRACE_EXPORT_ENABLED=true`, `DYNATRACE_URL`, and dedicated write credentials
(`DYNATRACE_INGEST_API_TOKEN` or the `DYNATRACE_INGEST_CLIENT_*` variables). Read-only MCP
credentials are intentionally never reused for ingest. Never commit credentials:

```bash
python streaming_runtime.py --nats --subject 'nats.metrics.>' --branches export,alert,audit
```

The exporter maps the NATS aliases to namespaced Dynatrace keys by default:

```text
cpu           -> sreagent.nats.cpu
memory        -> sreagent.nats.memory
rtt           -> sreagent.nats.rtt
pending_bytes -> sreagent.nats.pending_bytes
throughput    -> sreagent.nats.throughput
```

Override this with `MODEL_DYNATRACE_METRICS` when the tenant already uses other
metric keys. The live evaluator reads the rolling window back from Dynatrace via
the read-only MCP boundary, scores only the newest completed minute for each host,
writes predictions to `data/model/predictions.jsonl`, and POSTs alerts directly to
`/webhooks/alert`. Failed workflow deliveries remain in `data/model/status.json`
and are retried on the next polling cycle.

The production evaluator command is:

```bash
python live_evaluator.py \
  --source dynatrace \
  --model artifacts/telemetry_model.joblib \
  --dynatrace-mcp-url http://localhost:8002/mcp \
  --workflow-url http://localhost:8001/webhooks/alert
```

The local fan-out file is only an explicit development fallback:

```bash
python live_evaluator.py --source spool --input data/stream/metrics.jsonl \
  --model artifacts/telemetry_model.joblib \
  --once
```

The dashboard at port `8080` reads the evaluator status, predictions, and alert
delivery audit. The same data is visible in the ML evaluator page of the operator
console. The frozen model is never retrained while incidents are active.

Two Dynatrace permissions are deliberately separated:

- Export requires `DYNATRACE_EXPORT_ENABLED=true` and a dedicated credential with
  `metrics.ingest`.
- Model reads and RCA evidence use either Platform OAuth/Grail read scopes or a
  Classic Environment API token. `DYNATRACE_MODEL_QUERY_MODE=auto` prefers the
  Classic Metrics v2 query when that token is configured and otherwise uses Grail.
