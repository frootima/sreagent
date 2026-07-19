# RCA workflow and SREBot

## Alert processing

Send the same envelope to `/api/alerts` or `/webhooks/alert`:

```json
{
  "source": "webhook",
  "alert": {
    "service": "nats-streaming",
    "host": "nats-app",
    "severity": "HIGH",
    "title": "Consumer latency degradation",
    "metrics": {"cpu": 92, "memory": 88, "rtt": 240}
  }
}
```

Email automation may POST common email fields to `/webhooks/email`. The endpoint
normalizes them into the same alert contract.

The API fingerprints entity, alert category, and a configurable time bucket.
Source is intentionally excluded so the model, email, and webhook versions of the
same signal deduplicate into one incident.

## LangGraph nodes

1. `validate_alert`: contract checks, input limits, and guardrails.
2. `remedy_agent`: calls the Remedy MCP server for records from the last 24 hours.
3. `dynatrace_agent`: calls the Dynatrace MCP server for bounded metrics and
   related problems.
4. `historical_rag`: retrieves similar completed incident episodes.
5. `llm_summary`: gives Groq only compressed evidence, or uses a deterministic
   local summary when Groq is not configured.
6. `persist_incident`: stores the RCA and adds an episodic memory.

Each node creates `running` and terminal workflow events. The React console consumes
the same events through `/api/events` using Server-Sent Events.

## Remedy mock service

The Remedy MCP server reads PostgreSQL-backed records. Operators may seed records
from the console or POST to `/api/remedy/records` with these types:

- `incident`
- `change`
- `crq`
- `work_order`
- `task`

This boundary can later be replaced by a BMC Helix REST adapter without changing
the LangGraph node contract.

## SREBot

POST `/api/chat`:

```json
{
  "session_id": null,
  "incident_id": "INC-OPTIONAL",
  "question": "Did a recent change correlate with the NATS latency alert?"
}
```

For every turn SREBot reads:

- Bounded short-term conversation history.
- The stored compressed session summary.
- Similar incident episodes from PostgreSQL RAG.
- Current Dynatrace MCP evidence.
- Remedy records from the previous 24 hours.

The response metadata tells the UI which evidence sources were available. An MCP
failure degrades the answer transparently; it is never replaced with invented data.
