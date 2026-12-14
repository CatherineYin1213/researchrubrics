"""Aggregate scored matched runs, retaining valid agent-budget outcomes."""

import argparse
import json
import math
import statistics
from pathlib import Path


TIMEOUT_POLICY = {'should_retry': False, 'should_grade': True, 'has_valid_reward': True}


def native_score_eligible(result: dict) -> bool:
    return result.get('status') == 'completed' or (
        result.get('status') == 'timed_out' and result.get('failure_type') == 'agent_timeout'
        and result.get('score_eligible') is True and result.get('error_policy') == TIMEOUT_POLICY)


def valid_harbor_timeout(result: dict) -> bool:
    error = result.get('exception_info') or {}
    return (result.get('reward_valid') is True
            and error.get('exception_type') == 'AgentTimeoutError'
            and error.get('policy') == TIMEOUT_POLICY
            and not any(step.get('exception_info') for step in result.get('step_results') or []))


def require_valid_harbor_result(result: dict) -> None:
    # Retain the framework's reward validity and error classification separately.
    # Other exception classes still require explicit review in this runner.
    if result.get('reward_valid') is not True:
        raise ValueError('Harbor reward is invalid or validity is missing')
    errors = [step.get('exception_info') for step in result.get('step_results') or []]
    if any(errors) or (result.get('exception_info') and not valid_harbor_timeout(result)):
        raise ValueError('Harbor exception is not an accepted agent-budget outcome')


def require_completed_codex(path: Path) -> None:
    """A successful harness/verifier process does not prove model completion."""
    terminal = None
    for line in path.read_text().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        # Mixed stdout may contain valid JSON strings from command output.
        # Only event objects can establish a completed or failed Codex turn.
        if not isinstance(event, dict):
            continue
        if event.get("type") in {"turn.completed", "turn.failed"}:
            terminal = event["type"]
    if terminal != "turn.completed":
        raise ValueError(f"Codex did not complete successfully: {path}")


def harbor_scores(directory: Path, expected: set[str]) -> dict[str, float]:
    scores = {}
    for path in directory.glob("job/*/result.json"):
        result = json.loads(path.read_text())
        require_valid_harbor_result(result)
        if not valid_harbor_timeout(result):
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
    ids = manifest["sanity_task_ids"] if rounds == ["sanity"] else manifest["task_ids"]
    expected = set(ids)
    per_task = {"original": [], "harbor": []}
    timeout_outcomes = []
    for repetition in rounds:
        root = workspace / "runs" / repetition
        original = json.loads((root / "original/grading/summary.json").read_text())
        if original.get("status") != "completed" or set(original["per_task_scores"]) != expected:
            raise ValueError(f"Incomplete original run {repetition}")
        scores = original["per_task_scores"]
        if not all(isinstance(x, (int, float)) and math.isfinite(x) for x in scores.values()):
            raise ValueError(f"Nonfinite original score in run {repetition}")
        for task_id in ids:
            trial = root / 'original' / task_id
            status = json.loads((trial / 'result.json').read_text())
            if not native_score_eligible(status):
                raise ValueError(f'Unscored original trial: {repetition}/{task_id}')
            if status['status'] == 'timed_out':
                timeout_outcomes.append({'round': repetition, 'side': 'original',
                                         'task_id': task_id, 'score': scores[task_id]})
            else:
                require_completed_codex(trial / 'codex.jsonl')
        per_task["original"].append(scores)
        per_task["harbor"].append(harbor_scores(root / "harbor", expected))
        for path in (root / 'harbor/job').glob('*/result.json'):
            result = json.loads(path.read_text())
            if valid_harbor_timeout(result):
                task_id = Path(result['task_id']['path']).name
                timeout_outcomes.append({'round': repetition, 'side': 'harbor',
                                         'task_id': task_id, 'score': per_task['harbor'][-1][task_id]})
    output = {"rounds": rounds, "task_count": len(ids), "per_task_scores": per_task}
    output['valid_agent_timeout_outcomes'] = timeout_outcomes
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
