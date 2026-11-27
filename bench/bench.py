"""Compare variants of the same task in headless Claude Code (`claude -p`).

Usage:
  uv run python bench/bench.py bench/spec.example.json [--runs 3] [--out bench/results]

The spec names the task, the model and the variants. Each variant is one MCP config
(loaded with --strict-mcp-config) and the tools it may use. Built-in tools are off.
Every run is saved as stream-json, so you can read each tool call afterwards.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import statistics
import subprocess
import time
from pathlib import Path


def run_once(task: str, model: str, variant: dict, path: Path) -> dict:
    cmd = ["claude", "-p", task, "--model", model, "--output-format", "stream-json", "--verbose",
           "--no-session-persistence", "--tools", "", "--strict-mcp-config",
           "--mcp-config", variant["mcp_config"], "--allowedTools", *variant["allowed"]]
    with path.open("w") as f:
        subprocess.run(cmd, stdout=f, stderr=subprocess.DEVNULL, timeout=900, check=False)
    return summarize(path)


def _failed_plan(content: object) -> bool:
    """True if a tool result is a run_plan answer with ok=false."""
    text = content if isinstance(content, str) else json.dumps(content)
    try:
        if isinstance(content, list) and content and content[0].get("type") == "text":
            text = content[0]["text"]
        data = json.loads(text)
    except (ValueError, AttributeError, KeyError, TypeError):
        return False
    return isinstance(data, dict) and data.get("ok") is False


def summarize(path: Path) -> dict:
    calls, failed_plans, result = [], 0, {}
    for line in path.read_text().splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "assistant":
            for c in e["message"].get("content", []):
                if c.get("type") == "tool_use":
                    calls.append(c["name"].split("__")[-1])
        elif e.get("type") == "user" and isinstance(e["message"].get("content"), list):
            for c in e["message"]["content"]:
                if c.get("type") == "tool_result" and _failed_plan(c.get("content")):
                    failed_plans += 1
        elif e.get("type") == "result":
            u = e.get("usage", {})
            result = {"turns": e.get("num_turns"), "cost": e.get("total_cost_usd", 0.0),
                      "seconds": e.get("duration_ms", 0) / 1000, "error": e.get("is_error"),
                      "new_tokens": u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0),
                      "answer": e.get("result", "")}
    return {**result, "calls": calls, "failed_plans": failed_plans, "file": str(path)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("spec")
    ap.add_argument("--runs", type=int)
    ap.add_argument("--out", default="bench/results")
    ap.add_argument("--parallel", type=int, default=4)
    args = ap.parse_args()
    spec = json.loads(Path(args.spec).read_text())
    runs = args.runs or spec.get("runs", 3)
    out = Path(args.out) / time.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True)

    jobs = {}
    with cf.ThreadPoolExecutor(args.parallel) as pool:
        for name, variant in spec["variants"].items():
            for i in range(runs):
                p = out / f"{name}-{i + 1}.jsonl"
                jobs[pool.submit(run_once, spec["task"], spec.get("model", "sonnet"), variant, p)] = name
        results: dict[str, list[dict]] = {}
        for fut in cf.as_completed(jobs):
            results.setdefault(jobs[fut], []).append(fut.result())

    summary = {}
    keys = ("turns", "cost", "seconds", "new_tokens")
    for name, rs in results.items():
        print(f"\n== {name} ({len(rs)} runs)")
        for r in sorted(rs, key=lambda r: r["file"]):
            print(f"  turns={r.get('turns')} cost={r.get('cost', 0):.3f} s={r.get('seconds', 0):.1f} "
                  f"new={r.get('new_tokens')} failed_plans={r['failed_plans']} calls={r['calls']}")
        summary[name] = {k: statistics.mean(r.get(k) or 0 for r in rs) for k in keys}
        summary[name] |= {f"median_{k}": statistics.median(r.get(k) or 0 for r in rs) for k in keys}
        print("  mean  ", {k: round(summary[name][k], 3) for k in keys})
        print("  median", {k: round(summary[name][f"median_{k}"], 3) for k in keys})
    (out / "summary.json").write_text(json.dumps({"spec": spec, "summary": summary, "runs": results}, indent=2))
    print(f"\nSaved to {out}")


if __name__ == "__main__":
    main()
