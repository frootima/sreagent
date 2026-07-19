"""LLM boundary for RCA summaries; local fallback is deterministic and safe."""
from __future__ import annotations
import os
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

def summarize_rca(alert: dict, remedy: dict, dynatrace: dict) -> str:
    provider = os.getenv("SREAGENT_LLM_PROVIDER", "local")
    # Keep prompts compact: only evidence fields enter the model boundary.
    evidence = {"alert": alert, "changes": remedy.get("changes", []), "incidents": remedy.get("incidents", []), "metrics": dynatrace.get("metrics", {}), "window": dynatrace.get("window", "15m")}
    if provider == "local":
        return f"Observed alert on {alert.get('host','unknown')}; metrics={dynatrace.get('metrics',{})}; recent Remedy changes={len(remedy.get('changes',[]))}. This is evidence, not a confirmed causal diagnosis."
    if provider == "groq":
        from groq import Groq
        client = Groq(api_key=os.environ["GROQ_API_KEY"])
        prompt = "Summarize this SRE alert using only the supplied evidence. State uncertainty and do not recommend automatic remediation. Evidence: " + str(evidence)
        response = client.chat.completions.create(model=os.getenv("GROQ_MODEL", "llama-3.1-8b-instant"), messages=[{"role":"system","content":"You are an evidence-only SRE RCA analyst."},{"role":"user","content":prompt}], temperature=0.1, max_tokens=600)
        return response.choices[0].message.content or "No summary returned."
    # Integrate Bedrock/OpenAI here; never allow the LLM to execute tools.
    raise RuntimeError(f"LLM provider '{provider}' is configured but no adapter is installed")
