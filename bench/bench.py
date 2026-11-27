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
    try:
        with path.open("w") as f, path.with_suffix(".err").open("w") as err:
            subprocess.run(cmd, stdout=f, stderr=err, timeout=900, check=False)
    except (subprocess.TimeoutExpired, OSError) as e:  # one bad run must not stop the benchmark
        return {"calls": [], "failed_plans": 0, "file": str(path), "crash": type(e).__name__}
    try:
        return summarize(path)
    except (KeyError, TypeError, AttributeError) as e:  # a malformed event line
        return {"calls": [], "failed_plans": 0, "file": str(path), "crash": f"unreadable output ({type(e).__name__})"}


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
    plan_ids: set[str] = set()  # tool_use ids of run_plan calls
    for line in path.read_text().splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "assistant":
            for c in e["message"].get("content", []):
                if c.get("type") == "tool_use":
                    calls.append(c["name"].split("__")[-1])
                    if c["name"].endswith("run_plan"):
                        plan_ids.add(c.get("id"))
        elif e.get("type") == "user" and isinstance(e["message"].get("content"), list):
            for c in e["message"]["content"]:
                if (c.get("type") == "tool_result" and c.get("tool_use_id") in plan_ids
                        and _failed_plan(c.get("content"))):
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
    for name, v in spec["variants"].items():
        if not v.get("allowed"):
            ap.error(f"variant {name!r} needs a non-empty 'allowed' list")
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
    run_no = lambda r: int(Path(r["file"]).stem.rsplit("-", 1)[1])  # noqa: E731
    for name, rs in results.items():
        print(f"\n== {name} ({len(rs)} runs)")
        for r in sorted(rs, key=run_no):
            if r.get("turns") is None:
                print(f"  run {run_no(r)}: no result ({r.get('crash', 'see .err file')})")
                continue
            print(f"  turns={r['turns']} cost={r['cost']:.3f} s={r['seconds']:.1f} new={r['new_tokens']} "
                  f"failed_plans={r['failed_plans']} error={r['error']} calls={r['calls']}")
        good = [r for r in rs if r.get("turns") is not None and not r.get("error")]
        if not good:
            print("  no successful runs")
            continue
        summary[name] = {"runs_used": len(good), "runs_left_out": len(rs) - len(good)}
        summary[name] |= {k: statistics.mean(r[k] for r in good) for k in keys}
        summary[name] |= {f"median_{k}": statistics.median(r[k] for r in good) for k in keys}
        print(f"  used {len(good)} of {len(rs)} runs (crashed or errored runs are left out)")
        print("  mean  ", {k: round(summary[name][k], 3) for k in keys})
        print("  median", {k: round(summary[name][f"median_{k}"], 3) for k in keys})
    (out / "summary.json").write_text(json.dumps({"spec": spec, "summary": summary, "runs": results}, indent=2))
    print(f"\nSaved to {out}")


if __name__ == "__main__":
    main()
