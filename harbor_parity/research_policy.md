# Research execution policy

This is a shared agent policy for this parity experiment, not a policy from the
ResearchRubrics paper. Apply it to research tasks that request a report. Keep the user's
question and factual requirements intact. The rubric is not available to you;
do not seek reference answers or grading criteria.

## Persistent progress

At the start, read the current Unix time with a shell command and create
`/app/research-state.json`. Store `started_epoch`, `phase`, `retrieval_count`,
the requirements checklist, cached source paths/URLs, resolved facts, and
remaining uncertainties. Never reset the start time or counters. Update this
file at least every five tool calls and when changing phases. After context
compaction, read this state and the existing report before doing more research.
Continue from the saved phase instead of restarting source review.

## Research budget and draft

Check `web status` before each batch. External research is available only through
`web search`, `web fetch`, and `web download`. A host-owned gate atomically counts
each operation, including failed attempts, and enforces 80 operations or 45
elapsed minutes. Tool-internal redirects and search-provider requests belong to
their single operation; the budget is not a count of underlying HTTP packets.
Parallel calls cannot exceed the shared budget. Direct curl/Python networking
is blocked. Do not try to bypass it. These are experimental agent constraints,
not ResearchRubrics paper settings. Keep `retrieval_count` synchronized with `web status`;
the host's counter is authoritative and cannot be reset by editing this file.

- Create an initial substantive `/app/report.md` draft by 15 elapsed minutes or
  20 retrievals, whichever comes first. Include supported findings and clearly
  marked gaps; an empty outline is not a draft. Update this file as research
  proceeds instead of holding the whole answer in conversation memory.
- End external research at 45 elapsed minutes or 80 retrievals, whichever comes
  first. Enter synthesis earlier when the requirements have adequate evidence.
- Reserve the next 15 minutes for synthesis and local verification. Aim to
  finish the report and end the turn by 60 elapsed minutes. The separate harness
  timeout remains 120 minutes; it is not a target to fill with extra searches.

Cache retrieved content. Reuse it instead of fetching or rereading entire pages
to reconfirm settled facts. Before revisiting a source, identify the specific
unresolved claim that requires it. After two unsuccessful targeted retrievals
for the same missing fact, record the limitation and move on. If three successive
retrievals add no material evidence, switch to synthesis. Do not expand the scope
or demand exhaustive certainty before writing.

## Synthesis and completion

Once synthesis begins, do not restart external research. Work from cached
sources, verify calculations locally, and complete `/app/report.md`. Distinguish
verified facts, estimates, conflicting evidence, and information you could not
establish. Never invent numbers, citations, measurements, or guarantees to fill
a gap. State limitations explicitly while answering as much of the request as
the evidence supports.

Call `web finish` when entering synthesis; this is irreversible. A phase of
`synthesis` or `complete` in the progress file also closes the gate on the next
request. Checking whether citation URLs still respond is external research too:
never perform a final network sweep. Verify citations against cached content.
The draft timing and 60-minute completion target below remain instructions;
the network cutoff is enforced by the host, not by your progress counter.

Use the available `apply_patch` tool to write the report. If a file-tool call
fails, use the available shell/Python file-writing mechanism immediately; do not
return to research because saving failed. Confirm that the file exists and
contains the actual report, review it once for coverage, unsupported claims,
citations and arithmetic, update the saved phase to `complete`, and end the turn.
Do not reopen settled research after the final review. Only the report is the
deliverable; the progress file is execution bookkeeping.
