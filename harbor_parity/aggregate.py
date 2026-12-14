"""Aggregate complete matched runs. Never convert missing/failed trials to zero."""

import argparse
import json
import math
import statistics
from pathlib import Path


def require_completed_codex(path: Path) -> None:
    """A successful harness/verifier process does not prove model completion."""
    terminal = None
    for line in path.read_text().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") in {"turn.completed", "turn.failed"}:
            terminal = event["type"]
    if terminal != "turn.completed":
        raise ValueError(f"Codex did not complete successfully: {path}")


def harbor_scores(directory: Path, expected: set[str]) -> dict[str, float]:
    scores = {}
    for path in directory.glob("job/*/result.json"):
        result = json.loads(path.read_text())
        if result.get("exception_info") or result.get("reward_valid") is False:
            raise ValueError(f"Unscored Harbor trial: {path.parent.name}")
        require_completed_codex(path.parent / "agent/codex.txt")
        task_id = Path(result["task_id"]["path"]).name
        if task_id in scores:
            raise ValueError(f"Duplicate Harbor task: {task_id}")
        reward = result.get("verifier_result", {}).get("rewards", {}).get("reward")
        if not isinstance(reward, (int, float)) or not math.isfinite(reward):
            raise ValueError(f"Missing/nonfinite reward: {task_id}")
        scores[task_id] = float(reward)
    if set(scores) != expected:
        raise ValueError(f"Harbor task set mismatch: {set(scores) ^ expected}")
    return scores


def aggregate(workspace: Path, rounds: list[str]) -> dict:
    manifest = json.loads((workspace / "run-manifest.json").read_text())
    ids = manifest["task_ids"][:5] if rounds == ["sanity"] else manifest["task_ids"]
    expected = set(ids)
    per_task = {"original": [], "harbor": []}
    for repetition in rounds:
        root = workspace / "runs" / repetition
        original = json.loads((root / "original/grading/summary.json").read_text())
        if original.get("status") != "completed" or set(original["per_task_scores"]) != expected:
            raise ValueError(f"Incomplete original run {repetition}")
        scores = original["per_task_scores"]
        if not all(isinstance(x, (int, float)) and math.isfinite(x) for x in scores.values()):
            raise ValueError(f"Nonfinite original score in run {repetition}")
        per_task["original"].append(scores)
        per_task["harbor"].append(harbor_scores(root / "harbor", expected))
    output = {"rounds": rounds, "task_count": len(ids), "per_task_scores": per_task}
    means = {}
    for side, runs in per_task.items():
        values = [statistics.mean(run.values()) for run in runs]
        means[side] = values
        output[side] = {"runs": values, "mean": statistics.mean(values),
                        "sample_sem": statistics.stdev(values) / math.sqrt(len(values)) if len(values) > 1 else None}
    output["run_ranges_overlap"] = max(means["original"]) >= min(means["harbor"]) and max(means["harbor"]) >= min(means["original"])
    output["per_task_mean_mse"] = statistics.mean(
        (statistics.mean(run[task] for run in per_task["original"])
         - statistics.mean(run[task] for run in per_task["harbor"])) ** 2
        for task in ids
    )
    output["meets_minimum_run_count"] = len(rounds) >= 2 and "sanity" not in rounds
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--rounds", nargs="+", choices=["sanity", "1", "2", "3"], required=True)
    args = parser.parse_args()
    if len(args.rounds) != len(set(args.rounds)) or ("sanity" in args.rounds and len(args.rounds) > 1):
        parser.error("Use distinct formal rounds, or sanity alone")
    try:
        result = aggregate(args.workspace, args.rounds)
    except (ValueError, FileNotFoundError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))
