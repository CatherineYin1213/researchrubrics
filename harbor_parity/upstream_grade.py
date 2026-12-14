# /// script
# requires-python = ">=3.13"
# dependencies = ["litellm==1.77.7", "pandas==2.3.3", "tqdm==4.67.1"]
# ///
"""Grade parity reports with the pinned, unmodified upstream evaluator.

Run with uv run parity/upstream_grade.py --help. The caller supplies the
upstream checkout, pinned dataset, selected IDs and independently generated
reports. Credentials come from the environment, never command-line arguments.
"""

import argparse
import asyncio
import importlib.util
import json
import os
import subprocess
from pathlib import Path

UPSTREAM_COMMIT_PREFIX = "2dc80e2"
UPSTREAM_MODEL = "litellm_proxy/gemini/gemini-2.5-pro-preview-06-05"


def load_inputs(data_file: Path, ids_file: Path) -> list[dict]:
    ids = [line.strip() for line in ids_file.read_text().splitlines() if line.strip()]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("Task IDs must be nonempty and unique")
    records = [json.loads(line) for line in data_file.read_text().split("\n") if line.strip()]
    by_id = {record["sample_id"]: record for record in records}
    if len(by_id) != len(records):
        raise ValueError("Duplicate sample IDs in dataset")
    missing = set(ids) - by_id.keys()
    if missing:
        raise ValueError(f"Unknown task IDs: {sorted(missing)}")
    return [by_id[sample_id] for sample_id in ids]


def load_upstream(root: Path):
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True
    ).strip()
    if not revision.startswith(UPSTREAM_COMMIT_PREFIX):
        raise ValueError(f"Expected upstream {UPSTREAM_COMMIT_PREFIX}, got {revision}")
    changes = subprocess.check_output(
        ["git", "diff", "HEAD", "--", "src"], cwd=root, text=True
    )
    if changes:
        raise ValueError("Upstream src must be unmodified")
    path = root / "src/evaluate_rubrics/evaluate_single_report.py"
    spec = importlib.util.spec_from_file_location("researchrubrics_upstream", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, revision


async def grade(args) -> None:
    records = load_inputs(args.data_file, args.task_ids)
    upstream, revision = load_upstream(args.upstream_dir)
    if args.output_dir.exists():
        raise ValueError("Output directory already exists; preserve previous attempts")
    key = os.environ.get("JUDGE_API_KEY") or os.environ.get("API_KEY")
    base = os.environ.get("JUDGE_API_BASE")
    if not key or not base:
        raise ValueError("Set JUDGE_API_KEY (or API_KEY) and JUDGE_API_BASE")
    model = os.environ.get("JUDGE_MODEL", "openai/gemini-2.5-pro")
    args.output_dir.mkdir(parents=True)
    evaluator = upstream.RubricEvaluator(
        api_key=key, base_url=base, model=model, max_concurrent=20
    )
    # Upstream tables are keyed only by its obsolete proxy model name. Keep
    # those exact limits/prices while configuring the agreed Gemini 2.5 Pro route.
    evaluator.token_limits[model] = evaluator.token_limits[UPSTREAM_MODEL]
    evaluator.pricing[model] = dict(evaluator.pricing[UPSTREAM_MODEL])
    native_completion = upstream.litellm.acompletion
    response_log = args.output_dir / "judge_responses.jsonl"
    transport_errors = []
    last_call_outcome = {}
    current_id = None

    async def recorded_completion(*pos, **kwargs):
        try:
            response = await native_completion(*pos, **kwargs)
        except Exception as exc:
            # Record transport failures separately from upstream's Error=0
            # parser behavior; outages cannot become benchmark scores.
            transport_errors.append({"sample_id": current_id, "type": type(exc).__name__})
            last_call_outcome[asyncio.current_task()] = "error"
            raise
        last_call_outcome[asyncio.current_task()] = "response"
        with response_log.open("a") as handle:
            handle.write(json.dumps({
                "sample_id": current_id,
                "response": response.model_dump(mode="json"),
            }) + "\n")
        return response

    upstream.litellm.acompletion = recorded_completion
    scores = {}
    rubric_rows = []
    try:
        for record in records:
            sample_id = record["sample_id"]
            current_id = sample_id
            report = args.reports_dir / f"{sample_id}.md"
            # An absent/empty report is a genuine no-submission outcome. The
            # agent runner must separately reject infrastructure-failed trials.
            try:
                text = report.read_text(encoding="utf-8") if not report.is_symlink() else ""
            except (FileNotFoundError, UnicodeDecodeError):
                text = ""
            if not text.strip():
                scores[sample_id] = 0.0
                (args.output_dir / f"{sample_id}.json").write_text(json.dumps({
                    "sample_id": sample_id, "score": 0.0, "status": "no_submission"
                }, indent=2) + "\n")
                continue
            last_call_outcome.clear()
            frame = await evaluator.evaluate_all_rubrics(
                record["rubrics"], {sample_id: report.resolve()}, save_results=False
            )
            rows = frame.to_dict(orient="records")
            for row in rows:
                row["sample_id"] = sample_id
            (args.output_dir / f"{sample_id}.json").write_text(
                json.dumps(rows, indent=2, default=str) + "\n"
            )
            if "error" in last_call_outcome.values():
                raise RuntimeError(f"Judge request failed for {sample_id}; attempt is unscored")
            if len(rows) != len(record["rubrics"]) or not any(row["success"] for row in rows):
                raise RuntimeError(f"Incomplete or wholly unparseable grading for {sample_id}")
            numerator = sum(row["score"] * rubric["weight"]
                            for row, rubric in zip(rows, record["rubrics"], strict=True))
            denominator = sum(r["weight"] for r in record["rubrics"] if r["weight"] > 0)
            scores[sample_id] = numerator / denominator if denominator > 0 else 0.0
            rubric_rows.extend(rows)
    except Exception as exc:  # noqa: BLE001 -- write an unscored failure before propagating it
        message = str(exc).replace(key, "<redacted>")
        (args.output_dir / "failure.json").write_text(json.dumps({
            "status": "unscored", "error": message,
            "transport_errors": transport_errors,
        }, indent=2) + "\n")
        raise RuntimeError(message) from None
    finally:
        upstream.litellm.acompletion = native_completion
    summary = {
        "status": "completed", "upstream_revision": revision,
        "judge_model_requested": model, "task_count": len(records),
        "per_task_scores": scores, "mean": sum(scores.values()) / len(records),
        "tokens": sum(row["tokens_used"] for row in rubric_rows),
        "cost_usd_upstream_pricing_estimate": sum(row["cost"] for row in rubric_rows),
    }
    (args.output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ["upstream-dir", "data-file", "task-ids", "reports-dir", "output-dir"]:
        parser.add_argument(f"--{name}", type=Path, required=True)
    asyncio.run(grade(parser.parse_args()))


if __name__ == "__main__":
    main()
