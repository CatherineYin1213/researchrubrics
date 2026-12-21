# ResearchRubrics parity runner

This runner compares independently generated Codex reports scored with the
original ResearchRubrics evaluator against Harbor trials scored by the adapter.
It does not replay one side's reports as the other side's agent runs.

The agreed subset contains 10 of 101 tasks, one per domain, selected by the
adapter's seed-42 hash ranking. The requested agent model is
`deepseek-v4.1-flash`; the gateway preflight reported
`deepseek-v4-1-flash-261017`. Both judges use `gemini-2.5-pro` through the same
OpenAI-compatible route. These identifiers must be rechecked when reproducing.

Both arms use Codex 0.118.0, high reasoning effort, a 7,200-second agent timeout,
one CPU and 2 GB RAM. The same Docker image supplies `web search` (Bing through
ddgs 9.16.1), `web fetch` (HTML/PDF), curl and Python, with identical AGENTS.md
tool instructions. Native model-provider web search is disabled because the
provided endpoint denied that tool. Public search is not deterministic and may
rate limit; inspect tool logs during sanity checks before scaling experiments.

Configure the endpoint as the named `parity_gateway` provider. Codex 0.118.0
otherwise treats it as OpenAI and calls `/responses/compact`, which this gateway
does not implement. A custom provider uses model-based context compaction through
the regular Responses endpoint. Both arms must use the same configuration, and
the prepared manifest must match the runner. Preserve earlier failed attempts.
The initial 3,600-second pilot timed out while assembling a report; the corrected
pilot uses the same two-hour limit on both sides, without changing task prompts.

The upstream release evaluates reports from external research systems and does
not prescribe a search API or key. The report-generation harness here is a
Scenario 2 parity addition, not a reproduction of the paper's proprietary
Deep Research systems.

## Guarded execution revision (2026-11-29)

Use `guarded_run.py`, `guarded_aggregate.py`, and `guarded_checks.py` for fresh
attempts with the shared host-enforced research cutoff. Historical `run.py`
commands below describe the earlier unguarded experiment and must not resume
failed workspaces. Build the guarded image from `parity/guarded-agent`.

Both sides now use the same Responses output limit (32,768), earlier compaction
(131,072 tokens), enabled patch tool, and `research_policy.md`. The host gate
allows 80 research operations or 45 minutes, then keeps model calls and local
report writing available. The report target is 60 minutes; agent timeout remains
120 minutes. Missing, empty, malformed, non-object or invalid-phase-type progress
JSON is treated as an unknown phase rather than a guard outage. Docker and
authoritative guard-state failures remain fail-closed, and valid
`synthesis`/`complete` closure remains irreversible. These are experimental agent
settings, not paper requirements. This runtime correction does not change
historical artifacts or scores; use a fresh matched workspace for new runs.
The pinned ddgs version disables its Bing backend and falls back to automatic
providers; successful searches must be established from actual output.

Start a fresh workspace with a separate `response_proxy.py` and
`research_guard.py` service. `guarded_run.py prepare` accepts `--agent-base-url`
and `--research-guard-url`; both arms use exactly those services. The manifest
fixes one sanity ID before execution and all 10 formal IDs. The local supervisor
checks sanity, then runs three independent formal rounds with four trials per
arm. It checks frozen inputs, completed reports, rubric coverage, model identity,
search/fetch evidence and research budgets between stages. Sanity timeouts stop
expansion. Formal agent timeouts retain their classification and are scoreable
only under Harbor's explicit valid-reward timeout policy; infrastructure errors
remain unscored. No score-dependent reruns or automatic publication occur.

The RR upstream grader, verifier, prompts and weighting formula are unchanged.
In particular, negative total scores are allowed and are not clamped to zero.
A small synthetic live grading preflight tests API/schema integration only;
it does not establish benchmark accuracy or parity.

## Preparation

Use Python 3.13+, uv and Docker. Pin the upstream evaluator:

```bash
git clone https://github.com/scaleapi/researchrubrics.git /path/to/upstream
git -C /path/to/upstream checkout 2dc80e2d4c38ddd80439517c259d93c6954b193f
```

From `src/researchrubrics`, build the common image and prepare the subset:

```bash
docker build -t rr-parity-codex:0.118.0 parity
uv run --script parity/run.py --workspace /path/to/experiment prepare \
  --image rr-parity-codex:0.118.0
```

`run-manifest.json` pins the built image by content ID and records task IDs,
instruction hashes, model, judge and search configuration. Each arm uses that
same image. Use a fresh workspace when any effective setting changes.
`--base-url` overrides the documented parity endpoint. A local TLS trust bundle
can be supplied through `--ca-bundle` for verifier builds; the common agent image
must also trust it. Local certificates must not enter public datasets or logs.

Install Harbor separately and record its exact commit. The initial preparation
used Harbor 0.27.0 at `cf4bd0043f4e3a91847edf1b799343caf74cf182`.
Run the oracle against the prepared environment before generating reports.
`ORACLE_MODE=true` verifies pipeline wiring only and must be unset for parity.

The local dotenv file needs `API_KEY`. Keys are loaded into subprocess
environments, not written to configs or passed on command lines.

## Matched execution

Run `sanity` on both sides first (the first five sorted IDs in the fixed
10-task subset). Then complete round `1` on both sides, inspect outcomes, and
only then run rounds `2` and `3` on both sides. Sanity scores stay separate.

```bash
uv run --script parity/run.py --workspace /path/to/experiment run \
  --side original --round sanity --env-file /path/to/.env \
  --upstream-dir /path/to/upstream --harbor /path/to/harbor --concurrency 2
uv run --script parity/run.py --workspace /path/to/experiment run \
  --side harbor --round sanity --env-file /path/to/.env \
  --upstream-dir /path/to/upstream --harbor /path/to/harbor --concurrency 2
```

Replace `sanity` with each formal round number. Existing attempts are never
overwritten or silently retried. Preserve failed attempts and record the reason
for any corrected experiment revision. Execution failures stop scoring rather
than silently becoming zero. Genuine completed runs without a report score zero.

For unattended continuation of an already running sanity pair, use
`python parity/continue_runs.py --workspace /path/to/experiment
--env-file /path/to/.env --upstream-dir /path/to/upstream
--harbor /path/to/harbor --sanity-pids ORIGINAL_PID HARBOR_PID`.
Keep that process and Docker running. It waits for both launchers, checks task
coverage, completed Codex turns, report presence, successful search/fetch calls
and the served judge model, then runs and checks rounds 1, 2 and 3 in order with
one trial per side. It stops on errors, missing evidence or changed runner code.
Only one controller may run per workspace. It never retries, overwrites or
publishes. `continuation-status.json` records its state; `parity-results.json`
contains the final aggregate. These automated integrity checks do not replace
review of report quality or final parity criteria. Score disagreement is not a
reason for automatic reruns.

The original grader imports the unmodified upstream evaluator and keeps its
prompts, JSON parser, retry behavior, 50,000-token output budget and 20-call
concurrency. Its model-specific token-limit/pricing tables are aliased to the
agreed Gemini route. Outages leave the attempt unscored, matching the adapter;
an actual but unparseable judge response retains upstream Error=0 semantics.
Both graders archive raw judge responses before parsing. The adapter records
rubric index, call stage and attempt number so a malformed response can be
inspected later. Audit-write failures are warnings only and do not trigger a
judge retry or alter verdicts and scores. This adds recoverable evidence; it does
not repair or regrade historical runs.
Pricing in the upstream summary is an estimate using upstream's Gemini prices,
not a claim about the gateway's actual billing.

## Validation and aggregation

This offline differential check makes no model calls:

```bash
uv run --script parity/check_grading.py --upstream-dir /path/to/upstream
```

It checks matching judge messages/settings and chunking against the upstream
implementation, indexed raw-response archiving, unchanged malformed/non-object
Error=0 behavior, negative-weight scoring, recovered errors and exhausted retries.

```bash
python3 parity/aggregate.py --workspace /path/to/experiment --rounds sanity
python3 parity/aggregate.py --workspace /path/to/experiment --rounds 1 2 3
```

Aggregation rejects missing, duplicate, unscored or nonfinite trials. It reports
raw run means, sample SEM, run-range overlap and per-task mean MSE. Passing these
checks still requires reviewing agent trajectories for meaningful research and
checking that the served models match the requested models.

Copy the runner and reproduction notes into the original-side fork when
preparing publication. Upload experiment evidence separately, then update the
adapter's parity JSON, metadata and README with actual results and artifact
links. Preparation or oracle success alone must not be reported as parity.

## Guarded standalone reproduction (Dec 2026 formal run)

Run all commands below from the root of this repository after cloning `scaleapi/researchrubrics` at `2dc80e2d4c38ddd80439517c259d93c6954b193f` and exporting `RR_ADAPTER_SRC`:

```bash
export RR_ADAPTER_SRC=/path/to/adapters/src/researchrubrics/src

# 1. Build the guarded parity image (installs Codex 0.118.0 and /opt/research-web)
docker build -t rr-parity-codex:0.118.0 harbor_parity/guarded-agent

# 2. Start the separate research worker container (default bridge network) and host research guard
docker run -d --name rr-research-worker --network bridge rr-parity-codex:0.118.0 sleep infinity
python3 harbor_parity/research_guard.py --directory /path/to/experiment/research-guard \
  --worker rr-research-worker --host 0.0.0.0 --port 8872

# 3. Start the agent Responses relay and judge relay in separate terminals
uv run --script harbor_parity/response_proxy.py --env-file /path/to/.env \
  --api-key-env AGENT_API_KEY --upstream-base https://your-agent-gateway.example/v1 \
  --log-path /path/to/experiment/response-transport.jsonl --host 0.0.0.0 --port 8871 \
  --max-output-tokens 32768
uv run --script harbor_parity/judge_proxy.py --env-file /path/to/.env \
  --api-key-env JUDGE_API_KEY --upstream-url https://your-judge-gateway.example/chat \
  --log-path /path/to/experiment/judge-transport.jsonl --host 0.0.0.0 --port 8873

# 4. Prepare and run sanity (1 task, ids[:1]) followed by formal rounds 1, 2, 3 (10 tasks each)
uv run --script harbor_parity/guarded_run.py --workspace /path/to/experiment prepare \
  --image rr-parity-codex:0.118.0 \
  --base-url https://your-agent-gateway.example/v1 \
  --agent-base-url http://host.docker.internal:8871/v1 \
  --research-guard-url http://host.docker.internal:8872 \
  --judge-base-url http://host.docker.internal:8873/v1

uv run --script harbor_parity/guarded_run.py --workspace /path/to/experiment run \
  --side original --round sanity --env-file /path/to/.env \
  --agent-api-key-env AGENT_API_KEY --judge-api-key-env JUDGE_API_KEY \
  --upstream-dir /path/to/upstream --harbor /path/to/harbor
uv run --script harbor_parity/guarded_run.py --workspace /path/to/experiment run \
  --side harbor --round sanity --env-file /path/to/.env \
  --agent-api-key-env AGENT_API_KEY --judge-api-key-env JUDGE_API_KEY \
  --upstream-dir /path/to/upstream --harbor /path/to/harbor

# Repeat with --round 1, 2, 3 for both sides, then aggregate:
python3 harbor_parity/guarded_aggregate.py --workspace /path/to/experiment --rounds 1 2 3
```

Notes on the published Dec 13, 2026 run logs:

- **Judge proxy 429 retry timing**: during the published Dec 13 runs, the local judge relay forwarded each request once without proxy-side 429 retry; the 611 HTTP 429 rows in `judge-transport.jsonl` (0.34 to 2.70 s each, untagged) were retried by LiteLLM's OpenAI SDK client inside the evaluator's 3 attempts. Proxy-side 429 backoff (`proxy_429_retries`) in `harbor_parity/judge_proxy.py` was committed afterward in `89531f5` to improve resilience on future runs.
- **Sanity stage size**: `guarded_run.py` runs 1 task (`ids[:1]`, 22 rubrics per side = 44 rubric judgments) for the `sanity` round, followed by 3 formal rounds of 10 tasks per side (252 rubrics x 6 = 1,512 rubric judgments; 1,556 distinct rubric judgments total across sanity and formal rounds).
