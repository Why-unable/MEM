#!/usr/bin/env python3
"""Replay source-checked LongMemEval fact transitions through memory baselines.

This is an oracle-annotated mechanism probe. It tests update-state behavior,
not LLM extraction or end-to-end question answering.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CASES = Path(__file__).with_name("cases.json")


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def source_time_key(event: dict[str, Any]) -> tuple[str, int]:
    return event["source_date"], event["message_index"]


def locate_source(
    item: dict[str, Any],
    target_session_ids: set[str],
    search_text: str,
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    needle = search_text.casefold()
    for session_id, session_date, session in zip(
        item["haystack_session_ids"],
        item["haystack_dates"],
        item["haystack_sessions"],
    ):
        if session_id not in target_session_ids:
            continue
        for message_index, message in enumerate(session):
            if message.get("role") != "user":
                continue
            content = message.get("content", "")
            if needle in content.casefold():
                found.append(
                    {
                        "session_id": session_id,
                        "source_date": session_date,
                        "message_index": message_index,
                    }
                )
    return sorted(found, key=source_time_key)


def make_event(
    case: dict[str, Any],
    version: str,
    value: str,
    source: dict[str, Any],
) -> dict[str, Any]:
    return {
        "event_id": f"{case['id']}:{version}",
        "case_id": case["id"],
        "subject": case["subject"],
        "predicate": case["predicate"],
        "value": value,
        "version": version,
        "kind": case["kind"],
        "source_session_id": source["session_id"],
        "source_date": source["source_date"],
        "message_index": source["message_index"],
    }


def ordered_lww(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Single-slot last-write-wins using arrival order; keeps no old version."""
    state = None
    for event in events:
        state = event
    return state


def source_time_lww(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Single-slot state that rejects arrivals older by source timestamp/order."""
    state = None
    for event in events:
        if state is None or source_time_key(event) > source_time_key(state):
            state = event
    return state


def versioned_ledger(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Retain all versions with source locations and explicit supersession."""
    ledger = [dict(event, ingest_order=index) for index, event in enumerate(events, 1)]
    ledger.sort(key=source_time_key)
    for previous, current in zip(ledger, ledger[1:]):
        current["supersedes"] = previous["event_id"]
    return ledger


def selected_as_of(
    ledger: list[dict[str, Any]], cutoff: dict[str, Any]
) -> dict[str, Any] | None:
    available = [event for event in ledger if source_time_key(event) <= source_time_key(cutoff)]
    return max(available, key=source_time_key) if available else None


def matches(state: dict[str, Any] | None, expected: str) -> bool:
    return state is not None and state["value"] == expected


def percent(correct: int, total: int) -> float:
    return round(100 * correct / total, 1) if total else 0.0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("results.json"))
    args = parser.parse_args()

    config = read_json(args.cases)
    dataset_path = ROOT / config["benchmark_file"]
    if not dataset_path.exists():
        raise SystemExit(
            f"Dataset not found: {dataset_path}\n"
            "Download the official cleaned LongMemEval-S file as described in README.md."
        )
    raw = dataset_path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest().upper()
    expected_sha = config["benchmark_sha256"].upper()
    if actual_sha != expected_sha:
        raise SystemExit(f"Dataset SHA256 mismatch: expected {expected_sha}, got {actual_sha}")
    dataset = json.loads(raw)
    by_question_id = {item["question_id"]: item for item in dataset}
    update_items = [item for item in dataset if item.get("question_type") == "knowledge-update"]

    output_cases: list[dict[str, Any]] = []
    for case in config["cases"]:
        item = by_question_id.get(case["question_id"])
        if item is None:
            raise SystemExit(f"Unknown question_id in dataset: {case['question_id']}")
        if item.get("question_type") != "knowledge-update":
            raise SystemExit(f"{case['question_id']} is not in knowledge-update")
        targets = set(item["answer_session_ids"])
        old_sources = locate_source(item, targets, case["old_match"])
        new_sources = locate_source(item, targets, case["new_match"])
        if not old_sources or not new_sources:
            raise SystemExit(
                f"Source locator failed for {case['id']}: "
                f"old={bool(old_sources)}, new={bool(new_sources)}"
            )
        old_event = make_event(case, "v1", case["old_value"], old_sources[0])
        new_event = make_event(case, "v2", case["new_value"], new_sources[0])
        if source_time_key(old_event) >= source_time_key(new_event):
            raise SystemExit(
                f"Evidence order is not old->new for {case['id']}: "
                f"{source_time_key(old_event)} >= {source_time_key(new_event)}"
            )

        chronological = [old_event, new_event]
        delayed_old = [new_event, old_event]
        lww_ordered = ordered_lww(chronological)
        lww_delayed = ordered_lww(delayed_old)
        temporal_lww_ordered = source_time_lww(chronological)
        temporal_lww_delayed = source_time_lww(delayed_old)
        ledger = versioned_ledger(delayed_old)
        current = max(ledger, key=source_time_key)
        historical = selected_as_of(ledger, old_event)

        query_target = case.get("benchmark_query_target", "new")
        expected_benchmark_value = {
            "old": case["old_value"],
            "new": case["new_value"],
            "both": [case["old_value"], case["new_value"]],
        }[query_target]
        output_cases.append(
            {
                "id": case["id"],
                "question_id": case["question_id"],
                "benchmark_question": item["question"],
                "benchmark_answer": item["answer"],
                "benchmark_query_target": query_target,
                "expected_benchmark_value": expected_benchmark_value,
                "subject": case["subject"],
                "predicate": case["predicate"],
                "update_kind": case["kind"],
                "old_value": old_event["value"],
                "new_value": new_event["value"],
                "new_value_basis": case.get("new_value_basis", "direct source statement"),
                "source_order": [
                    {
                        "version": event["version"],
                        "session_id": event["source_session_id"],
                        "session_date": event["source_date"],
                        "message_index": event["message_index"],
                        "ingest_order": event["ingest_order"],
                        "supersedes": event.get("supersedes"),
                    }
                    for event in ledger
                ],
                "ordered_arrival_lww_current": lww_ordered["value"],
                "delayed_old_arrival_lww_current": lww_delayed["value"],
                "ordered_event_time_lww_current": temporal_lww_ordered["value"],
                "delayed_event_time_lww_current": temporal_lww_delayed["value"],
                "versioned_ledger_current": current["value"],
                "versioned_ledger_historical": historical["value"] if historical else None,
                "versioned_source_complete": all(
                    event.get("source_session_id") and event.get("source_date")
                    for event in ledger
                ),
            }
        )

    n = len(output_cases)
    if n != 30:
        raise SystemExit(f"Expected 30 annotated cases, found {n}")
    counts = Counter(case["update_kind"] for case in output_cases)
    query_targets = Counter(case["benchmark_query_target"] for case in output_cases)
    single_slot_query_views_supported = sum(
        row["benchmark_query_target"] == "new" for row in output_cases
    )
    metrics = {
        "cases": n,
        "annotated_versions": n * 2,
        "update_kind_counts": dict(sorted(counts.items())),
        "benchmark_query_view_targets": dict(sorted(query_targets.items())),
        "ordered_arrival_lww_current_correct": sum(
            row["ordered_arrival_lww_current"] == row["new_value"] for row in output_cases
        ),
        "delayed_old_arrival_lww_current_correct": sum(
            row["delayed_old_arrival_lww_current"] == row["new_value"]
            for row in output_cases
        ),
        "ordered_source_time_lww_current_correct": sum(
            row["ordered_event_time_lww_current"] == row["new_value"]
            for row in output_cases
        ),
        "delayed_old_source_time_lww_current_correct": sum(
            row["delayed_event_time_lww_current"] == row["new_value"]
            for row in output_cases
        ),
        "versioned_ledger_current_correct": sum(
            row["versioned_ledger_current"] == row["new_value"] for row in output_cases
        ),
        "versioned_ledger_historical_correct": sum(
            row["versioned_ledger_historical"] == row["old_value"] for row in output_cases
        ),
        "versioned_source_complete": sum(
            row["versioned_source_complete"] for row in output_cases
        ),
        "single_slot_historical_versions_retained": 0,
        "ordered_single_slot_benchmark_query_views_supported": single_slot_query_views_supported,
        "versioned_ledger_benchmark_query_views_supported": n,
        "versioned_historical_source_locations_retained": sum(
            len(row["source_order"]) == 2 for row in output_cases
        ),
    }
    score_keys = [
        "ordered_arrival_lww_current_correct",
        "delayed_old_arrival_lww_current_correct",
        "ordered_source_time_lww_current_correct",
        "delayed_old_source_time_lww_current_correct",
        "versioned_ledger_current_correct",
        "versioned_ledger_historical_correct",
        "versioned_source_complete",
        "ordered_single_slot_benchmark_query_views_supported",
        "versioned_ledger_benchmark_query_views_supported",
        "versioned_historical_source_locations_retained",
    ]
    for key in score_keys:
        metrics[key + "_percent"] = percent(metrics[key], n)

    result = {
        "experiment": "LongMemEval-S temporal fact update mechanism pilot",
        "run_date": date.today().isoformat(),
        "method_type": "oracle-annotated deterministic state replay",
        "dataset": {
            "path": config["benchmark_file"],
            "sha256": actual_sha,
            "items": len(dataset),
            "knowledge_update_items": len(update_items),
            "pilot_cases": n,
            "selection": config["selection"],
        },
        "assumptions": [
            "Source chronology uses the dataset session timestamp plus message index; it is not a direct annotation of when the underlying real-world fact became valid.",
            "The reversed arrival sequence is a controlled stress test, not a delay recorded by LongMemEval.",
            "Fact transitions are manually annotated; this run does not evaluate LLM extraction or answer generation.",
        ],
        "metrics": metrics,
        "cases": output_cases,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(args.output), "metrics": metrics}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
