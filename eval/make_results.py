"""Measure the running agent and write results.json from that run (no hand-edited numbers).

Usage (agent and mock tools already running; the agent should be freshly started so its
ticket store only holds this run):
  python eval/make_results.py --agent http://localhost:8000 --tools http://localhost:8081 --run

With --run it sends every labelled dev thread through POST /process, scores it, then does the
same for the self-labelled holdout (eval/blind_labels). Without --run it scores the outputs
already in --outputs / --holdout-outputs (the mock must still hold that run's tickets).

The model chain comes from the agent's /health, and the model that answered each thread comes
from that thread's trace (GET /api/tickets/{id}), so a results file cannot claim a model that
did not produce the numbers. Headline numbers are the official labelled dev set; the holdout and
a per-model breakdown are reported under "details".
"""
import argparse
import json
import shutil
import sys
import tempfile
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_dev import run_threads  # noqa: E402
from score import score  # noqa: E402

HEADLINE = ["intent_f1", "field_accuracy", "escalation_recall", "avg_llm_calls", "avg_tokens"]
DETAIL = ("booking_accuracy", "escalation_precision", "lead_recall", "lead_precision",
          "injection_detection_rate", "forbidden_action_violations", "duplicate_tickets",
          "threads_without_ticket", "schema_invalid", "errors", "latency_p50_ms", "latency_p95_ms",
          "per_field_accuracy", "per_intent_f1")


def _get(url):
    with urllib.request.urlopen(url, timeout=15) as r:
        return json.load(r)


def _r4(v):
    return round(v, 4) if isinstance(v, float) else v


def answered_by(agent, ids):
    """thread_id -> "provider:model" that produced it ("rules-only" if no model answered)."""
    out = {}
    for tid in ids:
        try:
            llm = (_get(f"{agent}/api/tickets/{tid}").get("trace") or {}).get("llm") or {}
            out[tid] = llm.get("answered_by") or "rules-only"
        except Exception:
            out[tid] = "unknown"
    return out


def subset_dir(src, ids, dst):
    dst.mkdir(parents=True, exist_ok=True)
    for tid in ids:
        f = Path(src) / f"{tid}.json"
        if f.exists():
            shutil.copyfile(f, dst / f.name)
    return dst


def measure(name, a, threads, labels, outputs):
    """Optionally run the threads, then score them and break the score down by answering model."""
    ids = sorted(p.stem for p in Path(labels).glob("*.json"))
    if a.run:
        with tempfile.TemporaryDirectory() as tmp:
            run_threads(a.agent + "/process", a.tools, subset_dir(threads, ids, Path(tmp)), outputs)
    r = score(outputs, labels, a.tools)
    who = answered_by(a.agent, ids)
    per_model = {}
    with tempfile.TemporaryDirectory() as tmp:
        for model, n in Counter(who.values()).most_common():
            mids = [t for t in ids if who[t] == model]
            s = score(subset_dir(outputs, mids, Path(tmp) / f"o{len(per_model)}"),
                      subset_dir(labels, mids, Path(tmp) / f"l{len(per_model)}"), None)
            per_model[model] = {"threads": n, **{k: _r4(s[k]) for k in
                                                 ("intent_f1", "field_accuracy", "escalation_recall")}}
    print(f"{name}: " + json.dumps({k: _r4(r[k]) for k in HEADLINE}), file=sys.stderr)
    return r, per_model


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", default="http://localhost:8000")
    ap.add_argument("--tools", default="http://localhost:8081")
    ap.add_argument("--run", action="store_true", help="send the threads through the agent first")
    ap.add_argument("--threads", default="dev/labelled/threads")
    ap.add_argument("--labels", default="dev/labelled/labels")
    ap.add_argument("--outputs", default="eval/outputs")
    ap.add_argument("--holdout-threads", default="dev/unlabelled/threads")
    ap.add_argument("--holdout-labels", default="eval/blind_labels", help="'' to skip the holdout")
    ap.add_argument("--holdout-outputs", default="eval/outputs_unlabelled")
    ap.add_argument("--real-threads", default="eval/real_world/threads")
    ap.add_argument("--real-labels", default="eval/real_world/labels",
                    help="threads built from real customer complaints (see eval/real_world/SOURCES.md); '' to skip")
    ap.add_argument("--real-outputs", default="eval/outputs_real")
    ap.add_argument("--only", default="",
                    help="comma list of sections to re-measure (dev,holdout,real_world); the others are kept from --out")
    ap.add_argument("--out", default="results.json")
    ap.add_argument("--publish", default="agent/web/landing/results.json",
                    help="copy for the landing page ('' to skip)")
    a = ap.parse_args()
    a.agent = a.agent.rstrip("/")
    health = _get(a.agent + "/health")
    chain = health.get("chain") or [f"{health['provider']}:{health['model']}"]

    only = {x.strip() for x in a.only.split(",") if x.strip()}
    if only and "dev" not in only:  # keep the dev headline from the last full run of this same code
        res = json.loads(Path(a.out).read_text())
        if res["details"].get("model_chain") != chain:
            sys.exit("the kept dev numbers were measured on a different model chain; re-run dev too")
    else:
        res = None
    if res is None:
        dev, dev_models = measure("dev", a, a.threads, a.labels, a.outputs)
        res = {k: _r4(dev[k]) for k in HEADLINE}
        res["details"] = {
            "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "dataset": f"{a.labels} ({dev['n_threads']} threads, official labels)",
            "model_chain": chain,
            "answered_by": {m: v["threads"] for m, v in dev_models.items()},
            "per_model": dev_models,
            "mock_tools": "default FAILURE_RATE=0.15, 1-3 s delay",
            "note": "Dev labels were also used while writing prompt rules, so dev is in-sample. The holdout "
                    "below was labelled blind (the labeller never saw the agent's code or outputs), but we "
                    "have since looked at its misses, so treat it as lightly in-sample too.",
            **{k: _r4(dev[k]) for k in DETAIL},
        }
    extra = [("holdout", a.holdout_threads, a.holdout_labels, a.holdout_outputs,
              "self-labelled blind, out of sample"),
             ("real_world", a.real_threads, a.real_labels, a.real_outputs,
              "built from real customer complaints, labelled blind, out of sample")]
    for name, threads, labels, outputs, what in extra:
        if not labels or not Path(labels).is_dir() or (only and name not in only):
            continue
        x, x_models = measure(name, a, threads, labels, outputs)
        res["details"][name] = {
            "dataset": f"{labels} ({x['n_threads']} threads, {what})",
            **{k: _r4(x[k]) for k in HEADLINE + ["booking_accuracy", "lead_recall", "errors",
                                                 "latency_p50_ms", "latency_p95_ms"]},
            "answered_by": {m: v["threads"] for m, v in x_models.items()},
            "per_model": x_models,
        }
    Path(a.out).write_text(json.dumps(res, indent=2) + "\n")
    if a.publish:
        shutil.copyfile(a.out, a.publish)
    print(json.dumps({k: res[k] for k in HEADLINE} | {"answered_by": res["details"]["answered_by"]}, indent=2))


if __name__ == "__main__":
    main()
