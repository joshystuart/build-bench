"""Measurements read from a Trial's transcript: cost, tokens and time.

A Claude Code transcript is JSON lines. One model message is often written as
several lines (one per content block) that repeat the same usage, so usage is
counted once per message id. Subagents write their own files under
``subagents/``, each with a ``.meta.json`` naming the Agent tool call that
started it. The agents a Workflow starts are a level deeper, under
``subagents/workflows/wf_<run>/``, with a ``.meta.json`` naming their label.

A Copilot CLI transcript is its session's ``events.jsonl``: one file for the
main agent and its subagents, whose events carry an ``agentId``. Each model
call is one ``session.usage_record`` with its tokens and what Copilot charged.
"""

from __future__ import annotations

import hashlib
import json
import shlex
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from .agent import USD_PER_NANO_AIU
from .settings import Price

#: Tools that start subagents; their time is waiting, not tool work.
AGENT_TOOLS = {"Agent", "Task"}
TOKEN_KINDS = ("input", "output", "cache_read", "cache_write")
#: The shortest wait the main agent spends idle, its turn ended and no subagent
#: running, that is left out of its active time.
IDLE_SECONDS = 300.0
#: Saved with each measurement; a saved one of an older version is measured
#: from its transcript again.
VERSION = 3


def default_prices() -> dict[str, Price]:
    text = (resources.files("build_bench") / "prices.yaml").read_text()
    return {model: Price(**row) for model, row in yaml.safe_load(text).items()}


def prices_key(prices: dict[str, Price]) -> str:
    """A short hash of a price table, saved with a measurement so it is priced
    again when the table changes."""
    table = {model: prices[model].model_dump() for model in sorted(prices)}
    return hashlib.sha256(json.dumps(table).encode()).hexdigest()[:12]


def price_for(model: str, prices: dict[str, Price]) -> Price | None:
    matches = [key for key in prices if model.startswith(key)]
    return prices[max(matches, key=len)] if matches else None


def load_jsonl(path: Path) -> list[dict]:
    entries = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _time(entry: dict) -> float | None:
    stamp = entry.get("timestamp")
    if not isinstance(stamp, str):
        return None
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def messages(entries: list[dict]) -> dict[str, tuple[str, dict]]:
    """Model and usage for each model message, once per message id."""
    found: dict[str, tuple[str, dict]] = {}
    for entry in entries:
        message = entry.get("message")
        if entry.get("type") != "assistant" or not isinstance(message, dict):
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict) or message.get("model") == "<synthetic>":
            continue
        key = message.get("id") or entry.get("uuid") or ""
        found[key] = (message.get("model") or "unknown", usage)
    return found


def tokens_and_cost(
    msgs: dict[str, tuple[str, dict]], prices: dict[str, Price]
) -> tuple[dict[str, int], float, list[str]]:
    tokens = dict.fromkeys(TOKEN_KINDS, 0)
    cost = 0.0
    unpriced: set[str] = set()
    for model, usage in msgs.values():
        inp = int(usage.get("input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        read = int(usage.get("cache_read_input_tokens") or 0)
        write = int(usage.get("cache_creation_input_tokens") or 0)
        split = usage.get("cache_creation") or {}
        write_1h = int(split.get("ephemeral_1h_input_tokens") or 0)
        write_5m = write - write_1h
        tokens["input"] += inp
        tokens["output"] += out
        tokens["cache_read"] += read
        tokens["cache_write"] += write
        price = price_for(model, prices)
        if price is None:
            unpriced.add(model)
            continue
        cost += (
            inp * price.input
            + out * price.output
            + read * (price.cache_read if price.cache_read is not None else price.input * 0.1)
            + write_5m
            * (price.cache_write_5m if price.cache_write_5m is not None else price.input * 1.25)
            + write_1h
            * (price.cache_write_1h if price.cache_write_1h is not None else price.input * 2)
        ) / 1_000_000
    tokens["total"] = sum(tokens[k] for k in TOKEN_KINDS)
    return tokens, cost, sorted(unpriced)


def tool_calls(entries: list[dict]) -> list[dict]:
    """Each tool call with its name, input, start and end time."""
    calls: dict[str, dict] = {}
    for entry in entries:
        message = entry.get("message")
        # Only the conversation itself: other lines (such as `api-request-blob`)
        # replay earlier tool calls with no time of their own.
        if entry.get("type") not in ("assistant", "user") or not isinstance(message, dict):
            continue
        if not isinstance(message.get("content"), list):
            continue
        when = _time(entry)
        for block in message["content"]:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id") and block["id"] not in calls:
                calls[block["id"]] = {
                    "id": block["id"],
                    "name": block.get("name", "?"),
                    "input": block.get("input") or {},
                    "start": when,
                    "end": None,
                }
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                calls[block["tool_use_id"]]["end"] = when
    return list(calls.values())


def command_kind(command: str) -> str:
    """A shell command's first word, after `cd somewhere &&` and `VAR=value`."""
    segments = [s.strip() for s in command.replace("&&", "\n").replace(";", "\n").splitlines()]
    for segment in segments:
        try:
            words = shlex.split(segment)
        except ValueError:
            words = segment.split()
        words = [w for w in words if not (("=" in w) and w.split("=")[0].isidentifier())]
        if words and words[0] != "cd":
            return Path(words[0]).name
    return "cd" if segments and segments[0].startswith("cd") else "?"


def tool_kind(call: dict) -> str:
    if call["name"] == "Bash":
        return f"Bash: {command_kind(str(call['input'].get('command', '')))}"
    return call["name"]


def merge(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[list[float]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def overlap(
    a: list[tuple[float, float]], b: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    """The parts of intervals ``a`` that fall inside intervals ``b``."""
    found = []
    for a_start, a_end in a:
        for b_start, b_end in b:
            start, end = max(a_start, b_start), min(a_end, b_end)
            if start < end:
                found.append((start, end))
    return found


def without(
    a: list[tuple[float, float]], b: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    """The parts of intervals ``a`` outside every interval ``b``."""
    found = []
    for start, end in a:
        at = start
        for b_start, b_end in merge(b):
            if b_end <= at or b_start >= end:
                continue
            if b_start > at:
                found.append((at, b_start))
            at = max(at, b_end)
        if at < end:
            found.append((at, end))
    return found


def most_at_once(spans: list[tuple[float, float]]) -> int:
    """The most of these intervals that were open at one moment."""
    edges = sorted([(s, 1) for s, _ in spans] + [(e, -1) for _, e in spans])
    most = now = 0
    for _, step in edges:  # an end sorts before a start at the same moment
        now += step
        most = max(most, now)
    return most


def timing(total: float, idle: list[tuple[float, float]], subagents: list[dict]) -> dict[str, Any]:
    """Active time, idle waits and how many subagents ran at once, from times
    counted from the Trial's start. Each idle wait left out of the active time
    is at least `IDLE_SECONDS` long and falls in no subagent's run."""
    long = [(s, e) for s, e in idle if e - s >= IDLE_SECONDS]
    idle_seconds = sum(e - s for s, e in long)
    spans = [(s["start"], s["end"]) for s in subagents if s.get("start") is not None]
    return {
        "active_seconds": round(total - idle_seconds, 3),
        "idle_seconds": round(idle_seconds, 3),
        "idle_intervals": [[round(s, 3), round(e, 3)] for s, e in long],
        # Less than an idle wait's worth of work came after the last one.
        "ends_idle": bool(long) and total - long[-1][1] < IDLE_SECONDS,
        "most_subagents_at_once": most_at_once(spans),
        "transcript_version": VERSION,
    }


def idle_gaps(entries: list[dict]) -> list[tuple[float, float]]:
    """Gaps where the main agent had ended its turn and was waiting for a new
    message, such as the notice that a background subagent finished."""
    gaps = []
    last = None
    for entry in entries:
        when = _time(entry)
        if entry.get("type") not in ("assistant", "user") or when is None:
            continue
        content = (entry.get("message") or {}).get("content")
        is_prompt = entry["type"] == "user" and not (
            isinstance(content, list)
            and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
        )
        if is_prompt and last is not None and when > last:
            gaps.append((last, when))
        last = when
    return gaps


def measure(transcript: Path, prices: dict[str, Price]) -> dict[str, Any]:
    """Every transcript measurement for one Trial. ``transcript`` holds main.jsonl."""
    main = load_jsonl(transcript / "main.jsonl")
    if any(entry.get("type") == "session.start" for entry in main):
        return measure_copilot(main, prices)
    times = [t for t in map(_time, main) if t is not None]
    if not times:
        raise ValueError(f"no timed entries in {transcript / 'main.jsonl'}")
    origin = min(times)

    def rel(t: float | None) -> float | None:
        return None if t is None else round(t - origin, 3)

    main_msgs = messages(main)
    all_msgs = dict(main_msgs)
    calls = tool_calls(main)
    main_tokens, main_cost, unpriced = tokens_and_cost(main_msgs, prices)
    agents = [{"agent": "main", "tokens": main_tokens, "cost_usd": main_cost}]

    subagents: list[dict[str, Any]] = []
    sub_folder = transcript / "subagents"
    # Every depth, for the agents a Workflow starts; only agent-*.jsonl, since
    # a Workflow's journal.jsonl beside them is its events, not a transcript.
    for path in sorted(sub_folder.rglob("agent-*.jsonl")) if sub_folder.is_dir() else []:
        entries = load_jsonl(path)
        meta = json.loads(m.read_text()) if (m := path.with_suffix(".meta.json")).is_file() else {}
        msgs = messages(entries)
        all_msgs.update(msgs)
        tokens, cost, missing = tokens_and_cost(msgs, prices)
        unpriced = sorted(set(unpriced) | set(missing))
        calls += tool_calls(entries)
        sub_times = [t for t in map(_time, entries) if t is not None]
        name = meta.get("description") or path.stem
        subagents.append(
            {
                "id": path.stem,
                "name": name,
                "type": meta.get("agentType"),
                "_start": min(sub_times) if sub_times else None,
                "_end": max(sub_times) if sub_times else None,
                "start": rel(min(sub_times)) if sub_times else None,
                "end": rel(max(sub_times)) if sub_times else None,
                "seconds": round(max(sub_times) - min(sub_times), 3) if sub_times else 0.0,
                "tokens": tokens,
                "cost_usd": cost,
                "tool_use_id": meta.get("toolUseId"),
                "background": meta.get("requestShape") == "background",
            }
        )
        agents.append({"agent": name, "tokens": tokens, "cost_usd": cost})

    tokens, cost, _ = tokens_and_cost(all_msgs, prices)
    # Blocking Agent calls, plus the main agent's idle gaps while a background
    # subagent is still running (it ends its turn and is woken when one finishes).
    blocking = [
        (c["start"], c["end"])
        for c in tool_calls(main)
        if c["name"] in AGENT_TOOLS and c["start"] is not None and c["end"] is not None
    ]
    running = merge([(s["_start"], s["_end"]) for s in subagents if s.get("_start") is not None])
    gaps = idle_gaps(main)
    waits = merge(blocking + overlap(gaps, running))
    # Idle with no subagent running: waiting for a wakeup, a timer or a background command.
    idle = without(gaps, running)
    tool_seconds: dict[str, float] = {}
    for call in calls:
        if call["name"] in AGENT_TOOLS or call["start"] is None or call["end"] is None:
            continue
        kind = tool_kind(call)
        tool_seconds[kind] = tool_seconds.get(kind, 0.0) + (call["end"] - call["start"])

    for sub in subagents:
        del sub["_start"], sub["_end"]
    total = max(times) - origin
    return {
        "cost_usd": cost,
        "cost_basis": "list prices",
        "tokens": tokens,
        "unpriced_models": unpriced,
        "by_agent": agents,
        "total_seconds": round(total, 3),
        "wait_seconds": round(sum(e - s for s, e in waits), 3),
        "wait_intervals": [[rel(s), rel(e)] for s, e in waits],
        "subagents": subagents,
        "tool_seconds": {k: round(v, 3) for k, v in sorted(tool_seconds.items())},
        **timing(total, [(s - origin, e - origin) for s, e in idle], subagents),
    }


def measure_copilot(events: list[dict], prices: dict[str, Price]) -> dict[str, Any]:
    """Every transcript measurement for one Trial built by the Copilot CLI.

    Cost is what Copilot charged in AI credits, a cent each. A model call with
    no charge recorded is priced from the price table, or named as unpriced.
    """
    times = [t for t in map(_time, events) if t is not None]
    if not times:
        raise ValueError("no timed entries in the Copilot event log")
    origin = min(times)

    def rel(t: float) -> float:
        return round(t - origin, 3)

    tokens: dict[str, dict[str, int]] = {}
    costs: dict[str, float] = {}
    unpriced: set[str] = set()
    for event in events:
        if event.get("type") != "session.usage_record":
            continue
        usage = (event.get("data") or {}).get("usage") or {}
        agent = event.get("agentId") or "main"
        read = int(usage.get("cacheReadTokens") or 0)
        write = int(usage.get("cacheWriteTokens") or 0)
        counted = {
            # Copilot's input count includes the cached tokens.
            "input": max(int(usage.get("inputTokens") or 0) - read - write, 0),
            "output": int(usage.get("outputTokens") or 0),
            "cache_read": read,
            "cache_write": write,
        }
        mine = tokens.setdefault(agent, dict.fromkeys(TOKEN_KINDS, 0))
        for kind in TOKEN_KINDS:
            mine[kind] += counted[kind]
        charged = (usage.get("copilotUsage") or {}).get("totalNanoAiu")
        if charged is not None:
            costs[agent] = costs.get(agent, 0.0) + charged * USD_PER_NANO_AIU
            continue
        # Copilot writes versions with a dot (claude-sonnet-5.5); the table uses dashes.
        model = str(usage.get("model") or "unknown")
        price = price_for(model, prices) or price_for(model.replace(".", "-"), prices)
        if price is None:
            unpriced.add(model)
            continue
        costs[agent] = (
            costs.get(agent, 0.0)
            + (
                counted["input"] * price.input
                + counted["output"] * price.output
                + read * (price.cache_read if price.cache_read is not None else price.input * 0.1)
                + write
                * (price.cache_write_5m if price.cache_write_5m is not None else price.input * 1.25)
            )
            / 1_000_000
        )

    def spent(agent: str) -> tuple[dict[str, int], float]:
        mine = dict(tokens.get(agent) or dict.fromkeys(TOKEN_KINDS, 0))
        mine["total"] = sum(mine[k] for k in TOKEN_KINDS)
        return mine, costs.get(agent, 0.0)

    started: dict[str, dict] = {}
    subagents: list[dict[str, Any]] = []
    waits: list[tuple[float, float]] = []
    for event in events:
        when, data = _time(event), event.get("data") or {}
        if event.get("type") == "subagent.started" and when is not None:
            started[str(event.get("agentId"))] = {"data": data, "start": when}
        elif event.get("type") == "subagent.completed" and str(event.get("agentId")) in started:
            agent = str(event.get("agentId"))
            begun = started.pop(agent)
            end = when if when is not None else begun["start"]
            sub_tokens, sub_cost = spent(agent)
            background = begun["data"].get("executionMode") != "sync"
            if not background:
                waits.append((begun["start"], end))
            subagents.append(
                {
                    "id": agent,
                    "name": begun["data"].get("agentDisplayName")
                    or begun["data"].get("agentDescription")
                    or agent,
                    "type": begun["data"].get("agentType"),
                    "start": rel(begun["start"]),
                    "end": rel(end),
                    "seconds": round(end - begun["start"], 3),
                    "tokens": sub_tokens,
                    "cost_usd": sub_cost,
                    "tool_use_id": data.get("toolCallId"),
                    "background": background,
                }
            )

    main_tokens, main_cost = spent("main")
    agents = [{"agent": "main", "tokens": main_tokens, "cost_usd": main_cost}]
    agents += [
        {"agent": s["name"], "tokens": s["tokens"], "cost_usd": s["cost_usd"]} for s in subagents
    ]
    total = dict.fromkeys(TOKEN_KINDS, 0)
    for mine in tokens.values():
        for kind in TOKEN_KINDS:
            total[kind] += mine[kind]
    total["total"] = sum(total[k] for k in TOKEN_KINDS)

    begun_at: dict[str, tuple[str, dict, float]] = {}
    tool_seconds: dict[str, float] = {}
    for event in events:
        when, data = _time(event), event.get("data") or {}
        call = str(data.get("toolCallId"))
        if event.get("type") == "tool.execution_start" and when is not None:
            begun_at[call] = (str(data.get("toolName")), data.get("arguments") or {}, when)
        elif event.get("type") == "tool.execution_complete" and call in begun_at:
            name, given, start = begun_at.pop(call)
            if name == "task" or when is None:  # a subagent: waiting, not tool work
                continue
            kind = (
                f"bash: {command_kind(str(given.get('command', '')))}" if name == "bash" else name
            )
            tool_seconds[kind] = tool_seconds.get(kind, 0.0) + (when - start)

    merged = merge(waits)
    return {
        "cost_usd": sum(costs.values()),
        "cost_basis": "Copilot AI credits",
        "tokens": total,
        "unpriced_models": sorted(unpriced),
        "by_agent": agents,
        "total_seconds": round(max(times) - origin, 3),
        "wait_seconds": round(sum(e - s for s, e in merged), 3),
        "wait_intervals": [[rel(s), rel(e)] for s, e in merged],
        "subagents": subagents,
        "tool_seconds": {k: round(v, 3) for k, v in sorted(tool_seconds.items())},
        # One headless Copilot turn never waits idle for a wakeup.
        **timing(max(times) - origin, [], subagents),
    }
