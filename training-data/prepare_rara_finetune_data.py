#!/usr/bin/env python3
"""Prepare Rara finetuning data for Colab.

Default converts rara_training_v2.jsonl (native tool_calls) into the runtime's
text <tool>...</tool> protocol, cleans it, and writes train/holdout splits.

Usage:
  python3 prepare_rara_finetune_data.py
  python3 prepare_rara_finetune_data.py --input rara_training.jsonl --mode chat

By default also mixes rara_persona_synth.jsonl (if present). External datasets
are handled by the Colab notebook, not this script.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from pathlib import Path

PHONE_RE = re.compile(r"\b08\d{2,3}[-.\s]?\d{3,4}[-.\s]?\d{3,4}\b")
INVITE_RE = re.compile(r"(?:chat\.whatsapp\.com|wa\.me)\S+", re.I)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+", re.I)


def load_jsonl(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise SystemExit(f"{path}:{i} invalid JSON: {e}")
    return rows


def has_native_tool_calls(row: dict) -> bool:
    return any(m.get("role") == "assistant" and m.get("tool_calls") for m in row.get("messages", []))


def has_tool_calls(row: dict) -> bool:
    for m in row.get("messages", []):
        if m.get("role") != "assistant":
            continue
        if m.get("tool_calls"):
            return True
        if "<tool>" in (m.get("content") or ""):
            return True
    return False


def parse_args(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {"value": value}
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    return {"value": value}


def convert_native_to_text(row: dict) -> tuple[dict | None, str | None]:
    """Convert OpenAI-style tool_calls into runtime text <tool> blocks."""
    out = []
    called_ids: list[str] = []
    for msg in row.get("messages", []):
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            blocks: list[str] = []
            content = (msg.get("content") or "").strip()
            if content:
                blocks.append(content)
            for tc in msg["tool_calls"]:
                fn = tc.get("function", {})
                name = fn.get("name") or tc.get("name")
                args = parse_args(fn.get("arguments", tc.get("arguments", {})))
                if not isinstance(args, dict):
                    args = {"value": args}
                payload = {"name": name, "args": args}
                blocks.append(
                    "<tool>" + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "</tool>"
                )
                called_ids.append(tc.get("id", ""))
            out.append({"role": "assistant", "content": "\n".join(blocks)})
        else:
            out.append(msg)
    tool_ids = [m.get("tool_call_id") for m in out if m.get("role") == "tool"]
    if set(called_ids) != set(tool_ids):
        missing = sorted({str(x) for x in set(called_ids) - set(tool_ids)})
        extra = sorted({str(x) for x in set(tool_ids) - set(called_ids)})
        return None, f"tool id mismatch missing={missing[:3]} extra={extra[:3]}"
    return {"messages": out}, None


def pii_hits(text: str) -> list[str]:
    hits = []
    if PHONE_RE.search(text):
        hits.append("phone")
    if INVITE_RE.search(text):
        hits.append("invite-link")
    if EMAIL_RE.search(text):
        hits.append("email")
    return hits


def row_text(row: dict) -> str:
    return "\n".join((m.get("content") or "") for m in row.get("messages", []))


def clean_rows(rows: list[dict], mode: str) -> tuple[list[dict], dict]:
    stats = {
        "input_rows": len(rows),
        "dropped_missing": 0,
        "dropped_duplicate": 0,
        "dropped_pii": 0,
        "dropped_tool_mismatch": 0,
        "dropped_tool_error": 0,
        "dropped_empty": 0,
        "dropped_tool_in_chat_mode": 0,
        "chat_rows_before": 0,
        "tool_rows_before": 0,
        "chat_rows_after": 0,
        "tool_rows_after": 0,
    }
    clean: list[dict] = []
    seen: set[str] = set()

    for row in rows:
        msgs = row.get("messages")
        if not isinstance(msgs, list) or not msgs:
            stats["dropped_missing"] += 1
            continue
        if not any(m.get("role") == "user" for m in msgs):
            stats["dropped_missing"] += 1
            continue
        if not any(m.get("role") == "assistant" for m in msgs):
            stats["dropped_missing"] += 1
            continue

        if mode == "chat" and has_tool_calls(row):
            stats["dropped_tool_in_chat_mode"] += 1
            continue

        if has_tool_calls(row):
            stats["tool_rows_before"] += 1
        else:
            stats["chat_rows_before"] += 1

        text = row_text(row)
        hits = pii_hits(text)
        if hits:
            stats["dropped_pii"] += 1
            continue

        canonical = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if canonical in seen:
            stats["dropped_duplicate"] += 1
            continue
        seen.add(canonical)

        converted = row
        if has_native_tool_calls(row):
            converted, err = convert_native_to_text(row)
            if converted is None:
                stats["dropped_tool_mismatch"] += 1
                continue
            # Drop tool rows whose result is empty or explicitly an error.
            bad = False
            for m in converted["messages"]:
                if m.get("role") != "tool":
                    continue
                content = (m.get("content") or "").strip()
                if not content:
                    bad = True
                    break
                try:
                    parsed = json.loads(content)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict) and parsed.get("status") == "error":
                    bad = True
                    break
            if bad:
                stats["dropped_tool_error"] += 1
                continue
            converted = {"messages": converted["messages"]}

        # Final assistant answer must exist for chat rows; tool rows need a final answer too.
        assistant_contents = [(m.get("content") or "").strip() for m in converted["messages"] if m.get("role") == "assistant"]
        if not assistant_contents or not any(assistant_contents):
            stats["dropped_empty"] += 1
            continue

        clean.append(converted)

    stats["chat_rows_after"] = sum(1 for r in clean if not has_tool_calls(r))
    stats["tool_rows_after"] = sum(1 for r in clean if has_tool_calls(r))
    return clean, stats


def split_rows(rows: list[dict], holdout_frac: float = 0.1, seed: int = 42) -> tuple[list[dict], list[dict]]:
    rng = random.Random(seed)
    tool = [r for r in rows if has_tool_calls(r)]
    chat = [r for r in rows if not has_tool_calls(r)]

    def split_group(group: list[dict]) -> tuple[list[dict], list[dict]]:
        rng.shuffle(group)
        if len(group) <= 1:
            return group, []
        n = max(1, int(round(len(group) * holdout_frac)))
        return group[n:], group[:n]

    train_tool, hold_tool = split_group(tool)
    train_chat, hold_chat = split_group(chat)
    train = train_tool + train_chat
    hold = hold_tool + hold_chat
    rng.shuffle(train)
    rng.shuffle(hold)
    return train, hold


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="rara_training_v2.jsonl")
    ap.add_argument("--mode", choices=["agentic_text", "chat"], default="agentic_text")
    ap.add_argument("--outdir", default=".")
    ap.add_argument("--holdout", type=float, default=0.1)
    ap.add_argument("--synth", default="rara_persona_synth.jsonl")
    ap.add_argument("--synth-repeat", type=int, default=1)
    args = ap.parse_args()

    src = Path(args.input)
    if not src.exists():
        raise SystemExit(f"input not found: {src}")
    base_rows = load_jsonl(src)
    if args.mode == "chat":
        base_rows = [r for r in base_rows if not has_tool_calls(r)]

    synth_path = Path(args.synth)
    synth_rows = load_jsonl(synth_path) if synth_path.exists() else []
    if args.mode == "chat":
        synth_rows = [r for r in synth_rows if not has_tool_calls(r)]

    rows = base_rows * 1 + synth_rows * max(0, args.synth_repeat)
    clean, stats = clean_rows(rows, args.mode)
    train, hold = split_rows(clean, args.holdout)

    outdir = Path(args.outdir)
    write_jsonl(outdir / "rara_train_text.jsonl", clean)
    write_jsonl(outdir / "rara_train_train.jsonl", train)
    write_jsonl(outdir / "rara_train_holdout.jsonl", hold)

    print(json.dumps({
        "input": str(src),
        "synth": str(synth_path) if synth_rows else None,
        "mode": args.mode,
        "stats": stats,
        "source_counts": {
            "base": len(base_rows),
            "synth": len(synth_rows),
            "candidates": len(rows),
        },
        "train_rows": len(train),
        "holdout_rows": len(hold),
        "train_tool_rows": sum(1 for r in train if has_tool_calls(r)),
        "holdout_tool_rows": sum(1 for r in hold if has_tool_calls(r)),
        "outputs": [
            str(outdir / "rara_train_text.jsonl"),
            str(outdir / "rara_train_train.jsonl"),
            str(outdir / "rara_train_holdout.jsonl"),
        ],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()