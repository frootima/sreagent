# SREAgent System Guide

**Last updated:** 2026-07-18 (America/Chicago)  
**Audience:** SREs, platform engineers, application owners, developers, and operators

## 1. Purpose

SREAgent is an operations-intelligence platform that connects live NATS telemetry,
Dynatrace, a hybrid machine-learning evaluator, LangGraph RCA agents, BMC
Remedy-compatible records, PostgreSQL incident history, and an interactive SRE
chatbot.

It supports three entry paths:

1. A model-generated alert based on metrics exported to and read back from
   Dynatrace.
2. An external alert received through a generic webhook or email webhook.
3. An interactive question submitted to SREBot.

All automated RCA output is evidence-only. The platform does not execute
remediation actions.

## 2. End-to-end architecture

```text
                                  ┌──────────────────────────────┐
                                  │ NATS application telemetry   │
                                  │ cpu, memory, rtt, pending,    │
                                  │ throughput                   │
                                  └──────────────┬───────────────┘
                                                 │ nats.metrics.>
                                                 ▼
                                  ┌──────────────────────────────┐
                                  │ Multi-branch consumer        │
                                  │ export | alert | audit       │
                                  └───────┬──────────────┬───────┘
                                          │              │
                                local audit spool         │ Metrics v2 ingest
                                                         ▼
                                              ┌──────────────────────┐
                                              │ Dynatrace            │
                                              │ custom metrics/Grail │
                                              └──────────┬───────────┘
                                                         │ MCP read-back
                                                         ▼
                                              ┌──────────────────────┐
                                              │ Hybrid ML evaluator  │
                                              │ LightGBM + Isolation │
                                              │ Forest               │
                                              └──────────┬───────────┘
                                                         │ model alert
                                                         │
 external webhook ───────────────────────────────────────┤
 email webhook ──────────────────────────────────────────┤
 manual UI test ─────────────────────────────────────────┤
                                                         ▼
                                              ┌──────────────────────┐
                                              │ Workflow API         │
                                              │ normalize + dedup    │
                                              └──────────┬───────────┘
                                                         ▼
                                              ┌──────────────────────┐
                                              │ LangGraph RCA        │
                                              │ six ordered nodes    │
                                              └──────────┬───────────┘
                                                         ▼
                                              ┌──────────────────────┐
                                              │ PostgreSQL           │
                                              │ incidents + memory   │
                                              └──────────────────────┘

 SREBot question
       │
       ├── short-, long-, and episodic memory
       ├── Dynatrace MCP evidence
       ├── Remedy MCP evidence
       ├── historical incident RAG
       └── evidence-only LLM answer
```

## 3. The three entry paths

### 3.1 Model-generated alert

The production model path is:

```text
NATS publisher
  → NATS subject nats.metrics.>
  → multi-branch exporter
  → Dynatrace Metrics v2
  → Dynatrace MCP query_model_metrics
  → normalized host-minute table
  → LightGBM and Isolation Forest
  → durable alert outbox
  → POST /webhooks/alert with source=model
  → LangGraph RCA
```

The evaluator does not use the local spool in production. `--source spool` is an
explicit development and replay option.

### 3.2 External alert

External monitoring products can send a normalized envelope to:

```http
POST /webhooks/alert
Content-Type: application/json

{
  "source": "webhook",
  "alert": {
    "service": "checkout-api",
    "host": "checkout-01",
    "title": "Latency threshold exceeded",
    "severity": "HIGH",
    "timestamp": "2026-07-18T20:00:00Z",
    "metrics": {"rtt": 420}
  }
}
```

An email integration can send a simplified payload to `POST /webhooks/email`.
The API converts the subject, body, sender, message ID, service, host, severity,
and timestamp into the shared alert contract.

Model, webhook, and email alerts are deduplicated across sources. The fingerprint
uses the affected entity, alert category, and configured time bucket; the source
is deliberately excluded.

### 3.3 SREBot

SREBot is an interactive evidence path rather than an alert source. For each
question it can:

- Retrieve live Dynatrace metrics and Davis problems through the Dynatrace MCP.
- Check Remedy-compatible records from the previous 24 hours.
- Retrieve similar historical incident episodes.
- Use recent messages and a compressed session summary.
- Return an evidence-only answer with uncertainty.

The chatbot API accepts an optional session ID and incident ID:

```http
POST /api/chat
Content-Type: application/json

{
  "session_id": "CHAT-OPTIONAL",
  "incident_id": "INC-OPTIONAL",
  "question": "What changed before the NATS latency alert?"
}
```

## 4. Runtime components

| Component | Responsibility | Port |
|---|---|---:|
| NATS | Telemetry message transport and monitoring | 4222, 8222 |
| Telemetry publisher | Publishes CPU, memory, RTT, pending bytes, and throughput | internal |
| Multi-branch exporter | Consumes NATS, spools branches, writes Dynatrace Metrics v2 | internal |
| Dynatrace MCP | Read-only normalized metrics, problems, entities, and DQL tools | 8002 |
| Hybrid evaluator | Reads Dynatrace, scores the model, and delivers alerts | internal |
| Model UI | Live evaluator state, predictions, scores, and alert state | 8080 |
| Remedy MCP | BMC-compatible mock records backed by PostgreSQL | 8003 |
| Workflow API | Alert ingestion, LangGraph execution, SREBot, and React UI | 8001 |
| PostgreSQL | Incidents, workflows, evidence, conversations, and memories | 5432 |

## 5. NATS telemetry and fan-out

The default subject is:

```text
nats.metrics.application
```

The exporter subscribes to:

```text
nats.metrics.>
```

A telemetry message has this shape:

```json
{
  "metric": "cpu",
  "value": 46.2,
  "host": "nats-app",
  "service": "nats-streaming",
  "timestamp": "2026-07-18T20:00:00Z"
}
```

Each message is copied into three logical branches:

- `export`: converted to Dynatrace Metrics v2 line protocol.
- `alert`: retained for explicit local model replays.
- `audit`: retained as an operational audit stream.

The production evaluator reads Dynatrace instead of the `alert` branch.

## 6. Dynatrace integration

### 6.1 Metric mapping

NATS aliases are mapped to namespaced Dynatrace custom metrics:

| Model alias | Dynatrace metric key |
|---|---|
| `cpu` | `sreagent.nats.cpu` |
| `memory` | `sreagent.nats.memory` |
| `rtt` | `sreagent.nats.rtt` |
| `pending_bytes` | `sreagent.nats.pending_bytes` |
| `throughput` | `sreagent.nats.throughput` |

The mapping is configurable with `MODEL_DYNATRACE_METRICS`.

### 6.2 Write authentication

Metric export requires a dedicated Environment API token with the
`metrics.ingest` permission:

```env
DYNATRACE_EXPORT_ENABLED=true
DYNATRACE_URL=https://<environment-id>.live.dynatrace.com
DYNATRACE_INGEST_API_TOKEN=<write-token>
```

The token must remain only in `.env`. The file is ignored by Git and must not be
copied into documentation, images, or source control.

### 6.3 Read authentication

The Dynatrace MCP supports:

- Platform OAuth and Grail DQL read access.
- Classic Environment API read access.
- `DYNATRACE_MODEL_QUERY_MODE=auto`, `grail`, or `classic`.

In `auto` mode, Classic Metrics v2 is preferred when a Classic API token is
configured; otherwise the client uses Grail.

### 6.4 Read-back contract

The MCP tool `query_model_metrics`:

1. Queries every configured model metric.
2. Uses a bounded window and one-minute resolution.
3. Normalizes Grail timeseries arrays or Classic Metrics v2 results.
4. Returns points containing `timestamp`, `host`, `metric`, and `value`.
5. Reports partial metric errors without fabricating values.

The evaluator status shows the active source mode, retrieved point count, and
metric errors.

## 7. Hybrid ML evaluator

### 7.1 Model design

The frozen bundle contains two complementary models:

- **LightGBM:** detects telemetry patterns learned from availability degradation.
- **Isolation Forest:** detects telemetry unlike the healthy training baseline.

The results remain separate:

```text
known_risk_probability
novelty_percentile
known_pattern_alert
novel_pattern_alert
alert = known_pattern_alert OR novel_pattern_alert
```

The Isolation Forest percentile is not a calibrated failure probability.

### 7.2 Feature inputs

The current trained model uses CPU, memory, and RTT. Feature engineering produces
45 inputs including:

- Current values.
- `log1p` values for nonnegative metrics.
- One- and five-minute lags.
- One- and five-minute deltas.
- Five-minute slope.
- Five- and fifteen-minute rolling mean, maximum, and standard deviation.
- Ratio to a rolling baseline.
- Missing-value indicators.

Pending bytes and throughput are collected and displayed, but the saved bundle
does not use them until the model is retrained with valid historical examples.

### 7.3 Current model limitations

The saved model was trained with only four independent degraded timestamps and is
marked `production_validated=false`. Its current validation summary is useful for
development, not a production SLA:

| Metric | Current value |
|---|---:|
| Average precision | 0.2340 |
| ROC-AUC | 0.7895 |
| Precision | 0.2752 |
| Recall | 0.5357 |
| F1 | 0.3636 |
| LightGBM threshold | 0.2336 |
| Novelty alert percentile | 0.99 |

Production adoption requires more independent incidents, chronological holdout
data, alert-volume evaluation, drift monitoring, and operator-approved thresholds.

### 7.4 Evaluator lifecycle

The evaluator reports one of these states:

| State | Meaning |
|---|---|
| `starting` | Model and configuration are loading |
| `waiting` | Dynatrace query succeeded but returned no model points |
| `warming_up` | Points exist, but a host lacks the minimum history |
| `healthy` | At least one host was evaluated successfully |
| `degraded` | Query, schema, model, or delivery processing failed |

The default polling interval is 60 seconds. A host must have at least six
host-minute buckets before evaluation.

### 7.5 Durable prediction and alert state

Runtime files:

```text
data/model/status.json
data/model/predictions.jsonl
data/model/alerts.jsonl
```

Predictions are deduplicated by host and timestamp. Alerts are subject to a
per-host cooldown and placed into a durable pending list before workflow delivery.
Failed deliveries remain pending and are retried on a later poll. The workflow's
cross-source deduplication is a second safety layer.

## 8. LangGraph RCA workflow

Every accepted alert follows six ordered nodes:

```text
validate_alert
  → remedy_agent
  → dynatrace_agent
  → historical_rag
  → llm_summary
  → persist_incident
```

### 8.1 Validate and guardrails

- Validates required alert content and size.
- Redacts secret-like strings.
- Rejects invalid input before any MCP tool runs.

### 8.2 Remedy agent

- Queries incident, change, CRQ, work-order, and task records.
- Uses a 24-hour evidence window by default.
- Does not claim that temporal correlation proves causality.

### 8.3 Dynatrace agent

- Selects an entity from the alert's entity, host, or service.
- Queries recent metrics and Davis problems.
- Records the Dynatrace mode and any partial errors.

### 8.4 Historical incident RAG

- Searches PostgreSQL incident episodes.
- Scores service/entity and lexical similarity.
- Excludes the incident currently being analyzed.

### 8.5 LLM summary

- Uses only the alert and retrieved evidence.
- States uncertainty.
- Adds evidence references and historical incident IDs.
- Does not recommend or execute automatic remediation.

### 8.6 Persistence

- Stores the RCA on the incident.
- Completes the workflow run.
- Creates an episodic memory for future RCA and chatbot retrieval.

## 9. MCP services

### 9.1 Dynatrace MCP tools

- `query_model_metrics`: normalized input for ML inference.
- `query_metrics`: bounded metrics evidence for RCA and chat.
- `get_problems`: recent Davis problems.
- `get_entity`: entity lookup.
- `query_dql`: guarded single read-only DQL query.

### 9.2 Remedy MCP tools

The mock Remedy server provides BMC-compatible record types:

- Incident
- Change
- CRQ
- Work order
- Task

It is backed by PostgreSQL so records are shared between the UI, workflow, and
MCP server.

## 10. PostgreSQL persistence

| Table | Purpose |
|---|---|
| `incidents` | Normalized alert, severity, status, fingerprint, RCA, duplicates |
| `workflow_runs` | Graph execution state and final result |
| `workflow_events` | Node-level event timeline |
| `remedy_records` | Remedy-compatible mock data |
| `chat_sessions` | Conversation identity and compressed summary |
| `chat_messages` | User and assistant messages |
| `memories` | Long-term and episodic memory |
| `feedback` | Operator ratings and comments |

SQLite is supported only as a portable test/direct-execution fallback. The Docker
stack uses PostgreSQL.

## 11. Chatbot memory

SREBot maintains three memory layers:

- **Short-term:** the latest bounded set of messages.
- **Long-term:** compressed conversation summaries in PostgreSQL.
- **Episodic:** completed incident RCA summaries and metadata.

Memory is scoped by session where appropriate. An operator can attach a question
to a specific incident or search across the incident history.

## 12. API and UI endpoints

### 12.1 User interfaces

| Interface | URL |
|---|---|
| SREAgent operator console | `http://localhost:8001` |
| Dedicated ML model UI | `http://localhost:8080` |
| OpenAPI documentation | `http://localhost:8001/docs` |
| NATS monitoring | `http://localhost:8222` |

### 12.2 Health and status

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Workflow API liveness |
| GET | `/ready` | Database readiness |
| GET | `/api/status` | Platform status |
| GET | `/api/model/status` | Evaluator, Dynatrace, and delivery state |
| GET | `/metrics` | Prometheus-format application metrics |

### 12.3 Model APIs

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/model/status` | Model runtime state |
| GET | `/api/model/predictions` | Recent live predictions |
| GET | `/api/model/alerts` | Alert queue and delivery audit |

### 12.4 Incident and workflow APIs

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/alerts` | Manual or normalized alert ingestion |
| POST | `/webhooks/alert` | Generic external/model webhook |
| POST | `/webhooks/email` | Email alert webhook |
| GET | `/api/incidents` | Recent incidents |
| GET | `/api/incidents/{id}` | Incident detail and runs |
| PATCH | `/api/incidents/{id}/status` | Operator status update |
| GET | `/api/workflows` | Recent workflow runs |
| GET | `/api/workflows/{id}` | Run state and node events |
| GET | `/api/events` | Server-sent workflow events |

### 12.5 Chat and Remedy APIs

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/chat` | SREBot question |
| GET | `/api/chat/sessions` | Conversation sessions |
| GET | `/api/chat/sessions/{id}/messages` | Session messages |
| GET | `/api/memories/{session_id}` | Memory layers |
| GET | `/api/remedy/records` | Remedy records |
| POST | `/api/remedy/records` | Create mock Remedy evidence |

## 13. Deployment

### 13.1 Required software

- Docker with Compose support.
- Access to the configured Dynatrace tenant.
- A read-only Dynatrace OAuth client or API token.
- A separate Dynatrace token with `metrics.ingest` for metric export.
- Optional Groq, LangSmith, AgentOps, and OTLP credentials.

### 13.2 Environment configuration

Create `.env` from the example and populate secrets locally:

```bash
cp .env.example .env
```

Important non-secret settings:

```env
NATS_URL=nats://nats:4222
DYNATRACE_EXPORT_ENABLED=true
DYNATRACE_MODEL_QUERY_MODE=auto
MODEL_METRIC_SOURCE=dynatrace
MODEL_WINDOW_MINUTES=45
MODEL_MIN_HISTORY_POINTS=6
MODEL_POLL_SECONDS=60
MODEL_ALERT_COOLDOWN_MINUTES=30
MODEL_WORKFLOW_URL=http://workflow-api:8001/webhooks/alert
```

Never place real credential values in this document or `.env.example`.

### 13.3 Start the platform

```bash
docker compose -f docker-compose.full.yml up -d --build
```

### 13.4 Inspect services

```bash
docker compose -f docker-compose.full.yml ps
```

### 13.5 Inspect the live path

```bash
docker compose -f docker-compose.full.yml logs -f \
  telemetry-publisher exporter evaluator workflow-api
```

Expected exporter evidence:

```json
{"dynatrace_export":"accepted","http_status":202,"exported_points":25}
```

Expected evaluator evidence after warm-up:

```json
{
  "status": "healthy",
  "source": "dynatrace",
  "source_detail": {
    "mode": "live-grail",
    "point_count": 50,
    "metric_errors": []
  },
  "hosts_evaluated": 1
}
```

## 14. Validation checklist

### 14.1 NATS publication and consumption

Open `http://localhost:8222/varz` and verify that `in_msgs` and `out_msgs`
continue increasing and `slow_consumers` remains zero.

### 14.2 Dynatrace export

Verify exporter logs contain HTTP `202` acceptance and no repeated ingest errors.

### 14.3 Dynatrace model read-back

```bash
curl -fsS http://localhost:8001/api/model/status
```

Confirm:

- `status` is `healthy` after warm-up.
- `source` is `dynatrace`.
- `source_detail.mode` is `live-grail` or `live-classic`.
- `source_detail.point_count` is greater than zero.
- `source_detail.metric_errors` is empty.

### 14.4 Predictions

```bash
curl -fsS http://localhost:8001/api/model/predictions?limit=10
```

Every production prediction must report:

```json
{"source":"dynatrace","source_mode":"live-grail"}
```

### 14.5 Workflow completion

For a model alert, open the run and verify these completed nodes:

```text
validate_alert
remedy_agent
dynatrace_agent
historical_rag
llm_summary
persist_incident
```

## 15. Automated tests

Run all tests in the production image:

```bash
docker run --rm sreagent-app:local \
  python3 -m unittest discover -s tests -v
```

Coverage includes:

- Dynatrace text and metric-response parsing.
- Hybrid model training and scoring.
- Grail and Classic response normalization.
- Namespaced Metrics v2 export format.
- Dynatrace-sourced inference and workflow alert delivery.
- Duplicate prediction suppression.
- Ordered LangGraph execution.
- Cross-source alert deduplication.
- Chatbot evidence and memory persistence.

## 16. Observability and safety

- Structured logs include service and trace identifiers.
- Every LangGraph node writes a PostgreSQL event and emits an SSE event.
- `/metrics` exposes workflow, MCP, LLM, alert, and latency counters.
- Optional LangSmith, AgentOps, and OTLP integrations are environment-driven.
- MCP evidence tools are read-only.
- Inputs are size-bounded and secret-like strings are redacted.
- LLM output is evidence-only and requires human confirmation.
- No automatic remediation is implemented.

## 17. Troubleshooting

### Exporter says spool-only

Check:

```text
DYNATRACE_EXPORT_ENABLED=true
DYNATRACE_URL is the live environment URL
DYNATRACE_INGEST_API_TOKEN is configured
The token includes metrics.ingest
```

### Dynatrace rejects export

Inspect the exporter error and verify the token, environment URL, metric key,
timestamp range, and metric line protocol. Do not log or paste the token.

### Evaluator is `waiting`

The MCP query succeeded but Dynatrace returned no points. Verify:

- The exporter receives HTTP `202`.
- Metric keys match `MODEL_DYNATRACE_METRICS`.
- Dynatrace has finished its normal ingestion/indexing delay.
- The evaluator query window includes the data.

### Evaluator is `warming_up`

Points are present, but a host lacks six distinct minute buckets. Allow the stream
to run or use a bounded backfill for controlled validation.

### Evaluator is `degraded`

Inspect `last_error` and `source_detail.metric_errors`. Common causes are MCP
connectivity, an invalid DQL metric/dimension, model schema mismatch, or workflow
delivery failure.

### Alert remains pending

Verify `workflow-api` readiness and inspect `pending_alerts` in the model status.
Pending alerts retry automatically.

### UI is unavailable

Check:

```bash
docker compose -f docker-compose.full.yml ps workflow-api model-ui
docker compose -f docker-compose.full.yml logs workflow-api model-ui
```

## 18. Production-readiness work

The integration path is operational, but production model governance still needs:

1. Several weeks of representative healthy and incident telemetry.
2. More independent incident labels and affected-entity labels.
3. A chronological holdout set.
4. Alert-volume, detection-delay, and incident-level recall evaluation.
5. Threshold approval based on operational cost rather than training F1 alone.
6. Drift and missing-metric monitoring.
7. Model registry, versioning, rollback, and scheduled retraining.
8. Per-prediction explanations such as SHAP.
9. Replacement of lexical RAG with pgvector if semantic retrieval quality requires it.
10. Integration with a real BMC Remedy environment when credentials and schemas are available.

## 19. Verified implementation snapshot

During the latest end-to-end validation:

- Dynatrace returned HTTP `202` for live NATS metric ingestion.
- More than 1,400 metric points were accepted.
- The evaluator read live Grail points with no metric errors.
- Predictions were persisted with `source=dynatrace`.
- A Dynatrace-sourced model alert was delivered to the workflow.
- The workflow completed all six LangGraph nodes.
- The resulting incident and run were persisted in PostgreSQL.
- Both the operator UI and model UI returned HTTP `200`.

These numbers are a validation snapshot, not a fixed runtime expectation.

## 20. Source-code map

| File | Responsibility |
|---|---|
| [`nats_publisher.py`](../nats_publisher.py) | Synthetic/file-backed NATS publisher |
| [`streaming_runtime.py`](../streaming_runtime.py) | NATS fan-out and Dynatrace export |
| [`live_evaluator.py`](../live_evaluator.py) | Dynatrace polling, inference, persistence, and alert outbox |
| [`dashboard.py`](../dashboard.py) | Dedicated model UI and API |
| [`mcp_servers.py`](../mcp_servers.py) | Dynatrace and Remedy MCP servers |
| [`workflow_api.py`](../workflow_api.py) | Workflow, webhook, chatbot, UI, and model APIs |
| [`src/sreagent/workflow.py`](../src/sreagent/workflow.py) | Six-node LangGraph RCA |
| [`src/sreagent/database.py`](../src/sreagent/database.py) | PostgreSQL/SQLite persistence |
| [`src/sreagent/dynatrace_metrics.py`](../src/sreagent/dynatrace_metrics.py) | Metric mapping and response normalization |
| [`src/sreagent/mcp_client.py`](../src/sreagent/mcp_client.py) | MCP client boundary |
| [`src/sreagent/model.py`](../src/sreagent/model.py) | LightGBM and Isolation Forest training/scoring |
| [`src/sreagent/features.py`](../src/sreagent/features.py) | Rolling feature engineering |
| [`src/sreagent/rag.py`](../src/sreagent/rag.py) | Historical incident retrieval |
| [`src/sreagent/service.py`](../src/sreagent/service.py) | Alert orchestration and SREBot memory |
| [`frontend/src/main.jsx`](../frontend/src/main.jsx) | React operator console |
| [`docker-compose.full.yml`](../docker-compose.full.yml) | Complete runtime topology |
| [`tests/test_live_model.py`](../tests/test_live_model.py) | Live model/Dynatrace regression tests |
| [`tests/test_agent_workflow.py`](../tests/test_agent_workflow.py) | Workflow and chatbot tests |

## 21. Security note

Any credential pasted into chat, terminal output, tickets, or documentation must be
considered exposed and rotated. Store replacement credentials only in the ignored
local `.env` or an approved secret manager.

