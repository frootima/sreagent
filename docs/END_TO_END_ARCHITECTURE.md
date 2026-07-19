# SREAgent end-to-end architecture

## Runtime services

```text
NATS application / demo publisher
             │ nats.metrics.>
             ▼
      multi-branch exporter ───────────► Dynatrace Metrics v2 ingest
        │ export                         (when write credentials exist)
        └ audit ──► local development spool       │
                                                   │ read-back query
                                                   ▼
                                      LightGBM + Isolation Forest
                                                   │ durable direct model alert
                                                   ▼
email webhook ─────────────────────────────────────┼──── generic webhook / manual alert
                            ▼
                    FastAPI workflow API
                            │
        ┌───────────────────┴────────────────────┐
        ▼                                        ▼
  PostgreSQL state                         LangGraph workflow
  incidents, runs,                       validate and guardrails
  events, messages,                              │
  memory, Remedy data                     Remedy MCP agent
                                                 │ last 24h
                                          Dynatrace MCP agent
                                                 │ live evidence
                                          historical RCA RAG
                                                 │
                                          Groq/local summary
                                                 │
                                          persist episode

SREBot ──► short/long/episodic memory ──► Dynatrace + Remedy MCP + historical RAG
```

The Remedy and Dynatrace agents are separate LangGraph nodes and call separate MCP
servers over streamable HTTP. They do not import tool implementation functions
directly. This follows the multi-server pattern in the local `coding/D26` and
`coding/D27` examples.

## Persistence

The Docker stack always configures `SREAGENT_DB_URL` for PostgreSQL. SQLite is only
a portable fallback for unit tests and direct local execution.

PostgreSQL tables:

- `incidents`: normalized alert, severity, fingerprint, RCA, duplicate count.
- `workflow_runs` and `workflow_events`: current graph state and readable node
  timeline for the UI.
- `remedy_records`: BMC-compatible mock incident, change, CRQ, work order, and task
  data.
- `chat_sessions` and `chat_messages`: short-term conversational context.
- `memories`: compressed long-term summaries and episodic incident RCA.
- `feedback`: operator feedback for later evaluation.

## Memory and agentic RAG

- Short-term memory is the latest bounded set of chat messages.
- Long-term memory is a compressed session summary persisted in PostgreSQL.
- Episodic memory is created when an RCA workflow completes.
- The incident retriever routes the current entity/service and question through a
  lexical and metadata scoring layer, returning historical incident IDs and RCA
  summaries. This avoids an additional vector database for the initial deployment
  while preserving a clean replacement boundary for pgvector later.

## Integration modes

Dynatrace MCP supports:

- Dynatrace Platform OAuth client credentials with the account resource URN.
- Grail DQL execute/poll queries for metrics and Davis problems.
- Classic Environment API token authentication for Metrics v2, Problems v2, and
  entity lookup when that legacy mode is explicitly configured.
- A guarded read-only `query_dql` MCP tool for interactive investigations.
- Explicit mock mode that never fabricates metric values.

The NATS exporter publishes Metrics v2 line protocol only when export is explicitly
enabled and separate write credentials exist. Without them,
`--offline-if-unconfigured` keeps the branch/audit pipeline running and logs that
external export is disabled.

The evaluator does not consume the local fan-out branch in production. It calls
the Dynatrace MCP `query_model_metrics` tool, which normalizes either Grail DQL
timeseries records or Classic Metrics v2 responses into the model's host-minute
schema. Predictions and delivery state are durable JSONL/JSON artifacts under
`data/model/`. A pending alert is retried until the workflow returns an accepted or
deduplicated response. `--source spool` exists only for offline development.

## Three workflow entry paths

1. Model source: NATS → exporter → Dynatrace → hybrid evaluator → workflow alert.
2. External source: email or generic webhook → normalization/deduplication → workflow.
3. Interactive source: SREBot → session memory, both MCP agents, historical RAG,
   and evidence-only LLM response.

## Safety and observability

- Inputs are size-bounded and validated before tools run.
- Secret-looking values are redacted from prompts and errors.
- Agents have read-only evidence tools; remediation is never executed.
- Every graph node emits a PostgreSQL workflow event and an SSE event.
- `/metrics` exposes workflow, MCP, LLM, alert, and latency counters.
- JSON logs carry trace IDs.
- LangSmith, AgentOps, and OTLP exporters activate only when their credentials or
  endpoints are configured.
