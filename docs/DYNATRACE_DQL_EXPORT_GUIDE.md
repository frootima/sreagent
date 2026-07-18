# Dynatrace DQL Export and Incident-Label Guide

This guide contains the Dynatrace Query Language (DQL) queries and export process needed to build a three-month evaluation dataset for SREAgent.

The queries assume Dynatrace Platform with Grail and DQL. For a Classic-only environment, use Metrics API v2 and Problems API v2 instead.

## 1. Permissions

Metric queries require:

```text
storage:metrics:read
storage:buckets:read
```

Problem and event queries normally require:

```text
storage:events:read
storage:buckets:read
```

Apply the tenant's normal bucket, security-context, and management-zone restrictions.

## 2. Discover the tenant-specific NATS metrics

The built-in CPU and memory keys are stable. RTT, pending data, throughput, errors, and NATS dimensions depend on the integration used by the tenant.

### 2.1 Find candidate metric keys

The `metrics` discovery command searches at most the most recent ten days.

```dql
metrics, from:-10d
| filter contains(lower(metric.key), "nats")
    or contains(lower(metric.key), "rtt")
    or contains(lower(metric.key), "latency")
    or contains(lower(metric.key), "pending")
    or contains(lower(metric.key), "availability")
    or contains(lower(metric.key), "throughput")
    or contains(lower(metric.key), "error")
| dedup metric.key
| fields metric.key
| sort metric.key
```

### 2.2 Inspect dimensions and series metadata

Run this for each candidate key and inspect every returned column:

```dql
metrics, from:-10d
| filter metric.key == "nats.endtoend.availability"
| limit 20
```

Before exporting, record:

```text
metric key
unit
metric type: gauge, count, counter, or rate
dimension names
host/service/stream/consumer relationship
expected value range
```

Replace these example placeholders throughout the guide:

| Placeholder | Replace with |
|---|---|
| `custom.nats.rtt` | Confirmed RTT metric key |
| `custom.nats.pending_bytes` | Confirmed pending metric key |
| `custom.nats.throughput` | Confirmed throughput metric key |
| `nats.stream` | Actual stream dimension, if present |
| `nats.consumer` | Actual consumer dimension, if present |

## 3. Export window and file format

Do not request 90 days at one-minute resolution in one `timeseries` query. Dynatrace limits a time series to 1,500 slots and can automatically increase an oversized query's interval.

Export one UTC day at a time:

```text
2026-04-18T00:00:00Z to 2026-04-19T00:00:00Z
2026-04-19T00:00:00Z to 2026-04-20T00:00:00Z
...
```

A complete day contains 1,440 one-minute measurements per series. With 14 hosts, expect approximately 20,160 flattened rows for each complete host metric day.

The current SREAgent loader expects one metric per file with these fields:

```text
dimension-1
series
unit
start
end
value
```

The following queries produce that format. After exporting all days, concatenate them with one header and deduplicate on `(dimension-1, start)`. Do not replace missing telemetry with zero.

## 4. CPU usage

The built-in key is `dt.host.cpu.usage`, measured in percent.

```dql
timeseries {
    metric_value = avg(dt.host.cpu.usage),
    sample_start = start(),
    sample_end = end()
},
by: {dt.entity.host},
interval: 1m,
from: "2026-04-18T00:00:00Z",
to: "2026-04-19T00:00:00Z"
| fieldsAdd host_name = entityName(dt.entity.host)
| fields export_row = record(
    host = host_name,
    series = "dt.host.cpu.usage",
    unit = "percent",
    start = sample_start[],
    end = sample_end[],
    value = metric_value[]
)
| expand export_row
| fields
    `dimension-1` = export_row[host],
    series = export_row[series],
    unit = export_row[unit],
    start = export_row[start],
    end = export_row[end],
    value = export_row[value]
```

Combine the daily files as `data/raw/cpu.csv`.

## 5. Memory usage

The built-in key is `dt.host.memory.usage`, measured in percent.

```dql
timeseries {
    metric_value = avg(dt.host.memory.usage),
    sample_start = start(),
    sample_end = end()
},
by: {dt.entity.host},
interval: 1m,
from: "2026-04-18T00:00:00Z",
to: "2026-04-19T00:00:00Z"
| fieldsAdd host_name = entityName(dt.entity.host)
| fields export_row = record(
    host = host_name,
    series = "dt.host.memory.usage",
    unit = "percent",
    start = sample_start[],
    end = sample_end[],
    value = metric_value[]
)
| expand export_row
| fields
    `dimension-1` = export_row[host],
    series = export_row[series],
    unit = export_row[unit],
    start = export_row[start],
    end = export_row[end],
    value = export_row[value]
```

Combine the daily files as `data/raw/memory.csv`.

## 6. NATS RTT

Replace `custom.nats.rtt` with the discovered key and `microsecond` with the confirmed unit.

```dql
timeseries {
    metric_value = avg(custom.nats.rtt),
    sample_start = start(),
    sample_end = end()
},
by: {dt.entity.host},
interval: 1m,
from: "2026-04-18T00:00:00Z",
to: "2026-04-19T00:00:00Z"
| fieldsAdd host_name = entityName(dt.entity.host)
| fields export_row = record(
    host = host_name,
    series = "custom.nats.rtt",
    unit = "microsecond",
    start = sample_start[],
    end = sample_end[],
    value = metric_value[]
)
| expand export_row
| fields
    `dimension-1` = export_row[host],
    series = export_row[series],
    unit = export_row[unit],
    start = export_row[start],
    end = export_row[end],
    value = export_row[value]
```

Combine the daily files as `data/raw/rtt.csv`.

If RTT is dimensioned by `dt.entity.service`, do not relabel the service as a host. Build a service-level model or create a verified service-to-host mapping.

### 6.1 Optional service-latency audit

Dynatrace's standard service response-time metric is measured in microseconds:

```dql
timeseries {
    rtt_avg = avg(dt.service.request.response_time),
    rtt_p95 = percentile(dt.service.request.response_time, 95),
    rtt_p99 = percentile(dt.service.request.response_time, 99),
    request_count = count(dt.service.request.response_time),
    sample_start = start()
},
by: {dt.entity.service},
interval: 1m,
from: "2026-04-18T00:00:00Z",
to: "2026-04-19T00:00:00Z"
```

This output is service-level and does not directly match the current host-level model.

## 7. NATS pending bytes or messages

First confirm whether `pending` means bytes, messages, or consumers. The template assumes a gauge averaged within each minute and summed across omitted consumer dimensions. Replace the key, unit, and dimensions.

```dql
timeseries {
    metric_value = sum(custom.nats.pending_bytes, rollup:avg),
    sample_start = start(),
    sample_end = end()
},
by: {dt.entity.host},
interval: 1m,
from: "2026-04-18T00:00:00Z",
to: "2026-04-19T00:00:00Z"
| fieldsAdd host_name = entityName(dt.entity.host)
| fields export_row = record(
    host = host_name,
    series = "custom.nats.pending_bytes",
    unit = "byte",
    start = sample_start[],
    end = sample_end[],
    value = metric_value[]
)
| expand export_row
| fields
    `dimension-1` = export_row[host],
    series = export_row[series],
    unit = export_row[unit],
    start = export_row[start],
    end = export_row[end],
    value = export_row[value]
```

Combine the daily files as `data/raw/pending_bytes.csv`.

Keep a separate consumer-level audit when stream and consumer dimensions exist:

```dql
timeseries {
    pending_avg = avg(custom.nats.pending_bytes),
    pending_max = max(custom.nats.pending_bytes),
    sample_start = start()
},
by: {
    dt.entity.host,
    nats.stream,
    nats.consumer
},
interval: 1m,
from: "2026-04-18T00:00:00Z",
to: "2026-04-19T00:00:00Z"
```

Replace the example dimension names with the actual names. Do not join consumer-level data to host metrics until the relationship is verified.

The current sample initially described as pending bytes contains `nats.endtoend.availability`; it is a label source, not real pending data.

## 8. NATS throughput

Use `avg` if the metric already represents a rate, `sum` for per-interval counts, and rate conversion for a cumulative monotonic counter. The following template assumes an existing per-second rate.

```dql
timeseries {
    metric_value = avg(custom.nats.throughput),
    sample_start = start(),
    sample_end = end()
},
by: {dt.entity.host},
interval: 1m,
from: "2026-04-18T00:00:00Z",
to: "2026-04-19T00:00:00Z"
| fieldsAdd host_name = entityName(dt.entity.host)
| fields export_row = record(
    host = host_name,
    series = "custom.nats.throughput",
    unit = "per_second",
    start = sample_start[],
    end = sample_end[],
    value = metric_value[]
)
| expand export_row
| fields
    `dimension-1` = export_row[host],
    series = export_row[series],
    unit = export_row[unit],
    start = export_row[start],
    end = export_row[end],
    value = export_row[value]
```

Combine the daily files as `data/raw/throughput.csv`. Do not use this query unchanged for a cumulative counter.

## 9. NATS end-to-end availability

Availability is the current supervised label source and must not be included among model features.

```dql
timeseries {
    metric_value = avg(nats.endtoend.availability),
    sample_start = start(),
    sample_end = end()
},
interval: 1m,
from: "2026-04-18T00:00:00Z",
to: "2026-04-19T00:00:00Z"
| fields export_row = record(
    host = "__global__",
    series = "nats.endtoend.availability",
    unit = "ratio",
    start = sample_start[],
    end = sample_end[],
    value = metric_value[]
)
| expand export_row
| fields
    `dimension-1` = export_row[host],
    series = export_row[series],
    unit = export_row[unit],
    start = export_row[start],
    end = export_row[end],
    value = export_row[value]
```

Combine the daily files as `data/raw/availability.csv`.

Current label rule:

```text
availability < 0.999  -> degraded = 1
availability >= 0.999 -> healthy = 0
availability missing  -> unknown; exclude from supervised training
```

Never replace missing availability with `1`.

## 10. Recommended supplementary telemetry

| Metric | Grail key or source | Aggregation | Purpose |
|---|---|---|---|
| CPU IO wait | `dt.host.cpu.iowait` | Average and maximum | Kernel/storage pressure |
| Five-minute load | `dt.host.cpu.load5m` | Average and maximum | Sustained demand |
| Memory available | `dt.host.memory.avail.percent` | Minimum and average | Memory exhaustion |
| Host availability | `dt.host.availability` | Minimum/average | Host outage evidence |
| Packet drops | `dt.host.net.nic.packets.dropped_rx`, `dt.host.net.nic.packets.dropped_tx` | Sum | Network degradation |
| NATS errors/timeouts | Tenant-specific | Sum | Failure evidence |
| Process/pod restarts | Tenant-specific or built-in | Sum | Runtime instability |

Adding telemetry changes the feature schema and requires model retraining.

## 11. Dynatrace problem-label export

Dynatrace stores multiple updates for a problem. Keep the latest update for each stable `event.id` and exclude duplicates.

```dql
fetch dt.davis.problems,
    from: now()-90d,
    to: now()
| dedup event.id, sort: {timestamp desc}
| filter not(coalesce(dt.davis.is_duplicate, false))
| fields
    incident_id = event.id,
    display_id,
    title = event.name,
    description = event.description,
    start_time = event.start,
    end_time = event.end,
    status = event.status,
    category = event.category,
    severity = event.severity,
    impact_levels = dt.davis.impact_level,
    affected_users = dt.davis.affected_users_count,
    affected_entities = smartscape.affected_entities,
    related_entities = smartscape.related_entities,
    root_cause_entity = root_cause.smartscape_entity,
    under_maintenance = maintenance.is_under_maintenance,
    resolved_duration = resolved_problem_duration,
    supporting_event_ids = dt.davis.event_ids
```

Save as `data/labels/dynatrace_problems.csv`.

| Field | Meaning |
|---|---|
| `event.id` | Stable problem identifier across refreshes |
| `display_id` | Human-readable problem ID |
| `event.start`, `event.end` | Problem window |
| `event.category` | Availability, error, slowdown, resource contention, custom alert, and related categories |
| `event.severity` | 1 is most severe; 5 is least severe |
| `dt.davis.impact_level` | Application, service, infrastructure, environment, or synthetic impact |
| `smartscape.affected_entities` | Directly affected entities |
| `root_cause.smartscape_entity` | Dynatrace-selected likely root-cause entity |
| `maintenance.is_under_maintenance` | Maintenance-window indicator |

Treat the Dynatrace root cause as an automated hypothesis, separate from an operator-confirmed root cause.

### 11.1 One row per affected entity

```dql
fetch dt.davis.problems,
    from: now()-90d,
    to: now()
| dedup event.id, sort: {timestamp desc}
| filter not(coalesce(dt.davis.is_duplicate, false))
| expand affected_entity = smartscape.affected_entities
| fields
    incident_id = event.id,
    display_id,
    title = event.name,
    start_time = event.start,
    end_time = event.end,
    status = event.status,
    category = event.category,
    severity = event.severity,
    impact_levels = dt.davis.impact_level,
    affected_entity_id = affected_entity[id],
    affected_entity_name = affected_entity[name],
    affected_entity_type = affected_entity[type],
    root_cause_id = root_cause.smartscape_entity[id],
    root_cause_name = root_cause.smartscape_entity[name],
    root_cause_type = root_cause.smartscape_entity[type],
    under_maintenance = maintenance.is_under_maintenance
```

Save as `data/labels/dynatrace_problem_entities.csv`.

If `smartscape.affected_entities` is unavailable, `affected_entity_ids` is a temporary fallback. It is deprecated for new integrations.

## 12. Supporting Davis events

```dql
fetch dt.davis.events,
    from: now()-90d,
    to: now()
| dedup event.id, sort: {timestamp desc}
| fields
    event_id = event.id,
    event_name = event.name,
    event_type = event.type,
    category = event.category,
    provider = event.provider,
    description = event.description,
    start_time = event.start,
    end_time = event.end,
    status = event.status,
    severity = event.severity,
    source_entity_id = dt.source_entity,
    source_entity_type = dt.source_entity.type,
    impact_level = dt.davis.impact_level,
    root_cause_relevant = dt.davis.is_rootcause_relevant,
    under_maintenance = maintenance.is_under_maintenance,
    source_query = dt.query
```

Save as `data/labels/dynatrace_events.csv`. Supporting events provide detailed availability, saturation, slowdown, process-crash, custom-alert, and change evidence.

## 13. Problem annotations and ticket links

```dql
fetch dt.davis.events.snapshots,
    from: now()-90d,
    to: now()
| filter event.type == "CUSTOM_ANNOTATION"
| filter isNotNull(annotation.problem_ids)
    and isNotNull(annotation.id)
| dedup annotation.id, sort: {event.start desc}
| filter isNotNull(event.description)
| fields
    annotation_id = annotation.id,
    problem_ids = annotation.problem_ids,
    source = annotation.source,
    title = event.name,
    description = event.description,
    annotation_time = event.start,
    ticket_url = annotation.url
```

Save as `data/labels/dynatrace_problem_annotations.csv`. An annotation is review evidence, not automatically a confirmed root-cause label.

## 14. Practical incident-label schema

After joining Problems, affected entities, supporting events, NATS availability, deployments, and ticket outcomes, create one record per incident and affected entity:

```text
incident_id
display_id
start_time
end_time
status
title
category
severity
impact_levels

affected_entity_id
affected_entity_name
affected_entity_type

dynatrace_root_cause_id
dynatrace_root_cause_name
dynatrace_root_cause_type

minimum_nats_availability
degraded_minutes
affected_users
under_maintenance
deployment_nearby

ticket_id
ticket_url
operator_confirmed
confirmed_root_cause
confirmed_affected_entity
review_notes
```

Example:

```json
{
  "incident_id": "problem-event-id",
  "display_id": "P-12345678",
  "start_time": "2026-05-10T14:22:00Z",
  "end_time": "2026-05-10T14:31:00Z",
  "status": "CLOSED",
  "category": "AVAILABILITY",
  "severity": 2,
  "affected_entity_id": "HOST-ABC123",
  "affected_entity_name": "nats-host-01",
  "affected_entity_type": "host",
  "minimum_nats_availability": 0.928571429,
  "degraded_minutes": 4,
  "dynatrace_root_cause_name": "nats-host-01",
  "operator_confirmed": true,
  "confirmed_root_cause": "slow_consumer",
  "under_maintenance": false,
  "deployment_nearby": false
}
```

## 15. Per-minute training table and labels

Recommended joined columns:

```text
timestamp
host_id
host_name
cpu
memory
rtt
pending_bytes
throughput
errors
restarts
incident_id
availability
degraded_label
minutes_until_degradation
data_split
```

Label rules:

```text
degraded_label = 1 for confirmed affected entities and incident times
degraded_label = 0 for reviewed healthy periods
degraded_label = null when the operational outcome is uncertain
```

Do not mark every host as degraded solely because a global availability metric dropped. If affected hosts are unknown, use a service/global model or mark the host-level label as uncertain.

Availability creates the target and must be excluded from model features.

For a five-minute early-warning model, telemetry at `t` is labeled according to the outcome at `t + 5 minutes`:

```text
Feature timestamp:  14:17
Incident begins:    14:22
Prediction horizon: 5 minutes
Label at 14:17:     1
```

## 16. Chronological evaluation

An initial three-month split can be:

```text
First 8 weeks -> training
Next 2 weeks  -> validation and threshold selection
Final 2 weeks -> untouched test period
```

Adjust boundaries so every complete incident belongs to one split. Never place adjacent minutes from the same incident in different splits.

Evaluate PR-AUC, precision, recall, incident-level recall, false alerts per day, detection lead time, alert duration, and performance by incident type. Ordinary accuracy is misleading because healthy minutes greatly outnumber incident minutes.

## 17. Validation checklist

For each daily metric export:

```text
[ ] UTC timestamps
[ ] exactly one-minute cadence
[ ] confirmed metric key and unit
[ ] expected entity dimensions
[ ] expected rows per entity and day
[ ] no duplicate entity/start records
[ ] no silent zero-filling
[ ] no unexpected interval rollup
[ ] no truncated CSV result
```

For labels:

```text
[ ] stable problem ID
[ ] valid start/end times
[ ] maintenance marked
[ ] affected entities reviewed
[ ] Dynatrace root cause kept separate from confirmed root cause
[ ] NATS availability joined over the same interval
[ ] ticket/operator confirmation retained
[ ] no incident crosses evaluation splits
```

## 18. Recommended output layout

```text
data/
    raw/
        cpu.csv
        memory.csv
        rtt.csv
        pending_bytes.csv
        throughput.csv
        availability.csv
    labels/
        dynatrace_problems.csv
        dynatrace_problem_entities.csv
        dynatrace_events.csv
        dynatrace_problem_annotations.csv
        confirmed_incidents.csv
```

The repository currently ignores `data/raw/`. Ensure label and generated training exports are also protected before storing internal hostnames, descriptions, or ticket references.

## 19. Official references

- [DQL metric commands](https://docs.dynatrace.com/docs/platform/grail/dynatrace-query-language/commands/metric-commands)
- [Dynatrace host metrics](https://docs.dynatrace.com/docs/observe/infrastructure-observability/hosts/reference/metrics)
- [DQL iterative expressions](https://docs.dynatrace.com/docs/platform/grail/dynatrace-query-language/operators)
- [DQL structuring commands](https://docs.dynatrace.com/docs/platform/grail/dynatrace-query-language/commands/structuring-commands)
- [Davis problem and event semantic dictionary](https://docs.dynatrace.com/docs/semantic-dictionary/model/davis)
- [Dynatrace Intelligence DQL examples](https://docs.dynatrace.com/docs/dynatrace-intelligence/use-cases/dynatrace-intelligence-dql-examples)
- [Problems API v2](https://docs.dynatrace.com/docs/dynatrace-api/environment-api/problems-v2/problems/get-problems-list)
