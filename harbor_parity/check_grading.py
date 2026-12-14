# /// script
# requires-python = ">=3.13"
# dependencies = ["litellm==1.77.7", "pandas==2.3.3", "tqdm==4.67.1"]
# ///
"""Offline differential check against upstream; makes no model requests."""

import argparse
import asyncio
import importlib.util
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import litellm
import upstream_grade


async def check(upstream_dir: Path) -> None:
    original, _ = upstream_grade.load_upstream(upstream_dir)
    adapter_path = Path(__file__).parents[1] / "src/researchrubrics/task-template/tests/evaluate.py"
    spec = importlib.util.spec_from_file_location("adapter_grade", adapter_path)
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    model = "openai/gemini-2.5-pro"
    adapter.JUDGE_MODEL = model
    adapter.JUDGE_API_KEY = "offline-test-key"
    adapter.JUDGE_API_BASE = "https://example.invalid/v1"
    audit_dir = tempfile.TemporaryDirectory(prefix="rr-audit-")
    adapter.VERIFIER_DIR = Path(audit_dir.name)
    rubric = {"criterion": "Mentions alpha", "axis": "Explicit Criteria", "weight": 2}
    verdict = {"verdict": "Satisfied", "score": 1.0, "confidence": 0.9, "reasoning": "alpha is present"}
    calls = []

    def response(content=None):
        text = json.dumps(verdict) if content is None else content
        return SimpleNamespace(
            model="gemini-2.5-pro",
            choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            model_dump=lambda **kwargs: {
                "model": "gemini-2.5-pro",
                "offline_fixture": True,
                "choices": [{"message": {"content": text}}],
            },
        )

    async def complete(**kwargs):
        calls.append(kwargs)
        return response()

    def archived_records():
        path = adapter.VERIFIER_DIR / "judge_responses.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]

    native = litellm.acompletion
    litellm.acompletion = complete
    try:
        evaluator = original.RubricEvaluator(
            model=model, api_key="offline-test-key", base_url="https://example.invalid/v1"
        )
        evaluator.token_limits[model] = 200000
        evaluator.pricing[model] = dict(evaluator.pricing[upstream_grade.UPSTREAM_MODEL])
        a = await evaluator._evaluate_single(rubric, "alpha")
        b = await adapter.evaluate_rubric(rubric, "alpha", asyncio.Semaphore(1), 7)
        assert a.score == b["score"] == 1.0
        for field in ("model", "messages", "max_tokens", "response_format"):
            assert calls[0][field] == calls[1][field], field
        assert evaluator.chunk_document("alpha\n\nbeta", max_tokens=2) == adapter.chunk_document("alpha\n\nbeta", max_tokens=2)
        records = archived_records()
        assert len(records) == 1
        assert records[0]["rubric_index"] == 7
        assert records[0]["stage"] == "single"
        assert records[0]["attempt"] == 1
        assert records[0]["judge_model_requested"] == model
        assert records[0]["response"]["offline_fixture"] is True
        assert records[0]["response"]["choices"][0]["message"]["content"] == json.dumps(verdict)
        print("PASS: upstream and adapter judge settings, chunking and indexed raw-response archive")

        malformed = '{"verdict":'
        async def malformed_response(**kwargs):
            return response(malformed)

        litellm.acompletion = malformed_response
        malformed_result = await adapter.evaluate_rubric(
            rubric, "alpha", asyncio.Semaphore(1), 8
        )
        assert malformed_result["verdict"] == "Error"
        assert malformed_result["score"] == 0.0
        assert malformed_result["success"] is False
        assert malformed_result["judge_unavailable"] is False
        records = archived_records()
        assert len(records) == 4, "Malformed responses must be archived on all three attempts"
        for record in records[1:]:
            assert record["rubric_index"] == 8
            assert record["stage"] == "single"
            assert record["response"]["choices"][0]["message"]["content"] == malformed
        assert [record["attempt"] for record in records[1:]] == [1, 2, 3]

        list_payload = '[{"verdict":"Satisfied","score":1}]'
        async def list_response(**kwargs):
            return response(list_payload)

        litellm.acompletion = list_response
        with patch("asyncio.sleep", new=AsyncMock()):
            list_result = await adapter.evaluate_rubric(
                rubric, "alpha", asyncio.Semaphore(1), 9
            )
        assert list_result["verdict"] == "Error"
        assert list_result["score"] == 0.0
        assert list_result["success"] is False
        assert list_result["judge_unavailable"] is False
        records = archived_records()
        assert len(records) == 7, "Valid non-object JSON must also be archived on every attempt"
        for record in records[4:]:
            assert record["rubric_index"] == 9
            assert record["response"]["choices"][0]["message"]["content"] == list_payload
        print("PASS: malformed and non-object responses retain Error=0 semantics and raw evidence")

        chunk_responses = iter([
            response(json.dumps({"relevant_evidence": ["alpha"]})),
            response(),
        ])

        async def chunked_response(**kwargs):
            return next(chunk_responses)

        litellm.acompletion = chunked_response
        chunk_result = await adapter._evaluate_with_chunks(rubric, "alpha", 10)
        assert chunk_result["score"] == 1.0
        records = archived_records()
        assert len(records) == 9
        assert [record["stage"] for record in records[7:]] == ["chunk", "synthesis"]
        assert all(record["rubric_index"] == 10 for record in records[7:])
        assert all(record["attempt"] == 1 for record in records[7:])
        assert records[7]["chunk_num"] == records[7]["total_chunks"] == 1
        print("PASS: chunk and synthesis calls retain indexed raw responses")

        invalid_payloads = [
            ("score=2", json.dumps({"verdict": "Satisfied", "score": 2, "confidence": 0.9, "reasoning": "bad"})),
            ("score=-1", json.dumps({"verdict": "Not Satisfied", "score": -1, "confidence": 0.9, "reasoning": "bad"})),
            ("score=NaN", json.dumps({"verdict": "Satisfied", "score": "NaN", "confidence": 0.9, "reasoning": "bad"})),
            ("verdict/score contradiction (Satisfied vs 0.0)", json.dumps({"verdict": "Satisfied", "score": 0.0, "confidence": 0.9, "reasoning": "bad"})),
            ("verdict/score contradiction (Not Satisfied vs 1.0)", json.dumps({"verdict": "Not Satisfied", "score": 1.0, "confidence": 0.9, "reasoning": "bad"})),
        ]
        for idx, (label, payload) in enumerate(invalid_payloads, start=11):
            async def bad_single(_payload=payload, **kwargs):
                return response(_payload)

            litellm.acompletion = bad_single
            with patch("asyncio.sleep", new=AsyncMock()):
                bad_res = await adapter.evaluate_rubric(rubric, "alpha", asyncio.Semaphore(1), idx)
            assert bad_res["verdict"] == "Error", label
            assert bad_res["score"] == 0.0, label
            assert bad_res["success"] is False, label
            assert bad_res["judge_unavailable"] is False, label

            chunk_bad = iter([
                response(json.dumps({"relevant_evidence": ["alpha"]})),
                response(payload),
            ])

            async def bad_chunked(_it=chunk_bad, **kwargs):
                return next(_it)

            litellm.acompletion = bad_chunked
            try:
                await adapter._evaluate_with_chunks(rubric, "alpha", idx)
            except ValueError:
                pass
            else:
                raise AssertionError(f"_evaluate_with_chunks accepted invalid payload: {label}")
        print("PASS: invalid judge scores (2, -1, NaN) and verdict/score contradictions are rejected in single and chunked paths")

        litellm.acompletion = complete
        with tempfile.TemporaryDirectory(prefix="rr-offline-") as directory:
            root = Path(directory)
            records = [{"sample_id": "fixture", "rubrics": [rubric, {**rubric, "weight": -1}]}]
            (root / "data.jsonl").write_text(json.dumps(records[0]) + "\n")
            (root / "ids.txt").write_text("fixture\n")
            reports = root / "reports"
            reports.mkdir()
            (reports / "fixture.md").write_text("alpha beta")
            args = SimpleNamespace(
                upstream_dir=upstream_dir, data_file=root / "data.jsonl",
                task_ids=root / "ids.txt", reports_dir=reports, output_dir=root / "valid",
            )
            os.environ.update(JUDGE_API_KEY="offline-test-key", JUDGE_API_BASE="https://example.invalid/v1", JUDGE_MODEL=model)
            await upstream_grade.grade(args)
            summary = json.loads((args.output_dir / "summary.json").read_text())
            assert summary["mean"] == 0.5  # Negative weights penalize numerator only.
            print("PASS: real upstream evaluator, complete task set and negative-weight score")

            attempts = {}

            async def recovered(**kwargs):
                task = asyncio.current_task()
                attempts[task] = attempts.get(task, 0) + 1
                if attempts[task] == 1:
                    raise ConnectionError("synthetic retryable outage")
                return response()

            litellm.acompletion = recovered
            args.output_dir = root / "recovered"
            await upstream_grade.grade(args)
            assert json.loads((args.output_dir / "summary.json").read_text())["mean"] == 0.5
            print("PASS: recovered transport errors retain valid upstream scores")

            async def unavailable(**kwargs):
                raise ConnectionError("synthetic permanent outage")

            litellm.acompletion = unavailable
            args.output_dir = root / "failed"
            try:
                await upstream_grade.grade(args)
            except RuntimeError:
                assert (args.output_dir / "failure.json").is_file()
                assert not (args.output_dir / "summary.json").exists()
            else:
                raise AssertionError("Outage was incorrectly reported as a score")
            print("PASS: exhausted judge retries leave attempt unscored")
    finally:
        litellm.acompletion = native
        audit_dir.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream-dir", required=True, type=Path)
    asyncio.run(check(parser.parse_args().upstream_dir))
