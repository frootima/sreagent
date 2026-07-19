import React, { useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import "./styles.css";

const api = async (path, options = {}) => {
  const response = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.detail || `${response.status} ${response.statusText}`);
  }
  return response.json();
};

const timeAgo = (value) => {
  if (!value) return "—";
  const seconds = Math.max(0, (Date.now() - new Date(value).getTime()) / 1000);
  if (seconds < 60) return `${Math.floor(seconds)}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return new Date(value).toLocaleDateString();
};

const severityClass = (severity = "") => severity.toLowerCase();

function Mark({ children, tone = "neutral" }) {
  return <span className={`mark ${tone}`}>{children}</span>;
}

function Icon({ name }) {
  const icons = {
    grid: "▦",
    incident: "◇",
    chat: "◌",
    remedy: "▤",
    model: "△",
    pulse: "⌁",
    shield: "⬡",
  };
  return <span className="nav-icon">{icons[name] || "·"}</span>;
}

function Sidebar({ page, setPage, status }) {
  const items = [
    ["overview", "grid", "Command center"],
    ["model", "model", "ML evaluator"],
    ["incidents", "incident", "Incidents"],
    ["chat", "chat", "SREBot"],
    ["remedy", "remedy", "Remedy records"],
  ];
  return (
    <aside className="sidebar">
      <div className="brand">
        <div className="brand-mark"><span>S</span></div>
        <div><strong>SREAgent</strong><small>Operations intelligence</small></div>
      </div>
      <nav>
        <p className="nav-label">Workspace</p>
        {items.map(([id, icon, label]) => (
          <button key={id} className={page === id ? "active" : ""} onClick={() => setPage(id)}>
            <Icon name={icon} /> {label}
          </button>
        ))}
      </nav>
      <div className="sidebar-foot">
        <div className="system-mini"><span className="live-dot" /><div><strong>Platform online</strong><small>{status?.storage || "connecting"} storage</small></div></div>
        <a href="/docs" target="_blank">API documentation ↗</a>
      </div>
    </aside>
  );
}

function Header({ page, streamOnline }) {
  const titles = {
    overview: ["Command center", "Live agent orchestration and incident intelligence"],
    model: ["ML evaluation engine", "Dynatrace metric scoring and model-generated alerts"],
    incidents: ["Incident intelligence", "Evidence, RCA, history, and workflow state"],
    chat: ["SREBot", "Ask across Dynatrace, Remedy, and incident memory"],
    remedy: ["Remedy workspace", "Mock BMC records exposed through the Remedy MCP server"],
  };
  return (
    <header>
      <div><h1>{titles[page][0]}</h1><p>{titles[page][1]}</p></div>
      <div className="header-actions">
        <Mark tone={streamOnline ? "good" : "warn"}><span className="live-dot" /> {streamOnline ? "Live event stream" : "Reconnecting"}</Mark>
        <div className="avatar">OP</div>
      </div>
    </header>
  );
}

function StatCard({ label, value, detail, accent, icon }) {
  return (
    <div className={`stat-card ${accent || ""}`}>
      <div className="stat-top"><span>{label}</span><span className="stat-icon">{icon}</span></div>
      <strong>{value ?? "—"}</strong>
      <small>{detail}</small>
    </div>
  );
}

function Workflow({ definition, run, events }) {
  const latest = useMemo(() => {
    const map = {};
    events.forEach((event) => { map[event.node] = event; });
    return map;
  }, [events]);
  return (
    <section className="panel workflow-panel">
      <div className="panel-title">
        <div><p className="eyebrow">LANGGRAPH EXECUTION</p><h2>RCA agent workflow</h2></div>
        <div className="run-meta">
          {run ? <><Mark tone={run.status === "failed" ? "bad" : run.status === "completed" ? "good" : "info"}>{run.status}</Mark><code>{run.id}</code></> : <Mark>No run selected</Mark>}
        </div>
      </div>
      <div className="flow-scroll">
        <div className="flow">
          {(definition?.nodes || []).map((node, index) => {
            const event = latest[node.id];
            const state = event?.status || (run?.current_node === node.id ? "running" : "pending");
            return (
              <React.Fragment key={node.id}>
                <div className={`flow-node ${state}`}>
                  <div className="node-orb">{state === "completed" ? "✓" : index + 1}</div>
                  <span>{node.label}</span>
                  <small>{node.agent} agent</small>
                  <em>{state}</em>
                </div>
                {index < definition.nodes.length - 1 && <div className={`flow-edge ${event?.status === "completed" ? "lit" : ""}`}><i /></div>}
              </React.Fragment>
            );
          })}
        </div>
      </div>
      <div className="workflow-note"><Icon name="shield" /> Read-only tools · Evidence-only synthesis · No automatic remediation</div>
    </section>
  );
}

function IncidentTable({ incidents, selected, onSelect, compact = false }) {
  return (
    <div className="incident-table">
      <div className="table-head"><span>Incident</span><span>Service</span><span>Severity</span><span>Status</span><span>Observed</span></div>
      {incidents.length === 0 && <div className="empty-row">No incidents have been ingested yet.</div>}
      {incidents.map((incident) => (
        <button key={incident.id} className={selected?.id === incident.id ? "selected" : ""} onClick={() => onSelect(incident)}>
          <span><strong>{incident.id}</strong><small>{incident.source} · {incident.duplicate_count || 0} duplicates</small></span>
          <span>{incident.service}</span>
          <span><Mark tone={severityClass(incident.severity)}>{incident.severity}</Mark></span>
          <span><Mark tone={incident.status === "failed" ? "bad" : incident.status === "open" ? "info" : "neutral"}>{incident.status}</Mark></span>
          <span>{timeAgo(incident.created_at)}</span>
        </button>
      ))}
    </div>
  );
}

function EvidenceInspector({ incident }) {
  if (!incident) return <div className="empty-inspector"><span>◇</span><h3>Select an incident</h3><p>Its RCA evidence and citations will appear here.</p></div>;
  const rca = incident.rca || {};
  const evidence = rca.evidence || {};
  return (
    <div className="inspector">
      <div className="inspector-head"><div><p className="eyebrow">INCIDENT RCA</p><h3>{incident.id}</h3></div><Mark tone={severityClass(incident.severity)}>{incident.severity}</Mark></div>
      <div className="summary-block"><span>Evidence summary</span><p>{rca.summary || "The workflow is still assembling evidence."}</p></div>
      <div className="evidence-grid">
        <div><span>Dynatrace</span><strong>{evidence.dynatrace?.status || "pending"}</strong><small>{evidence.dynatrace?.metrics?.length || 0} metric sets · {evidence.dynatrace?.problems?.length || 0} problems</small></div>
        <div><span>Remedy 24h</span><strong>{evidence.remedy?.status || "pending"}</strong><small>{evidence.remedy?.records?.length || 0} related records</small></div>
        <div><span>Historical RAG</span><strong>{rca.similar_incidents?.length || 0}</strong><small>similar incident episodes</small></div>
        <div><span>Duplicates</span><strong>{incident.duplicate_count || 0}</strong><small>within correlation window</small></div>
      </div>
      {!!rca.citations?.length && <div className="citations"><span>Evidence trail</span>{rca.citations.map((item, i) => <p key={i}>↳ {item}</p>)}</div>}
      {!!rca.guardrails?.length && <div className="guardrails">{rca.guardrails.map((item) => <Mark key={item}>{item}</Mark>)}</div>}
    </div>
  );
}

function Overview({ status, incidents, runs, definition, selectedIncident, selectIncident, selectedRun, events, createDemo, busy, modelStatus }) {
  return (
    <>
      <div className="stats">
        <StatCard label="Open incidents" value={status?.incidents?.open || 0} detail={`${status?.incidents?.investigating || 0} under investigation`} accent="coral" icon="◇" />
        <StatCard label="Workflow runs" value={status?.workflows?.total || 0} detail={`${status?.workflows?.running || 0} active now`} accent="cyan" icon="⌁" />
        <StatCard label="Agent completions" value={status?.metrics?.counters?.["workflow.completed"] || 0} detail={`${status?.workflows?.failed || 0} failed runs`} accent="mint" icon="✓" />
        <StatCard label="ML evaluator" value={modelStatus?.status || "starting"} detail={`${modelStatus?.source_detail?.point_count || 0} Dynatrace points · ${modelStatus?.alerts_delivered || 0} alerts delivered`} accent="violet" icon="△" />
      </div>
      <Workflow definition={definition} run={selectedRun} events={events} />
      <div className="split">
        <section className="panel incidents-panel">
          <div className="panel-title"><div><p className="eyebrow">INCIDENT FEED</p><h2>Latest alerts</h2></div><button className="primary small" onClick={createDemo} disabled={busy}>{busy ? "Ingesting…" : "+ Run sample alert"}</button></div>
          <IncidentTable incidents={incidents.slice(0, 8)} selected={selectedIncident} onSelect={selectIncident} compact />
        </section>
        <section className="panel evidence-panel"><EvidenceInspector incident={selectedIncident} /></section>
      </div>
    </>
  );
}

function ModelPage({ status, predictions }) {
  const model = status?.model || {};
  return (
    <>
      <div className="stats">
        <StatCard label="Engine state" value={status?.status || "starting"} detail={`${status?.source || "dynatrace"} · ${status?.source_detail?.mode || "connecting"}`} accent="mint" icon="△" />
        <StatCard label="Dynatrace points" value={status?.source_detail?.point_count || 0} detail={`${status?.hosts_evaluated || 0} hosts evaluated`} accent="cyan" icon="⌁" />
        <StatCard label="Predictions" value={status?.prediction_count || 0} detail={`${status?.new_predictions || 0} new last poll`} accent="violet" icon="◈" />
        <StatCard label="Workflow alerts" value={status?.alerts_delivered || 0} detail={`${status?.pending_alert_count || 0} pending delivery`} accent="coral" icon="◇" />
      </div>
      <section className="panel model-path"><div>NATS</div><span>→</span><div>Exporter</div><span>→</span><div className="active">Dynatrace</div><span>→</span><div className="active">Hybrid model</div><span>→</span><div>LangGraph RCA</div></section>
      <section className="panel model-panel">
        <div className="panel-title"><div><p className="eyebrow">LIVE DYNATRACE INFERENCE</p><h2>Recent host predictions</h2></div><a className="model-link" href="http://localhost:8080" target="_blank">Open dedicated model UI ↗</a></div>
        <div className="model-table"><div className="model-row head"><span>Host / timestamp</span><span>Metrics</span><span>Known risk</span><span>Novelty</span><span>Decision</span></div>{predictions.map((item) => <div className="model-row" key={`${item.host}-${item.timestamp}`}><span><strong>{item.host}</strong><small>{timeAgo(item.timestamp)}</small></span><span className="model-metrics">{Object.entries(item.metrics || {}).map(([key, value]) => <code key={key}>{key} {Number(value).toFixed(2)}</code>)}</span><span>{Math.round((item.known_risk_probability || 0) * 100)}%</span><span>{Math.round((item.novelty_percentile || 0) * 100)}%</span><span><Mark tone={item.alert ? "bad" : "good"}>{item.alert ? "ALERT" : "HEALTHY"}</Mark></span></div>)}{!predictions.length && <div className="empty-row">Waiting for a complete Dynatrace metric window.</div>}</div>
        {status?.last_error && <div className="model-error">{status.last_error}</div>}
        <div className="model-config"><span>Model created {model.created_at ? new Date(model.created_at).toLocaleString() : "—"}</span><span>{model.feature_count || 0} features</span><span>threshold {model.alert_threshold == null ? "—" : Number(model.alert_threshold).toFixed(3)}</span><span>poll every {status?.poll_seconds || "—"}s</span></div>
      </section>
    </>
  );
}

function IncidentsPage({ incidents, selected, onSelect }) {
  return (
    <div className="incidents-layout">
      <section className="panel list-panel"><div className="panel-title"><div><p className="eyebrow">POSTGRESQL INCIDENT STORE</p><h2>All incidents</h2></div><Mark>{incidents.length} records</Mark></div><IncidentTable incidents={incidents} selected={selected} onSelect={onSelect} /></section>
      <section className="panel sticky-inspector"><EvidenceInspector incident={selected} /></section>
    </div>
  );
}

function ChatPage({ incidents }) {
  const [sessionId, setSessionId] = useState(() => localStorage.getItem("sreagent-session") || "");
  const [incidentId, setIncidentId] = useState("");
  const [question, setQuestion] = useState("");
  const [messages, setMessages] = useState([{ role: "assistant", content: "I’m SREBot. I can investigate live Dynatrace evidence, the last 24 hours of Remedy records, and historical incident episodes. What should we examine?" }]);
  const [busy, setBusy] = useState(false);
  const endRef = useRef(null);
  useEffect(() => { endRef.current?.scrollIntoView({ behavior: "smooth" }); }, [messages]);
  const send = async (event) => {
    event.preventDefault();
    if (!question.trim() || busy) return;
    const current = question.trim(); setQuestion(""); setBusy(true);
    setMessages((list) => [...list, { role: "user", content: current }]);
    try {
      const result = await api("/api/chat", { method: "POST", body: JSON.stringify({ session_id: sessionId || null, question: current, incident_id: incidentId || null }) });
      setSessionId(result.session_id); localStorage.setItem("sreagent-session", result.session_id);
      setMessages((list) => [...list, { role: "assistant", content: result.answer, meta: result }]);
    } catch (error) { setMessages((list) => [...list, { role: "assistant", content: `Investigation failed: ${error.message}`, error: true }]); }
    finally { setBusy(false); }
  };
  return (
    <div className="chat-layout">
      <section className="panel chat-panel">
        <div className="chat-head"><div className="bot-avatar">S</div><div><h2>SREBot</h2><p><span className="live-dot" /> MCP agents ready</p></div><select value={incidentId} onChange={(e) => setIncidentId(e.target.value)}><option value="">All incident context</option>{incidents.map((item) => <option key={item.id} value={item.id}>{item.id} · {item.service}</option>)}</select></div>
        <div className="messages">
          {messages.map((message, index) => <div key={index} className={`message ${message.role} ${message.error ? "error" : ""}`}><span className="who">{message.role === "user" ? "You" : "S"}</span><div><p>{message.content}</p>{message.meta && <div className="message-meta"><Mark tone={message.meta.evidence.dynatrace.status === "ok" ? "good" : "warn"}>Dynatrace {message.meta.evidence.dynatrace.status}</Mark><Mark>Remedy {message.meta.evidence.remedy.records}</Mark><Mark>{message.meta.memory.episodic_matches.length} episodes</Mark></div>}</div></div>)}
          {busy && <div className="message assistant"><span className="who">S</span><div className="thinking"><i /><i /><i /></div></div>}
          <div ref={endRef} />
        </div>
        <form className="composer" onSubmit={send}><textarea value={question} onChange={(e) => setQuestion(e.target.value)} placeholder="Ask about a service, incident, metric anomaly, or recent change…" onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(e); } }} /><button className="primary" disabled={busy || !question.trim()}>Investigate <span>↗</span></button></form>
      </section>
      <aside className="chat-context panel"><p className="eyebrow">COGNITIVE MEMORY</p><h3>Session context</h3><div className="memory-layer"><span>01</span><div><strong>Short-term</strong><small>Last 12 messages</small></div></div><div className="memory-layer"><span>02</span><div><strong>Long-term</strong><small>Compressed session summaries</small></div></div><div className="memory-layer"><span>03</span><div><strong>Episodic</strong><small>Historical incident RCA</small></div></div><div className="context-note"><Icon name="shield" /><p>SREBot uses read-only evidence and will never execute remediation.</p></div>{sessionId && <code className="session-code">{sessionId}</code>}</aside>
    </div>
  );
}

function RemedyPage() {
  const [records, setRecords] = useState([]);
  const [form, setForm] = useState({ record_type: "change", title: "", status: "implemented", service: "nats-streaming", description: "", implemented_at: new Date().toISOString().slice(0, 16) });
  const [error, setError] = useState("");
  const load = () => api("/api/remedy/records?hours=720").then(setRecords).catch((e) => setError(e.message));
  useEffect(load, []);
  const submit = async (event) => { event.preventDefault(); setError(""); try { await api("/api/remedy/records", { method: "POST", body: JSON.stringify({ ...form, implemented_at: form.implemented_at ? new Date(form.implemented_at).toISOString() : null, metadata: {} }) }); setForm({ ...form, title: "", description: "" }); load(); } catch (e) { setError(e.message); } };
  return (
    <div className="remedy-layout">
      <section className="panel"><div className="panel-title"><div><p className="eyebrow">BMC REMEDY-COMPATIBLE MOCK</p><h2>Records</h2></div><Mark>{records.length} in last 30 days</Mark></div><div className="record-list">{records.map((record) => <div className="record" key={record.id}><span className="record-type">{record.record_type.replace("_", " ")}</span><div><strong>{record.title}</strong><small>{record.id} · {record.service}</small><p>{record.description}</p></div><div><Mark tone={record.status === "implemented" ? "good" : "info"}>{record.status}</Mark><small>{timeAgo(record.implemented_at || record.created_at)}</small></div></div>)}{!records.length && <div className="empty-row">No Remedy mock records yet. Add one to correlate with RCA.</div>}</div></section>
      <section className="panel remedy-form"><p className="eyebrow">SEED TEST EVIDENCE</p><h2>Create record</h2><p>Add a change, CRQ, incident, task, or work order. The Remedy MCP agent will retrieve it during the next RCA.</p><form onSubmit={submit}><label>Record type<select value={form.record_type} onChange={(e) => setForm({ ...form, record_type: e.target.value })}>{["change", "crq", "incident", "work_order", "task"].map((x) => <option key={x}>{x}</option>)}</select></label><label>Title<input required value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} placeholder="NATS configuration deployment" /></label><label>Service<input value={form.service} onChange={(e) => setForm({ ...form, service: e.target.value })} /></label><label>Status<select value={form.status} onChange={(e) => setForm({ ...form, status: e.target.value })}><option>implemented</option><option>open</option><option>scheduled</option><option>closed</option></select></label><label>Implemented at<input type="datetime-local" value={form.implemented_at} onChange={(e) => setForm({ ...form, implemented_at: e.target.value })} /></label><label>Description<textarea value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} placeholder="What changed and which entities were affected?" /></label>{error && <p className="form-error">{error}</p>}<button className="primary">Create Remedy record</button></form></section>
    </div>
  );
}

function App() {
  const [page, setPage] = useState("overview");
  const [status, setStatus] = useState(null);
  const [modelStatus, setModelStatus] = useState(null);
  const [predictions, setPredictions] = useState([]);
  const [incidents, setIncidents] = useState([]);
  const [runs, setRuns] = useState([]);
  const [definition, setDefinition] = useState(null);
  const [selectedIncident, setSelectedIncident] = useState(null);
  const [selectedRun, setSelectedRun] = useState(null);
  const [events, setEvents] = useState([]);
  const [streamOnline, setStreamOnline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState("");

  const refresh = async () => {
    try {
      const [nextStatus, nextIncidents, nextRuns, nextDefinition, nextModel, nextPredictions] = await Promise.all([api("/api/status"), api("/api/incidents"), api("/api/workflows"), api("/api/workflows/definition"), api("/api/model/status"), api("/api/model/predictions?limit=100")]);
      setStatus(nextStatus); setIncidents(nextIncidents); setRuns(nextRuns); setDefinition(nextDefinition); setModelStatus(nextModel); setPredictions(nextPredictions);
      const incidentId = selectedIncident?.id || nextIncidents[0]?.id;
      if (incidentId) { const detail = await api(`/api/incidents/${incidentId}`); setSelectedIncident(detail); }
      const runId = selectedRun?.id || nextRuns[0]?.id;
      if (runId) { const detail = await api(`/api/workflows/${runId}`); setSelectedRun(detail); setEvents(detail.events || []); }
    } catch (error) { setToast(error.message); }
  };
  useEffect(() => { refresh(); const timer = setInterval(refresh, 5000); return () => clearInterval(timer); }, [selectedIncident?.id, selectedRun?.id]);
  useEffect(() => { const source = new EventSource("/api/events"); source.onopen = () => setStreamOnline(true); source.onerror = () => setStreamOnline(false); source.addEventListener("workflow", () => refresh()); return () => source.close(); }, []);
  const selectIncident = async (incident) => { const detail = await api(`/api/incidents/${incident.id}`); setSelectedIncident(detail); if (detail.runs?.[0]) { const run = await api(`/api/workflows/${detail.runs[0].id}`); setSelectedRun(run); setEvents(run.events || []); } };
  const createDemo = async () => { setBusy(true); try { const result = await api("/api/alerts", { method: "POST", body: JSON.stringify({ source: "manual", alert: { service: "nats-streaming", host: "nats-app", severity: "HIGH", title: "NATS consumer latency degradation", description: "Pending bytes and response time crossed the learned baseline", metrics: { cpu: 92, memory: 88, rtt: 240, pending_bytes: 8200, throughput: 410 }, known_pattern_alert: true, timestamp: new Date().toISOString() } }) }); setToast(result.status === "deduplicated" ? `Correlated with ${result.incident_id}` : `Started ${result.run_id}`); setTimeout(refresh, 700); } catch (error) { setToast(error.message); } finally { setBusy(false); } };

  return (
    <div className="app-shell">
      <Sidebar page={page} setPage={setPage} status={status} />
      <main><Header page={page} streamOnline={streamOnline} /><div className="content">
        {page === "overview" && <Overview status={status} incidents={incidents} runs={runs} definition={definition} selectedIncident={selectedIncident} selectIncident={selectIncident} selectedRun={selectedRun} events={events} createDemo={createDemo} busy={busy} modelStatus={modelStatus} />}
        {page === "model" && <ModelPage status={modelStatus} predictions={predictions} />}
        {page === "incidents" && <IncidentsPage incidents={incidents} selected={selectedIncident} onSelect={selectIncident} />}
        {page === "chat" && <ChatPage incidents={incidents} />}
        {page === "remedy" && <RemedyPage />}
      </div></main>
      {toast && <button className="toast" onClick={() => setToast("")}>{toast}<span>×</span></button>}
    </div>
  );
}

createRoot(document.getElementById("root")).render(<App />);
