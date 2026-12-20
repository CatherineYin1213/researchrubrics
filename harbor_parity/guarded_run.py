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
from guarded_aggregate import TIMEOUT_POLICY, harbor_scores, native_score_eligible, require_completed_codex

PARITY_DIR = Path(__file__).resolve().parent
PACKAGE = PARITY_DIR.parent
_adapter_src = os.environ.get("RR_ADAPTER_SRC")
sys.path.insert(0, str(Path(_adapter_src) if _adapter_src else PACKAGE / "src"))
from researchrubrics.adapter import (
    HF_REVISION,
    ResearchRubricsAdapter,
    load_records,
    select_parity_subset,
)

CODEX_VERSION = "0.118.0"
AGENT_MODEL = "deepseek-v4.1-flash"
AGENT_TIMEOUT = 7200
# Compact well before the gateway's observed failures near 240k input tokens.
# This is a harness threshold, not a claim about the model's context capacity.
AUTO_COMPACT_TOKEN_LIMIT = 131072
REASONING_EFFORT = "high"
JUDGE_MODEL = "gemini-2.5-pro"
JUDGE_PROVIDER = "openai"
JUDGE_MODELS_EXPECTED = [JUDGE_MODEL]


def judge_config() -> dict:
    return {"model": JUDGE_MODEL, "provider": JUDGE_PROVIDER,
            "max_tokens": 50000, "response_format": "json_object",
            "temperature": "upstream omitted", "reasoning_effort": "upstream omitted",
            "model_identity": "Gateway-reported identifier; backend weights not independently verified"}


def dump(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def run_command(command, **kwargs):
    return subprocess.run(command, check=True, **kwargs)


def credentials(env_file: Path, base_url: str, agent_base_url: str | None = None,
                judge_base_url: str | None = None, *,
                agent_api_key_env: str = "API_KEY",
                judge_api_key_env: str = "API_KEY",
                host_judge: bool = False) -> dict[str, str]:
    wanted = {agent_api_key_env, judge_api_key_env}
    values = {}
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.removeprefix("export ").partition("=")
        k = key.strip()
        if sep and k in wanted:
            parts = shlex.split(value, comments=True)
            if len(parts) != 1:
                raise ValueError(f"{k} must be a single dotenv value")
            values[k] = parts[0]
    for k in wanted:
        if not values.get(k):
            raise ValueError(f"{k} is missing or empty")
    env = dict(os.environ)
    for name in ("ORACLE_MODE", "CODEX_AUTH_JSON_PATH", "CODEX_FORCE_AUTH_JSON",
                 "CODEX_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "JUDGE_API_VERSION", "JUDGE_REASONING_EFFORT", "JUDGE_TEMPERATURE", "JUDGE_RESPONSE_FORMAT", "JUDGE_MAX_TOKENS", "JUDGE_MAX_CONCURRENT"):
        env.pop(name, None)
    env.update(values)
    resolved_judge_base = judge_base_url or base_url
    if host_judge:
        resolved_judge_base = resolved_judge_base.replace("://host.docker.internal", "://127.0.0.1")
    env.update(OPENAI_API_KEY=values[agent_api_key_env], OPENAI_BASE_URL=agent_base_url or base_url,
               JUDGE_API_KEY=values[judge_api_key_env], JUDGE_API_BASE=resolved_judge_base,
               JUDGE_MODEL=JUDGE_PROVIDER + "/" + JUDGE_MODEL,
               UV_SYSTEM_CERTS="1")
    return env


def codex_config(base_url: str, agent_base_url: str | None = None) -> dict:
    # This gateway serves Responses but not OpenAI's /responses/compact.
    # A named custom provider makes Codex 0.118 use its normal model-based
    # compaction path instead of the unsupported OpenAI-only endpoint.
    return {
        "model_provider": "parity_gateway", "web_search": "disabled",
        "model_auto_compact_token_limit": AUTO_COMPACT_TOKEN_LIMIT,
        "developer_instructions": (PARITY_DIR / "research_policy.md").read_text(),
        # Codex's generic-model instructions refer to apply_patch, but its
        # fallback tool roster omits the handler unless explicitly enabled.
        # Both arms receive this same config; no benchmark prompt is changed.
        "features": {"apply_patch_freeform": True},
        "model_providers": {"parity_gateway": {
            "name": "Parity Gateway", "base_url": agent_base_url or base_url,
            "env_key": "OPENAI_API_KEY", "wire_api": "responses",
            "requires_openai_auth": False,
        }},
    }


def prepare(args) -> None:
    workspace = args.workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    judge_base_url = args.judge_base_url or args.base_url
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
        config["verifier"].setdefault("env", {}).update(
            JUDGE_API_BASE=judge_base_url,
            JUDGE_MODEL=JUDGE_PROVIDER + "/" + JUDGE_MODEL)
        config_path.write_text(toml.dumps(config))
        # Keep a buildable public source description alongside the image pin.
        for name in ("Dockerfile", "web.py", "research_client.py", "AGENTS.md"):
            shutil.copy2(PARITY_DIR / "guarded-agent" / name, task / "environment" / name)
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
        "dataset_revision": HF_REVISION, "task_ids": ids, "sanity_task_ids": ids[:1], "image_id": image,
        "codex_version": CODEX_VERSION, "agent_model": AGENT_MODEL,
        "judge_model": JUDGE_MODEL, "judge_config": judge_config(),
        "judge_models_expected": JUDGE_MODELS_EXPECTED, "judge_base_url": judge_base_url,
        "reasoning_effort": REASONING_EFFORT,
        "timeout_sec": AGENT_TIMEOUT, "base_url": args.base_url,
        "agent_base_url": args.agent_base_url,
        "agent_transport": {"kind": "responses-output-budget-proxy", "max_output_tokens": args.agent_max_output_tokens}
        if args.agent_base_url else {"kind": "direct", "max_output_tokens": None},
        "search": {"tool": "ddgs", "version": "9.16.1", "requested_backend": "bing", "actual_behavior": "ddgs 9.16.1 disables Bing and falls back to automatic providers; provider varies"},
        "native_web_search": "disabled; explicit shared web search/fetch tools provided",
        "codex_config": codex_config(args.base_url, args.agent_base_url),
        "instruction_sha256": {p.name: hashlib.sha256((p / "instruction.md").read_bytes()).hexdigest()
                               for p in tasks.iterdir()},
        "local_ca_injected": bool(args.ca_bundle),
        "outcome_policy": {"version": 2, "agent_timeout": TIMEOUT_POLICY,
                           "snapshot": "stop agent container before copying report; retain timeout classification"},
        "research_guard": {"version": 1, "max_requests": 80, "max_seconds": 2700,
                           "gateway_url": args.research_guard_url,
                           "network": "Only host research gateway and model relay TCP endpoints; IPv6/DNS/direct egress denied"},
    }
    dump(workspace / "run-manifest.json", manifest)
    print(f"Prepared {len(ids)} tasks; image {image}")


def run_agent_command(command, *, env, output, timeout_sec):
    """Enforce elapsed wall time, including host suspend, like Harbor's deadline.

    subprocess.run(timeout=...) uses a monotonic clock that can exclude host
    sleep on macOS. Never accept a completion observed after the wall deadline.
    """
    deadline = time.time() + timeout_sec
    with subprocess.Popen(command, env=env, stdout=output, stderr=subprocess.STDOUT) as process:
        try:
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout_sec)
                try:
                    returncode = process.wait(timeout=min(1.0, remaining))
                except subprocess.TimeoutExpired:
                    continue
                if time.time() > deadline:
                    raise subprocess.TimeoutExpired(command, timeout_sec)
                return returncode
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def original_task(workspace: Path, directory: Path, sample_id: str, manifest: dict, env: dict) -> dict:
    trial = directory / sample_id
    trial.mkdir()
    task = workspace / "tasks-codex" / sample_id
    prompt = (task / "instruction.md").read_text()
    container = "rr-original-" + uuid.uuid4().hex[:12]
    started = time.time()
    result = {"task_id": sample_id, "status": "running", "side": "original"}
    guard_id = None
    try:
        run_command(["docker", "run", "-d", "--name", container, "--cpus", "1", "--memory", "2g",
                     "-w", "/app", manifest["image_id"], "sleep", "infinity"], stdout=subprocess.DEVNULL)
        run_command(["docker", "exec", container, "mkdir", "-p", "/installed-agent/codex-home", "/tmp/codex-secrets", "/logs/agent"])
        config_file = trial / "codex-config.toml"
        config_file.write_text(toml.dumps(manifest["codex_config"]))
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
        from research_guard import install_guard
        guard_id = install_guard(container, env['RR_GUARD_DIRECTORY'],
                                 env['RR_GUARD_URL'], env['OPENAI_BASE_URL'])
        result["agent_started_epoch"] = time.time()
        with (trial / "codex.jsonl").open("w") as output:
            try:
                returncode = run_agent_command(command, env=env, output=output, timeout_sec=AGENT_TIMEOUT)
            finally:
                result["agent_finished_epoch"] = time.time()
                result["agent_wall_duration_sec"] = round(result["agent_finished_epoch"] - result["agent_started_epoch"], 3)
        if returncode:
            raise RuntimeError(f"Codex exited with status {returncode}")
        # Exit status alone is insufficient: verify Codex completed its turn.
        require_completed_codex(trial / "codex.jsonl")
        result.update(status="completed")
    except subprocess.TimeoutExpired:
        result.update(status="timed_out", failure_type="agent_timeout", score_eligible=True,
                      error_policy=dict(TIMEOUT_POLICY),
                      timeout_sec=AGENT_TIMEOUT,
                      error=f"Agent exceeded the {AGENT_TIMEOUT}-second execution budget")
    except Exception as exc:  # noqa: BLE001 -- preserve failed trial evidence and clean up its container
        msg = str(exc)
        for secret in (env.get("OPENAI_API_KEY"), env.get("JUDGE_API_KEY")):
            if secret:
                msg = msg.replace(secret, "<redacted>")
        result.update(status="unscored", error=msg)
    finally:
        # Retain the agent's progress ledger even on failure for policy audits.
        artifacts = trial / "artifacts"
        artifacts.mkdir(exist_ok=True)
        try:
            # Killing the host docker-exec client does not stop its container
            # children. Freeze execution before copying the budget-end report.
            run_command(['docker', 'stop', '--time', '0', container], stdout=subprocess.DEVNULL)
            result['agent_environment_stopped_epoch'] = time.time()
            captured = subprocess.run(
                ['docker', 'cp', f'{container}:/app/report.md', str(artifacts / 'report.md')],
                capture_output=True, text=True, check=False)
            if captured.returncode and not any(message in captured.stderr.lower()
                                              for message in ('could not find the file', 'no such file or directory')):
                raise RuntimeError('Report capture failed: ' + captured.stderr)
            report = artifacts / 'report.md'
            result['report_present'] = report.is_file() and not report.is_symlink()
            result['report_capture_epoch'] = time.time()
            if native_score_eligible(result) and result['report_present']:
                shutil.copyfile(report, directory / 'reports' / f'{sample_id}.md')
            # A genuinely missing/empty report is graded zero by the unchanged
            # official report grader, just as on the Harbor arm. Copy failures
            # and other infrastructure errors never become zero scores.
        except Exception as exc:
            msg = str(exc)
            for secret in (env.get("OPENAI_API_KEY"), env.get("JUDGE_API_KEY")):
                if secret:
                    msg = msg.replace(secret, "<redacted>")
            result.update(status='unscored', score_eligible=False,
                          capture_error=msg)
        if guard_id:
            from research_guard import export_guard
            export_guard(env['RR_GUARD_DIRECTORY'], guard_id, artifacts)
        subprocess.run(
            ["docker", "cp", f"{container}:/app/research-state.json", str(artifacts / "research-state.json")],
            capture_output=True, check=False,
        )
        subprocess.run(["docker", "cp", f"{container}:/installed-agent/codex-home/sessions", str(trial / "sessions")], capture_output=True, check=False)
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False)
        result["duration_sec"] = round(time.time() - started, 3)
        dump(trial / "result.json", result)
    return result


def experiment(args) -> None:
    workspace = args.workspace.resolve()
    manifest = json.loads((workspace / "run-manifest.json").read_text())
    if manifest.get('outcome_policy', {}).get('version') != 2:
        raise ValueError('Timeout-aligned execution requires a newly prepared workspace; retain frozen historical runners')
    if manifest.get("judge_config") != judge_config():
        raise ValueError("Prepared judge settings differ; prepare a fresh workspace")
    if manifest.get("codex_config") != codex_config(manifest["base_url"], manifest.get("agent_base_url")):
        raise ValueError("Prepared Codex settings differ from this runner; prepare a fresh workspace")
    ids = manifest["sanity_task_ids"] if args.round == "sanity" else manifest["task_ids"]
    directory = workspace / "runs" / args.round / args.side
    if directory.exists():
        raise ValueError("Attempt already exists; do not overwrite or silently retry")
    env = credentials(args.env_file, manifest["base_url"], manifest.get("agent_base_url"),
                      manifest["judge_base_url"],
                      agent_api_key_env=args.agent_api_key_env,
                      judge_api_key_env=args.judge_api_key_env,
                      host_judge=(args.side == "original"))
    if manifest.get('research_guard', {}).get('version') != 1:
        raise ValueError('This runner requires the guarded research configuration')
    env['RR_GUARD_DIRECTORY'] = str(workspace / 'research-guard')
    env['RR_GUARD_URL'] = manifest['research_guard']['gateway_url']
    env['PYTHONPATH'] = str(PARITY_DIR) + os.pathsep + env.get('PYTHONPATH', '')
    directory.mkdir(parents=True)
    (directory / "task-ids.txt").write_text("\n".join(ids) + "\n")
    if args.side == "original":
        (directory / "reports").mkdir()
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            results = list(pool.map(lambda sample_id: original_task(workspace, directory, sample_id, manifest, env), ids))
        dump(directory / "agent-results.json", results)
        if any(not native_score_eligible(result) for result in results):
            raise RuntimeError("Original arm has infrastructure/execution errors requiring review before grading")
        command = ["uv", "run", "--script", str(PARITY_DIR / "upstream_grade.py"),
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
            "agents": [{"import_path": "guarded_codex:GuardedCodex", "model_name": "openai/" + AGENT_MODEL,
                        "base_url": manifest.get("agent_base_url") or manifest["base_url"],
                        "model_api_key_name": args.agent_api_key_env,
                        "override_timeout_sec": AGENT_TIMEOUT,
                        "kwargs": {"version": CODEX_VERSION, "reasoning_effort": REASONING_EFFORT,
                                   "web_search": "disabled", "config": manifest["codex_config"]}}],
            "verifier": {"env": {"JUDGE_API_KEY": f"${{{args.judge_api_key_env}}}", "JUDGE_API_BASE": manifest["judge_base_url"],
                                 "JUDGE_MODEL": JUDGE_PROVIDER + "/" + JUDGE_MODEL,
                                 "ORACLE_MODE": ""}},
            "datasets": [{"path": str(workspace / "tasks-codex"), "task_names": ids}],
            "artifacts": ["/app/report.md", "/app/research-state.json"],
        }
        dump(directory / "job-config.json", config)
        with (directory / "harbor.log").open("w") as output:
            run_command([str(args.harbor), "run", "-c", str(directory / "job-config.json"), "-y"],
                        env=env, stdout=output, stderr=subprocess.STDOUT)
        result = json.loads((directory / "job/result.json").read_text())
        stats = result["stats"]
        if stats["n_completed_trials"] != len(ids):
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
    prep.add_argument("--judge-base-url", help="OpenAI-compatible Chat endpoint; defaults to the agent upstream base")
    prep.add_argument("--agent-base-url", help="Container-visible output-budget proxy URL; judge uses --judge-base-url")
    prep.add_argument("--agent-max-output-tokens", type=int, default=32768,
                      help="Output budget configured on the separate response_proxy.py process (recorded in manifest)")
    prep.add_argument("--ca-bundle", type=Path)
    prep.add_argument("--research-guard-url", default="http://host.docker.internal:8872")
    run = commands.add_parser("run")
    run.add_argument("--side", choices=["original", "harbor"], required=True)
    run.add_argument("--round", choices=["sanity", "1", "2", "3"], required=True)
    run.add_argument("--env-file", type=Path, required=True)
    run.add_argument("--agent-api-key-env", default="API_KEY")
    run.add_argument("--judge-api-key-env", default="API_KEY")
    run.add_argument("--upstream-dir", type=Path, required=True)
    run.add_argument("--harbor", type=Path, required=True)
    run.add_argument("--concurrency", type=int, choices=[1, 2, 4, 6, 8], default=2)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args)
    else:
        experiment(args)


if __name__ == "__main__":
    main()
