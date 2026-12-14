# /// script
# requires-python = ">=3.13"
# dependencies = ["huggingface-hub==0.36.0", "toml==0.10.2"]
# ///
"""Prepare and run matched ResearchRubrics parity arms, preserving every attempt.

The original arm runs Codex directly in Docker and uses the original evaluator.
The Harbor arm uses Harbor's installed Codex agent and the adapter verifier.
Build parity/Dockerfile first; both arms use that same pinned image.
"""

import argparse
import concurrent.futures
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import toml
from aggregate import harbor_scores, require_completed_codex

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / "src"))
from researchrubrics.adapter import (
    HF_REVISION,
    ResearchRubricsAdapter,
    load_records,
    select_parity_subset,
)

CODEX_VERSION = "0.118.0"
AGENT_MODEL = "deepseek-v4.1-flash"
AGENT_TIMEOUT = 7200
REASONING_EFFORT = "high"


def dump(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def run_command(command, **kwargs):
    return subprocess.run(command, check=True, **kwargs)


def credentials(env_file: Path, base_url: str) -> dict[str, str]:
    values = {}
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.removeprefix("export ").partition("=")
        if sep and key.strip() == "API_KEY":
            parts = shlex.split(value, comments=True)
            if len(parts) != 1:
                raise ValueError("API_KEY must be a single dotenv value")
            values["API_KEY"] = parts[0]
    if not values.get("API_KEY"):
        raise ValueError("API_KEY is missing or empty")
    env = dict(os.environ)
    for name in ("ORACLE_MODE", "CODEX_AUTH_JSON_PATH", "CODEX_FORCE_AUTH_JSON",
                 "CODEX_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
        env.pop(name, None)
    env.update(values)
    env.update(OPENAI_API_KEY=values["API_KEY"], OPENAI_BASE_URL=base_url,
               JUDGE_API_KEY=values["API_KEY"], JUDGE_API_BASE=base_url,
               JUDGE_MODEL="openai/gemini-2.5-pro", UV_SYSTEM_CERTS="1")
    return env


def codex_config(base_url: str) -> dict:
    # This gateway serves Responses but not OpenAI's /responses/compact.
    # A named custom provider makes Codex 0.118 use its normal model-based
    # compaction path instead of the unsupported OpenAI-only endpoint.
    return {
        "model_provider": "parity_gateway", "web_search": "disabled",
        "model_providers": {"parity_gateway": {
            "name": "Parity Gateway", "base_url": base_url,
            "env_key": "OPENAI_API_KEY", "wire_api": "responses",
            "requires_openai_auth": False,
        }},
    }


def prepare(args) -> None:
    workspace = args.workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    tasks = workspace / "tasks-codex"
    if tasks.exists():
        raise ValueError("Prepared tasks already exist; use a new workspace for changes")
    records = sorted(select_parity_subset(load_records()), key=lambda r: r["sample_id"])
    ids = [record["sample_id"] for record in records]
    if len(ids) != 10:
        raise ValueError(f"Expected 10 tasks, got {len(ids)}")
    data = workspace / "parity-data.jsonl"
    data.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records))
    (workspace / "parity-task-ids.txt").write_text("\n".join(ids) + "\n")
    image_info = json.loads(subprocess.check_output(["docker", "image", "inspect", args.image], text=True))[0]
    # Local content ID ensures both arms use the exact same built image.
    image = image_info["Id"]
    ResearchRubricsAdapter(output_dir=tasks, data_file=data).run()
    for task in sorted(tasks.iterdir()):
        config_path = task / "task.toml"
        config = toml.loads(config_path.read_text())
        config["environment"]["docker_image"] = image
        config_path.write_text(toml.dumps(config))
        # Keep a buildable public source description alongside the image pin.
        for name in ("Dockerfile", "web.py", "AGENTS.md"):
            shutil.copy2(PACKAGE / "parity" / name, task / "environment" / name)
        if args.ca_bundle:
            # Local verifier build only; never copy this bundle into public artifacts.
            folder = task / "tests"
            shutil.copy2(args.ca_bundle, folder / "local-trust.pem")
            df = folder / "Dockerfile"
            lines = df.read_text().splitlines()
            after_from = next(i + 1 for i, line in enumerate(lines) if line.startswith("FROM "))
            lines[after_from:after_from] = [
                "COPY local-trust.pem /usr/local/share/local-trust.pem",
                "RUN cp /usr/local/share/local-trust.pem /etc/ssl/certs/ca-certificates.crt",
                "ENV SSL_CERT_FILE=/usr/local/share/local-trust.pem REQUESTS_CA_BUNDLE=/usr/local/share/local-trust.pem",
            ]
            df.write_text("\n".join(lines) + "\n")
    manifest = {
        "dataset_revision": HF_REVISION, "task_ids": ids, "image_id": image,
        "codex_version": CODEX_VERSION, "agent_model": AGENT_MODEL,
        "judge_model": "gemini-2.5-pro", "reasoning_effort": REASONING_EFFORT,
        "timeout_sec": AGENT_TIMEOUT, "base_url": args.base_url,
        "search": {"tool": "ddgs", "version": "9.16.1", "backend": "bing"},
        "native_web_search": "disabled; explicit shared web search/fetch tools provided",
        "codex_config": codex_config(args.base_url),
        "instruction_sha256": {p.name: hashlib.sha256((p / "instruction.md").read_bytes()).hexdigest()
                               for p in tasks.iterdir()},
        "local_ca_injected": bool(args.ca_bundle),
    }
    dump(workspace / "run-manifest.json", manifest)
    print(f"Prepared {len(ids)} tasks; image {image}")


def original_task(workspace: Path, directory: Path, sample_id: str, manifest: dict, env: dict) -> dict:
    trial = directory / sample_id
    trial.mkdir()
    task = workspace / "tasks-codex" / sample_id
    prompt = (task / "instruction.md").read_text()
    container = "rr-original-" + uuid.uuid4().hex[:12]
    started = time.time()
    result = {"task_id": sample_id, "status": "running", "side": "original"}
    try:
        run_command(["docker", "run", "-d", "--name", container, "--cpus", "1", "--memory", "2g",
                     "-w", "/app", manifest["image_id"], "sleep", "infinity"], stdout=subprocess.DEVNULL)
        run_command(["docker", "exec", container, "mkdir", "-p", "/installed-agent/codex-home", "/tmp/codex-secrets", "/logs/agent"])
        config_file = trial / "codex-config.toml"
        config_file.write_text(toml.dumps(codex_config(manifest["base_url"])))
        run_command(["docker", "cp", str(config_file), f"{container}:/installed-agent/codex-home/config.toml"], stdout=subprocess.DEVNULL)
        # The same auth file layout as Harbor; credentials stay inside the
        # container and are never copied into the artifact directory.
        setup = "import json,os,pathlib; p=pathlib.Path('/tmp/codex-secrets/auth.json'); p.write_text(json.dumps({'OPENAI_API_KEY':os.environ['OPENAI_API_KEY']})); p.chmod(0o600); pathlib.Path('/installed-agent/codex-home/auth.json').symlink_to(p)"
        run_command(["docker", "exec", "-e", "OPENAI_API_KEY", container, "python", "-c", setup], env=env)
        command = ["docker", "exec", "-e", "OPENAI_API_KEY", "-e", "OPENAI_BASE_URL",
                   "-e", "CODEX_HOME=/installed-agent/codex-home", container,
                   "codex", "exec", "--dangerously-bypass-approvals-and-sandbox",
                   "--skip-git-repo-check", "--model", AGENT_MODEL, "--json", "--enable", "unified_exec",
                   "-c", f"model_reasoning_effort={REASONING_EFFORT}", "-c", "web_search=disabled", "--", prompt]
        (trial / "instruction.md").write_text(prompt)
        with (trial / "codex.jsonl").open("w") as output:
            completed = subprocess.run(command, env=env, stdout=output, stderr=subprocess.STDOUT, timeout=AGENT_TIMEOUT, check=False)
        if completed.returncode:
            raise RuntimeError(f"Codex exited with status {completed.returncode}")
        # Exit status alone is insufficient: verify Codex completed its turn.
        require_completed_codex(trial / "codex.jsonl")
        copied = subprocess.run(["docker", "cp", f"{container}:/app/report.md", str(directory / "reports" / f"{sample_id}.md")], capture_output=True, check=False)
        result.update(status="completed", report_present=copied.returncode == 0)
    except Exception as exc:  # noqa: BLE001 -- preserve failed trial evidence and clean up its container
        result.update(status="unscored", error=str(exc).replace(env["API_KEY"], "<redacted>"))
    finally:
        subprocess.run(["docker", "cp", f"{container}:/installed-agent/codex-home/sessions", str(trial / "sessions")], capture_output=True, check=False)
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False)
        result["duration_sec"] = round(time.time() - started, 3)
        dump(trial / "result.json", result)
    return result


def experiment(args) -> None:
    workspace = args.workspace.resolve()
    manifest = json.loads((workspace / "run-manifest.json").read_text())
    if manifest.get("codex_config") != codex_config(manifest["base_url"]):
        raise ValueError("Prepared Codex settings differ from this runner; prepare a fresh workspace")
    ids = manifest["task_ids"][:5] if args.round == "sanity" else manifest["task_ids"]
    directory = workspace / "runs" / args.round / args.side
    if directory.exists():
        raise ValueError("Attempt already exists; do not overwrite or silently retry")
    env = credentials(args.env_file, manifest["base_url"])
    directory.mkdir(parents=True)
    (directory / "task-ids.txt").write_text("\n".join(ids) + "\n")
    if args.side == "original":
        (directory / "reports").mkdir()
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            results = list(pool.map(lambda sample_id: original_task(workspace, directory, sample_id, manifest, env), ids))
        dump(directory / "agent-results.json", results)
        if any(result["status"] != "completed" for result in results):
            raise RuntimeError("Original arm has execution failures; inspect preserved trials before grading")
        command = ["uv", "run", "--script", str(PACKAGE / "parity/upstream_grade.py"),
                   "--upstream-dir", str(args.upstream_dir), "--data-file", str(workspace / "parity-data.jsonl"),
                   "--task-ids", str(directory / "task-ids.txt"), "--reports-dir", str(directory / "reports"),
                   "--output-dir", str(directory / "grading")]
        with (directory / "grading.log").open("w") as output:
            run_command(command, env=env, stdout=output, stderr=subprocess.STDOUT)
    else:
        config = {
            "job_name": "job", "jobs_dir": str(directory), "n_attempts": 1,
            "orchestrator": {"type": "local", "n_concurrent_trials": args.concurrency,
                             "retry": {"max_retries": 0}},
            "environment": {"type": "docker", "force_build": False, "delete": True},
            "agents": [{"name": "codex", "model_name": "openai/" + AGENT_MODEL,
                        "base_url": manifest["base_url"], "model_api_key_name": "API_KEY",
                        "override_timeout_sec": AGENT_TIMEOUT,
                        "kwargs": {"version": CODEX_VERSION, "reasoning_effort": REASONING_EFFORT,
                                   "web_search": "disabled", "config": codex_config(manifest["base_url"])}}],
            "verifier": {"env": {"JUDGE_API_KEY": "${API_KEY}", "JUDGE_API_BASE": manifest["base_url"],
                                 "JUDGE_MODEL": "openai/gemini-2.5-pro", "ORACLE_MODE": ""}},
            "datasets": [{"path": str(workspace / "tasks-codex"), "task_names": ids}],
            "artifacts": ["/app/report.md"],
        }
        dump(directory / "job-config.json", config)
        with (directory / "harbor.log").open("w") as output:
            run_command([str(args.harbor), "run", "-c", str(directory / "job-config.json"), "-y"],
                        env=env, stdout=output, stderr=subprocess.STDOUT)
        result = json.loads((directory / "job/result.json").read_text())
        stats = result["stats"]
        if stats["n_errored_trials"] or stats["n_completed_trials"] != len(ids):
            raise RuntimeError("Harbor arm has incomplete/unscored trials; do not report a mean")
        harbor_scores(directory, set(ids))
    print(f"Completed {args.side} {args.round}: {len(ids)} tasks; artifacts {directory}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("--image", required=True)
    prep.add_argument("--base-url", default="https://app.ppapi.ai/v1")
    prep.add_argument("--ca-bundle", type=Path)
    run = commands.add_parser("run")
    run.add_argument("--side", choices=["original", "harbor"], required=True)
    run.add_argument("--round", choices=["sanity", "1", "2", "3"], required=True)
    run.add_argument("--env-file", type=Path, required=True)
    run.add_argument("--upstream-dir", type=Path, required=True)
    run.add_argument("--harbor", type=Path, required=True)
    run.add_argument("--concurrency", type=int, choices=[1, 2], default=2)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args)
    else:
        experiment(args)


if __name__ == "__main__":
    main()
