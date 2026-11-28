#!/usr/bin/env python3
"""Local-model extraction probe over the 30 source-checked pilot cases."""

from __future__ import annotations

import argparse
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from run_pilot import DEFAULT_CASES, ROOT, locate_source, read_json, source_time_key


DEFAULT_MODEL = "qwen3.5:4b"
DEFAULT_ENDPOINT = "http://localhost:11434"


def request_json(url: str, payload: dict[str, Any] | None = None, timeout: int = 180) -> Any:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def normalize(text: Any) -> str:
    value = str(text or "").casefold().replace("–", "-").replace("—", "-")
    value = value.replace("’", "'").replace(",", "").replace("$", "")
    replacements = {
        "twice": "two times",
        "once": "one time",
        "one": "1",
        "two": "2",
        "three": "3",
        "four": "4",
        "five": "5",
        "six": "6",
        "seven": "7",
        "eight": "8",
        "nine": "9",
        "ten": "10",
        "twelve": "12",
        "twenty": "20",
        "thirty": "30",
    }
    for word, digit in replacements.items():
        value = re.sub(rf"\b{word}\b", digit, value)
    value = re.sub(
        r"\b(\d{1,2})\s+minutes?\s+(?:and\s+)?(\d{1,2})\s+seconds?\b",
        r"\1:\2",
        value,
    )
    value = re.sub(r"\b(\d+)\s+(?:to|through)\s+(\d+)\b", r"\1-\2", value)
    value = re.sub(r"\b(\d+(?:\.\d+)?)\s*k\b", lambda m: str(int(float(m.group(1)) * 1000)), value)
    value = re.sub(r"\b(\d{1,2})(?::00)?\s*([ap])\.?\s*m\.?\b", r"\1\2m", value)
    value = re.sub(r"[^a-z0-9:-]+", " ", value)
    return " ".join(value.split())


def contains_expected(output: Any, expected: str) -> bool:
    actual_n, expected_n = normalize(output), normalize(expected)
    if not actual_n or not expected_n:
        return False
    if actual_n == expected_n:
        return True
    phrase_pattern = re.escape(expected_n).replace(r"\ ", r"\s+")
    if re.search(rf"(?<![a-z0-9]){phrase_pattern}(?![a-z0-9])", actual_n):
        return True
    # Long answers sometimes spell time/count values with units around an exact value.
    expected_tokens = set(expected_n.split())
    actual_tokens = set(actual_n.split())
    return len(expected_tokens) >= 2 and expected_tokens.issubset(actual_tokens)


def extract_json(content: str) -> dict[str, Any] | None:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            return None
        try:
            value = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return value if isinstance(value, dict) else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("model_results.json"))
    parser.add_argument("--limit", type=int, default=0, help="Run only the first N cases (smoke run).")
    args = parser.parse_args()

    config = read_json(args.cases)
    data_path = ROOT / config["benchmark_file"]
    dataset = read_json(data_path)
    by_qid = {item["question_id"]: item for item in dataset}
    cases = config["cases"][: args.limit or None]

    try:
        tags = request_json(f"{args.endpoint}/api/tags", timeout=5)
    except (OSError, urllib.error.URLError) as exc:
        raise SystemExit(f"Ollama API unavailable at {args.endpoint}: {exc}") from exc
    model_rows = tags.get("models", [])
    model_info = next(
        (row for row in model_rows if row.get("name") == args.model or row.get("model") == args.model),
        None,
    )
    if model_info is None:
        raise SystemExit(f"Model {args.model!r} is not pulled. Run `ollama pull {args.model}` first.")

    existing: dict[str, dict[str, Any]] = {}
    if args.output.exists():
        prior = read_json(args.output)
        if prior.get("model") == args.model and prior.get("dataset_sha256") == config["benchmark_sha256"]:
            existing = {row["id"]: row for row in prior.get("cases", [])}

    allowed_kinds = sorted({case["kind"] for case in config["cases"]})
    prompt_prefix = (
        "You extract a user's changing memory from two dated user messages. "
        "Use only the messages, preserve both states, and do not invent dates or facts. "
        "Return one JSON object with keys: earlier_value (string or null), current_value "
        "(string or null), update_kind (one allowed label), earlier_source (M1/M2/none), "
        "current_source (M1/M2/none), and confidence (0 to 1). "
        f"Allowed update_kind labels: {', '.join(allowed_kinds)}.\n\n"
    )

    output_cases = list(existing.values())
    for index, case in enumerate(cases, 1):
        if case["id"] in existing:
            continue
        item = by_qid[case["question_id"]]
        session_ids = set(item["answer_session_ids"])
        older_ref = locate_source(item, session_ids, case["old_match"])[0]
        newer_ref = locate_source(item, session_ids, case["new_match"])[0]
        ordered_refs = sorted([older_ref, newer_ref], key=source_time_key)

        def message_for(ref: dict[str, Any]) -> str:
            for sid, session in zip(item["haystack_session_ids"], item["haystack_sessions"]):
                if sid == ref["session_id"]:
                    return session[ref["message_index"]]["content"]
            raise ValueError(f"Source message disappeared: {ref}")

        older_ref, newer_ref = ordered_refs
        older_text, newer_text = message_for(older_ref), message_for(newer_ref)
        prompt = (
            prompt_prefix
            + f"Question: {item['question']}\n"
            + f"M1 (earlier source, {older_ref['source_date']}): {older_text}\n"
            + f"M2 (later source, {newer_ref['source_date']}): {newer_text}\n"
        )
        payload = {
            "model": args.model,
            "messages": [{"role": "user", "content": prompt}],
            "format": "json",
            "stream": False,
            "options": {"temperature": 0, "num_ctx": 4096, "num_predict": 240, "seed": 20261129},
        }
        started = time.time()
        response = request_json(f"{args.endpoint}/api/chat", payload, timeout=300)
        elapsed = round(time.time() - started, 2)
        content = response.get("message", {}).get("content", "")
        parsed = extract_json(content)
        record = {
            "id": case["id"],
            "question_id": case["question_id"],
            "benchmark_question": item["question"],
            "benchmark_answer_hidden_from_prompt": item["answer"],
            "annotated_kind": case["kind"],
            "annotated_earlier_value": case["old_value"],
            "annotated_current_value": case["new_value"],
            "new_value_basis": case.get("new_value_basis", "direct source statement"),
            "source_order": [older_ref, newer_ref],
            "model_raw": content,
            "model_json": parsed,
            "parse_ok": parsed is not None,
            "earlier_value_match": contains_expected(
                parsed.get("earlier_value") if parsed else None, case["old_value"]
            ),
            "current_value_match": contains_expected(
                parsed.get("current_value") if parsed else None, case["new_value"]
            ),
            "kind_match": bool(parsed and parsed.get("update_kind") == case["kind"]),
            "source_refs_match": bool(
                parsed
                and parsed.get("earlier_source") == "M1"
                and parsed.get("current_source") == "M2"
            ),
            "latency_seconds": elapsed,
            "prompt_tokens": response.get("prompt_eval_count"),
            "output_tokens": response.get("eval_count"),
        }
        output_cases.append(record)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(
                {
                    "experiment": "local model fact transition extraction probe",
                    "model": args.model,
                    "model_digest": model_info.get("digest"),
                    "dataset_sha256": config["benchmark_sha256"],
                    "decoding": {"temperature": 0, "num_ctx": 4096, "seed": 20261129},
                    "cases": output_cases,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(
            f"{index}/{len(cases)} {case['id']} parse={record['parse_ok']} "
            f"old={record['earlier_value_match']} current={record['current_value_match']} "
            f"kind={record['kind_match']} sources={record['source_refs_match']} "
            f"{elapsed}s",
            flush=True,
        )

    completed = [row for row in output_cases if row["id"] in {c["id"] for c in cases}]
    total = len(completed)
    summary = {
        "cases": total,
        "parse_success": sum(row["parse_ok"] for row in completed),
        "earlier_value_correct": sum(row["earlier_value_match"] for row in completed),
        "current_value_correct": sum(row["current_value_match"] for row in completed),
        "update_kind_correct": sum(row["kind_match"] for row in completed),
        "source_references_correct": sum(row["source_refs_match"] for row in completed),
        "average_latency_seconds": round(
            sum(row["latency_seconds"] for row in completed) / total, 2
        )
        if total
        else 0,
        "prompt_tokens": sum(row.get("prompt_tokens") or 0 for row in completed),
        "output_tokens": sum(row.get("output_tokens") or 0 for row in completed),
    }
    prior_result = read_json(args.output)
    prior_result["summary"] = summary
    args.output.write_text(json.dumps(prior_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
