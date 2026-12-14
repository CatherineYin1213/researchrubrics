"""Continue a running sanity pair through three rounds, with fail-closed checks.

This controller never retries or overwrites attempts, changes models, or publishes
results. Its integrity checks do not replace scientific review of the results.
"""

import argparse
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from aggregate import aggregate, require_completed_codex


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def process_identity(pid):
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "lstart=,comm="],
        capture_output=True, text=True, check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def tool_evidence(path):
    require_completed_codex(path)
    successes = {"search": 0, "fetch": 0}
    for line in path.read_text().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item", {})
        if event.get("type") != "item.completed" or item.get("exit_code") != 0:
            continue
        command = item.get("command", "")
        output = item.get("aggregated_output", "")
        for tool in successes:
            if f"web {tool} " in command and "http" in output:
                successes[tool] += 1
    if not all(successes.values()):
        raise ValueError(f"Research tools need review: {path}, {successes}")
    return successes


def stage_check(workspace, stage):
    result = aggregate(workspace, [stage])
    root = workspace / "runs" / stage
    evidence = {"original": {}, "harbor": {}}
    for task_id in result["per_task_scores"]["original"][0]:
        trial = root / "original" / task_id
        status = json.loads((trial / "result.json").read_text())
        if status.get("status") != "completed" or not status.get("report_present"):
            raise ValueError(f"Original report needs review: {task_id}")
        evidence["original"][task_id] = tool_evidence(trial / "codex.jsonl")
    judge_models = set()
    for trial in (root / "harbor/job").glob("*/result.json"):
        task_id = Path(json.loads(trial.read_text())["task_id"]["path"]).name
        evidence["harbor"][task_id] = tool_evidence(trial.parent / "agent/codex.txt")
        summary = json.loads((trial.parent / "verifier/summary.json").read_text())
        judge_models.update(summary.get("judge_models_served", []))
    for line in (root / "original/grading/judge_responses.jsonl").read_text().splitlines():
        judge_models.add(json.loads(line)["response"].get("model"))
    if judge_models != {"gemini-2.5-pro"}:
        raise ValueError(f"Unexpected served judge models: {judge_models}")
    # Score disagreement is recorded, never used to selectively rerun tasks.
    result["research_tool_evidence"] = evidence
    result["judge_models_served"] = sorted(judge_models)
    write_json(workspace / f"checked-{stage}.json", result)
    return result


def source_hashes():
    folder = Path(__file__).resolve().parent
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.glob("*.py"))}


def main(args):
    workspace = args.workspace.resolve()
    status_file = workspace / "continuation-status.json"
    # Keep the lock held for the entire process, preventing duplicate controllers.
    with (workspace / "continuation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = {"pid": os.getpid(), "status": "waiting_for_sanity",
                 "stage": "sanity", "source_hashes": source_hashes()}

        def update(**values):
            state.update(values, updated_at_epoch=time.time())
            write_json(status_file, state)
            print(json.dumps({k: state[k] for k in ("status", "stage")}), flush=True)

        try:
            update()
            identities = {pid: process_identity(pid) for pid in args.sanity_pids}
            deadline = time.monotonic() + 12 * 3600
            while any(identity and process_identity(pid) == identity
                      for pid, identity in identities.items()):
                if time.monotonic() > deadline:
                    raise TimeoutError("Sanity did not finish within twelve hours")
                time.sleep(30)
            stage_check(workspace, "sanity")
            update(status="sanity_checked")
            for stage in ("1", "2", "3"):
                if source_hashes() != state["source_hashes"]:
                    raise ValueError("Runner source changed; review before continuing")
                if (workspace / "runs" / stage).exists():
                    raise ValueError(f"Round {stage} exists; refusing to repeat or overwrite")
                update(stage=stage, status="running")
                processes = []
                handles = []
                try:
                    for side in ("original", "harbor"):
                        command = ["uv", "run", "--script", str(Path(__file__).with_name("run.py")),
                                   "--workspace", str(workspace), "run", "--side", side,
                                   "--round", stage, "--env-file", str(args.env_file),
                                   "--upstream-dir", str(args.upstream_dir),
                                   "--harbor", str(args.harbor), "--concurrency", "1"]
                        output = (workspace / f"round-{stage}-{side}.log").open("x")
                        handles.append(output)
                        processes.append(subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT))
                    # Both sides finish the current stage; a failure blocks later rounds.
                    while any(p.poll() is None for p in processes):
                        time.sleep(30)
                    if any(p.returncode != 0 for p in processes):
                        raise RuntimeError(f"Round {stage} runner failed; see preserved logs")
                finally:
                    for handle in handles:
                        handle.close()
                stage_check(workspace, stage)
                update(status="stage_checked")
            result = aggregate(workspace, ["1", "2", "3"])
            write_json(workspace / "parity-results.json", result)
            update(status="completed_awaiting_review",
                   run_ranges_overlap=result["run_ranges_overlap"])
        except Exception as exc:
            update(status="stopped_needs_review", error=str(exc))
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("workspace", "env-file", "upstream-dir", "harbor"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--sanity-pids", nargs=2, type=int, required=True)
    try:
        main(parser.parse_args())
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Continuation stopped: {exc}", file=sys.stderr)
        sys.exit(1)
