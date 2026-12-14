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
