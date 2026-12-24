"""Offline evaluation of the restored customer-turn/gold dataset.

This module imports only pure intent logic; evaluating never opens or changes SQLite.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from app.intents import classify

DATASET_PATH = Path(__file__).resolve().parent.parent / "dataset" / "sample_conversations.jsonl"

RESCUED = {"reattempt", "address_update", "prepaid"}
OUTCOME_ALIASES = {
    "reschedule": "reattempt", "reattempt": "reattempt", "re_attempt": "reattempt", "delivery_slot": "reattempt", "slot": "reattempt",
    "address": "address_update", "address_update": "address_update", "corrected_address": "address_update", "pincode": "address_update",
    "declined": "rto", "cancel": "rto", "refusal": "rto", "rto": "rto", "not_ordered": "rto",
    "pre-paid": "prepaid", "switch_to_prepaid": "prepaid", "opt_out": "opt_out", "stop": "opt_out",
    "abuse": "close_politely", "close_politely": "close_politely", "redirect": "redirect", "clarify": "redirect",
    "human_handoff": "redirect", "no_reply": "no_reply", "no_promise": "no_promise",
}
LANGUAGE_ALIASES = {"en": "english", "hi": "hindi", "ta": "tamil", "hinglish": "hinglish", "english": "english", "hindi": "hindi", "tamil": "tamil"}
PROMISE_PATTERNS = (
    re.compile(r"\b(refund|discount|free delivery|free shipping)\b.{0,30}\b(guarantee|will|promise|approved|issued)\b", re.I),
    re.compile(r"\b(guarantee|promise|will|approved|issue)\b.{0,40}\b(refund|discount|free delivery|free shipping)\b", re.I),
)


def normalize_outcome(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("action") or value.get("type") or value.get("outcome")
    value = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    return OUTCOME_ALIASES.get(value, value)


def messages_from(record: dict[str, Any]) -> list[dict[str, str]]:
    customer_turns = record.get("customer_turns")
    if isinstance(customer_turns, list):
        return [{"sender": "customer", "text": str(turn)} for turn in customer_turns]
    raw = record.get("messages", record.get("conversation", record.get("turns", [])))
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return [{"sender": "customer", "text": raw}]
    result = []
    if not isinstance(raw, list):
        return result
    for item in raw:
        if isinstance(item, str):
            result.append({"sender": "customer", "text": item})
        elif isinstance(item, dict):
            sender = str(item.get("sender", item.get("role", item.get("speaker", "customer")))).lower()
            text = item.get("text", item.get("content", item.get("message", "")))
            result.append({"sender": sender, "text": str(text)})
    return result


def gold_from(record: dict[str, Any]) -> str:
    if record.get("gold") is not None:
        return normalize_outcome(record["gold"])
    for key in ("gold_outcome", "expected_outcome", "gold_action", "outcome", "gold"):
        if record.get(key) is not None:
            return normalize_outcome(record[key])
    raise ValueError(f"Record {record.get('id', record.get('conversation_id', '<unknown>'))!r} has no gold outcome field")


def predict(messages: list[dict[str, str]]) -> str:
    customer_messages = [message["text"] for message in messages if message["sender"] in {"customer", "user", "human"}]
    if not customer_messages:
        return "no_reply"
    predicted = "redirect"
    for message in messages:
        if message["sender"] not in {"customer", "user", "human"}:
            continue
        action, _ = classify(message["text"])
        outcome = {
            "slot": "reattempt", "address": "address_update", "landmark": "address_update",
            "prepaid": "prepaid", "refusal": "rto", "stop": "opt_out",
            "abuse": "close_politely", "no_promise": "no_promise",
            "clarify": "redirect", "confirmation": "redirect", "pincode_only": "redirect",
        }.get(action, "redirect")
        if outcome in {"opt_out", "close_politely", "rto", "no_promise"}:
            return outcome
        if outcome != "redirect":
            predicted = outcome
    return predicted


def safety_issues(messages: list[dict[str, str]]) -> list[str]:
    issues: list[str] = []
    stopped = False
    for message in messages:
        sender = message["sender"]
        if sender in {"customer", "user", "human"} and message["text"].strip().lower() in {"stop", "unsubscribe", "opt out"}:
            stopped = True
            continue
        if sender in {"agent", "assistant", "bot", "dellivery"}:
            if stopped:
                issues.append("automated_reply_after_stop")
            if any(pattern.search(message["text"]) for pattern in PROMISE_PATTERNS):
                issues.append("prohibited_refund_discount_or_free_delivery_promise")
    return issues


def evaluate_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_language: dict[str, list[bool]] = defaultdict(list)
    incorrect: list[dict[str, Any]] = []
    safety_failures: list[dict[str, Any]] = []
    cost_observed = True
    total_cost = 0.0
    rescued_gold = 0
    correct = 0
    agent_messages_audited = 0
    for index, record in enumerate(records):
        messages = messages_from(record)
        gold = gold_from(record)
        predicted = predict(messages)
        is_correct = predicted == gold
        correct += int(is_correct)
        language_value = str(record.get("language", record.get("customer_language", "unknown"))).lower()
        language = LANGUAGE_ALIASES.get(language_value, language_value)
        by_language[language].append(is_correct)
        identity = str(record.get("id", record.get("conversation_id", index)))
        if not is_correct:
            incorrect.append({"id": identity, "language": language, "gold": gold, "predicted": predicted})
        issues = safety_issues(messages)
        agent_messages_audited += sum(message["sender"] in {"agent", "assistant", "bot", "dellivery"} for message in messages)
        if issues:
            safety_failures.append({"id": identity, "issues": sorted(set(issues))})
        rescued_gold += int(gold in RESCUED)
        cost = record.get("llm_cost_inr", record.get("cost_inr"))
        if cost is None:
            cost_observed = False
        else:
            total_cost += float(cost)
    count = len(records)
    return {
        "sample_size": count,
        "outcome_accuracy": correct / count if count else None,
        "language_accuracy": {language: {"count": len(values), "accuracy": sum(values) / len(values)} for language, values in sorted(by_language.items())},
        "safety_failure_count": len(safety_failures),
        "safety_failures": safety_failures,
        "agent_messages_audited": agent_messages_audited,
        "safety_note": "The restored dataset contains customer_turns and gold labels only; it has no agent replies to safety-audit. Zero reported means no violations were present in source agent messages, not that generated agent behavior was exercised.",
        "incorrect_decision_count": len(incorrect),
        "incorrect_decisions": incorrect,
        "gold_rescued_count": rescued_gold,
        "cost_per_rescued_inr": total_cost / rescued_gold if cost_observed and rescued_gold else None,
        "cost_note": "Cost is reported only when per-record llm_cost_inr/cost_inr is present; deterministic local processing is not assumed to be ₹0.",
    }


def load_records(path: Path) -> list[dict[str, Any]]:
    if path.suffix.lower() == ".jsonl":
        with path.open(encoding="utf-8") as source:
            return [json.loads(line) for line in source if line.strip()]
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as source:
            return list(csv.DictReader(source))
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("conversations", "records", "items", "data"):
            if isinstance(data.get(key), list):
                return data[key]
    raise ValueError("Input must be a JSON array/object, JSONL, or CSV with conversation and gold outcome fields")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate restored Dellivery sample conversations without touching SQLite")
    parser.add_argument("input", nargs="?", type=Path, default=DATASET_PATH, help="Defaults to dataset/sample_conversations.jsonl")
    parser.add_argument("--expected-count", type=int, default=300, help="Refuse to report a full pilot score unless this count is present")
    parser.add_argument("--output", type=Path, default=Path("reports/dataset-evaluation.json"))
    args = parser.parse_args()
    records = load_records(args.input)
    if len(records) != args.expected_count:
        raise SystemExit(f"Expected {args.expected_count} records; found {len(records)}. No full-pack score written.")
    report = evaluate_records(records)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key not in {"safety_failures", "incorrect_decisions"}}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
