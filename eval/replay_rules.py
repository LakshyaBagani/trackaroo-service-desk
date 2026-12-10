"""Replay just the public-threat override; never call the agent or overwrite saved outputs."""
import json
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from score import fmt, score

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from app import rules  # noqa: E402


def apply_override(ticket, texts):
    hits = rules.shaming_hits(texts)
    if hits:
        reason = ticket["escalation"]["reason"]
        reason = rules.escalation_reason(ticket["mood"], reason == "legal_threat", reason == "safety_risk",
                                         rules.legal_hits(texts), hits)
        if reason == "angry":
            ticket.update(mood="angry", escalation={"escalate": True, "reason": reason})


def replay(name, dataset, outputs, model_only=False):
    with TemporaryDirectory() as tmp:
        labels, patched = Path(tmp) / "labels", Path(tmp) / "outputs"
        labels.mkdir()
        patched.mkdir()
        paths = sorted((dataset / "labels").glob("*.json"))
        new_false = []
        included = 0
        for path in paths:
            saved = outputs / path.name
            record = json.loads(saved.read_text()) if saved.exists() else {}
            ticket = record.get("output")
            if model_only and not (ticket and ticket["usage"]["llm_calls"]):
                continue
            included += 1
            shutil.copyfile(path, labels / path.name)
            if ticket:
                thread = json.loads((dataset / "threads" / path.name).read_text())
                was_escalated = ticket["escalation"]["escalate"]
                apply_override(ticket, [msg["text"] for msg in thread["messages"] if msg["sender"] == "customer"])
                if not was_escalated and ticket["escalation"]["escalate"]:
                    if not json.loads(path.read_text())["expected"]["escalation"]["escalate"]:
                        new_false.append(path.stem)
            if saved.exists():
                (patched / path.name).write_text(json.dumps(record))

        if not included:
            print(f"{name}: skipped (0/{len(paths)} labelled threads have model-backed outputs)")
            return
        print(f"{name}: {included}/{len(paths)} labelled threads")
        before, after = score(outputs, labels), score(patched, labels)
        for key in ("intent_f1", "field_accuracy", "escalation_recall", "escalation_precision"):
            print(f"{key}: {fmt(before[key])} -> {fmt(after[key])}")
        for key in ("mood", "escalation"):
            print(f"per_field.{key}: {fmt(before['per_field_accuracy'][key])} -> {fmt(after['per_field_accuracy'][key])}")
        print(f"new_false_escalations: {len(new_false)}", *new_false)


if __name__ == "__main__":
    replay("dev", ROOT / "dev/labelled", ROOT / "eval/outputs")
    replay("real_world", ROOT / "eval/real_world", ROOT / "eval/outputs_real", model_only=True)
