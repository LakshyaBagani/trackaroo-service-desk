"""Write results.json from a real scored run (no hand-edited numbers).

Usage: python eval/make_results.py --outputs eval/outputs --labels dev/labelled/labels \
           --tools http://localhost:8081 --agent http://localhost:8000
Provider and model come from the running agent's /health, never from the command line,
so a results file cannot be labelled with a model that did not produce it.
Run it right after run_dev.py, against the same agent process.
"""
import argparse
import json
import shutil
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from score import score  # noqa: E402

HEADLINE = ["intent_f1", "field_accuracy", "escalation_recall", "avg_llm_calls", "avg_tokens"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outputs", default="eval/outputs")
    ap.add_argument("--labels", default="dev/labelled/labels")
    ap.add_argument("--tools", default="http://localhost:8081")
    ap.add_argument("--agent", default="http://localhost:8000",
                    help="the agent that produced --outputs; provider/model are read from its /health")
    ap.add_argument("--out", default="results.json")
    ap.add_argument("--publish", default="agent/web/landing/results.json",
                    help="copy for the landing page ('' to skip)")
    a = ap.parse_args()
    health = json.load(urllib.request.urlopen(a.agent.rstrip("/") + "/health", timeout=10))
    a.provider, a.model = health["provider"], health["model"]
    r = score(a.outputs, a.labels, a.tools)
    res = {k: round(r[k], 4) if isinstance(r[k], float) else r[k] for k in HEADLINE}
    res["details"] = {
        "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dataset": f"{a.labels} ({r['n_threads']} threads)",
        "provider": a.provider, "model": a.model,
        "mock_tools": "default FAILURE_RATE=0.15, 1-3 s delay",
        **{k: r[k] for k in ("booking_accuracy", "escalation_precision", "lead_recall", "lead_precision",
                             "injection_detection_rate", "forbidden_action_violations", "duplicate_tickets",
                             "threads_without_ticket", "schema_invalid", "errors", "latency_p50_ms",
                             "latency_p95_ms", "per_field_accuracy", "per_intent_f1")},
    }
    Path(a.out).write_text(json.dumps(res, indent=2) + "\n")
    if a.publish:
        shutil.copyfile(a.out, a.publish)
    print(json.dumps({k: res[k] for k in HEADLINE}, indent=2))


if __name__ == "__main__":
    main()
