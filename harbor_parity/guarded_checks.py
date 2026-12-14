"""Continue a running sanity pair through three rounds, with fail-closed checks.

This controller never retries or overwrites attempts, changes models, or publishes
results. Its integrity checks do not replace scientific review of the results.
"""

import argparse
import fcntl
import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from guarded_aggregate import aggregate, native_score_eligible, require_completed_codex, valid_harbor_timeout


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


def curl_html_evidence(command, output):
    """Conservative evidence of a fetched page, not just a curl invocation."""
    if not re.search(r"\bcurl\s", command):
        return False
    errors = re.findall(r"curl: \((\d+)\)", output)
    # head can close a successful page download early. Require actual page
    # content below; all other curl failures remain insufficient evidence.
    if errors and not (set(errors) == {"23"} and re.search(r"\|\s*head\b", command)):
        return False
    title = re.search(r"<title\b[^>]*>(.*?)</title>", output, re.IGNORECASE | re.DOTALL)
    if not title or re.search(r"error|denied|forbidden|not found|captcha|just a moment", title[1], re.IGNORECASE):
        return False
    urls = re.findall(r"https?://[^\\\s\"'<>]+", command)
    return (len(output) > 512 and "<html" in output.lower()
            and any(url in output for url in urls))


def curl_pdf_evidence(command, output):
    """Recognize a successful curl -> pdftotext -> counted/read text chain."""
    try:
        tokens = shlex.split(command)
        if len(tokens) == 3 and tokens[1] in {"-c", "-lc"}:
            tokens = shlex.split(tokens[2])
        parts = [[]]
        for token in tokens:
            if token == "&&":
                parts.append([])
            else:
                parts[-1].append(token)
        if len(parts) < 4:
            return False
        download, convert, count, read = parts[:4]
        if not download or download[0] != "curl" or "--fail" not in download or "-o" not in download:
            return False
        pdf = download[download.index("-o") + 1]
        if not pdf.endswith(".pdf") or not any(x.startswith("https://") for x in download):
            return False
        if len(convert) < 3 or convert[0] != "pdftotext" or convert[-2] != pdf:
            return False
        txt = convert[-1]
        if count != ["wc", "-l", txt] or not read or read[0] not in {"rg", "grep"} or txt not in read:
            return False
    except (ValueError, IndexError):
        return False
    if re.search(r"curl: \(|Syntax Error|Couldn't open", output):
        return False
    counted = re.search(r"(?m)^\s*([1-9]\d*)\s+" + re.escape(txt) + r"\s*$", output)
    excerpts = re.findall(r"(?m)^\d+[:\-](.{10,})$", output)
    return bool(counted and len(excerpts) >= 2)


def web_output_evidence(output, tool):
    """Read the shared web CLI's JSON, not URLs in a failed traceback."""
    for line in output.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if (tool == "search" and isinstance(value, list)
                and any(isinstance(row, dict) and row.get("title")
                        and str(row.get("href", "")).startswith(("http://", "https://"))
                        for row in value)):
            return True
        if (tool == "fetch" and isinstance(value, dict)
                and str(value.get("url", "")).startswith(("http://", "https://"))
                and isinstance(value.get("text"), str) and value["text"].strip()):
            return True
    return False


def reviewed_tool_events(path, events, reviews):
    """Validate explicit analyst annotations against immutable log evidence.

    Reviews are supplied by the caller, never discovered in agent artifacts.
    They certify retrieval evidence only, not relevance, score or policy compliance.
    """
    approved = {}
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    for review in reviews:
        kind = review.get("kind")
        key = (review.get("item_id"), kind)
        if kind not in {"search", "fetch"} or key in approved:
            raise ValueError("Invalid or duplicate tool review")
        if review.get("log_sha256") != digest or not review.get("reason", "").strip():
            raise ValueError("Tool review lacks matching log hash or rationale")
        matching = [event for event in events if event.get("type") == "item.completed"
                    and event.get("item", {}).get("id") == key[0]]
        if len(matching) != 1:
            raise ValueError("Reviewed command is missing or ambiguous")
        event = matching[0]
        event_hash = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
        item = event["item"]
        if item.get("exit_code") != 0 or review.get("event_sha256") != event_hash:
            raise ValueError("Reviewed command failed or changed")
        if review.get('download_item_id'):
            # Explicit analyst review for compound PDF commands whose shell
            # separators do not establish extraction success automatically.
            downloads = [e for e in events[:events.index(event)]
                         if e.get('type') == 'item.completed'
                         and e.get('item', {}).get('id') == review['download_item_id']]
            if kind != 'fetch' or len(downloads) != 1:
                raise ValueError('Reviewed PDF download missing or ambiguous')
            download = downloads[0]
            if hashlib.sha256(json.dumps(download, sort_keys=True).encode()).hexdigest() != review.get('download_event_sha256'):
                raise ValueError('Reviewed PDF download changed')
            downloaded_item = download['item']
            tokens = shlex.split(downloaded_item.get('command', ''))
            if len(tokens) == 3 and tokens[1] in {'-c', '-lc'}:
                tokens = shlex.split(tokens[2])
            saved = json.loads(downloaded_item.get('aggregated_output', '{}'))
            pdf, txt = review.get('pdf_path'), review.get('text_path')
            command = item.get('command', '')
            if (downloaded_item.get('exit_code') != 0 or not isinstance(saved, dict)
                    or not isinstance(pdf, str) or not pdf.endswith('.pdf')
                    or not isinstance(txt, str) or not txt.endswith('.txt')
                    or tokens != ['web', 'download', saved.get('url'), '--output', pdf]
                    or not str(saved.get('url', '')).startswith(('http://', 'https://'))
                    or saved.get('saved') != pdf
                    or 'pdftotext' not in command or pdf not in command or txt not in command
                    or not re.search(r'\b(?:rg|grep|sed|head|cat)\s', command)
                    or re.search(r"Syntax Error|Couldn't open|Traceback", item.get('aggregated_output', ''))):
                raise ValueError('Reviewed PDF extraction chain is invalid')
        elif not re.search(r"\bcurl\s", item.get("command", "")):
            raise ValueError("Reviewed fallback must identify a curl retrieval or guarded PDF")
        excerpts = review.get("output_excerpts", [])
        if (not isinstance(excerpts, list)
                or any(not isinstance(x, str) or len(x) < 40
                       or x not in item.get("aggregated_output", "") for x in excerpts)
                or len(set(excerpts)) < 2):
            raise ValueError("Tool review lacks matching substantive output excerpts")
        approved[key] = True
    return approved


def downloaded_pdf_events(events):
    """Link a guarded PDF download to a later successful extraction/read."""
    downloaded, verified = {}, set()
    for event in events:
        item = event.get('item', {})
        if event.get('type') != 'item.completed' or item.get('exit_code') != 0:
            continue
        try:
            tokens = shlex.split(item.get('command', ''))
            if len(tokens) == 3 and tokens[1] in {'-c', '-lc'}:
                tokens = shlex.split(tokens[2])
        except ValueError:
            continue
        output = item.get('aggregated_output', '')
        if len(tokens) == 5 and tokens[:2] == ['web', 'download'] and tokens[3] == '--output':
            try:
                result = json.loads(output)
            except ValueError:
                continue
            if (isinstance(result, dict) and isinstance(item.get('id'), str)
                    and tokens[2].startswith(('http://', 'https://'))
                    and str(result.get('url', '')).startswith(('http://', 'https://'))
                    and result.get('saved') == tokens[4] and tokens[4].endswith('.pdf')):
                downloaded[tokens[4]] = item.get('id')
        # Codex may read a downloaded PDF directly to stdout, rather than
        # converting to a text file and grepping in the same shell command.
        # Relative task paths are rooted at the shared /app working directory.
        if tokens and tokens[0] == 'pdftotext' and '|' in tokens:
            split = tokens.index('|')
            convert, read = tokens[:split], tokens[split+1:]
            pdf = posixpath.normpath(posixpath.join('/app', convert[-2])) if len(convert) >= 3 else None
            known = {posixpath.normpath(posixpath.join('/app', name)): key
                     for name, key in downloaded.items()}
            head_only = (read == ['head'] or (len(read) == 2 and read[0] == 'head'
                         and re.fullmatch(r'-[1-9]\d*', read[1]))
                         or (len(read) == 3 and read[:2] == ['head', '-n']
                             and re.fullmatch(r'[1-9]\d*', read[2])))
            substantive = [line for line in output.splitlines()
                           if len(line.strip()) >= 40 and not line.startswith('Syntax Warning:')]
            if (len(convert) >= 3 and convert[-1] == '-' and pdf in known and head_only
                    and not re.search(r"Syntax Error|Couldn't open|Traceback", output)
                    and len(substantive) >= 2):
                verified.add(known[pdf])
        if not tokens or tokens[0] != 'pdftotext' or '&&' not in tokens:
            continue
        split = tokens.index('&&')
        convert, read = tokens[:split], tokens[split+1:]
        if len(convert) < 3 or convert[-2] not in downloaded:
            continue
        if not read or read[0] not in {'rg', 'grep'} or convert[-1] not in read:
            continue
        if re.search(r"Syntax Error|Couldn't open", output):
            continue
        if len(re.findall(r'(?m)^\d+[:\-].{10,}$', output)) >= 2:
            verified.add(downloaded[convert[-2]])
    return verified


def reviewed_direct_sources(path, events, review):
    """Verify caller-supplied evidence for an explicitly reviewed source fallback.

    This retains search failures as failures. It certifies source access only;
    it does not certify factual correctness or change the benchmark's score.
    """
    if review.get('log_sha256') != hashlib.sha256(path.read_bytes()).hexdigest():
        raise ValueError('Direct-source review log changed')
    report = Path(review['report_path'])
    if hashlib.sha256(report.read_bytes()).hexdigest() != review.get('report_sha256'):
        raise ValueError('Direct-source review report changed')
    if not review.get('reason') or not review.get('scope') == 'source_access_only':
        raise ValueError('Direct-source review lacks scope or rationale')
    by_id = {}
    for event in events:
        if event.get('type') == 'item.completed':
            key = event.get('item', {}).get('id')
            if key in by_id:
                raise ValueError('Ambiguous completed event')
            by_id[key] = event
    roles = set()
    for proof in review['events']:
        event = by_id[proof['item_id']]
        if hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest() != proof['event_sha256']:
            raise ValueError('Reviewed source event changed')
        item = event['item']
        role = proof['role']
        roles.add(role)
        if role == 'failed_search':
            if item.get('exit_code') == 0 or 'web search ' not in item.get('command', ''):
                raise ValueError('Search failure annotation does not match')
        elif item.get('exit_code') != 0:
            raise ValueError('Reviewed source command failed')
        command = item.get('command', '')
        marker = {'discovery': 'web fetch ', 'download': 'web download ', 'extraction': 'pdftotext', 'read': '.txt'}
        if role != 'failed_search' and (role not in marker or marker[role] not in command):
            raise ValueError('Reviewed source command has wrong role')
        excerpts = proof.get('output_excerpts', [])
        if not excerpts or any(not isinstance(x, str) or len(x) < 40
                               or x not in item.get('aggregated_output', '') for x in excerpts):
            raise ValueError('Source excerpt missing or changed')
    if not {'failed_search', 'discovery', 'download', 'extraction', 'read'} <= roles:
        raise ValueError('Incomplete direct-source evidence chain')
    report_text = report.read_text()
    if len(review.get('source_urls', [])) < 2 or any(url not in report_text for url in review['source_urls']):
        raise ValueError('Reviewed sources absent from report')
    return {'status': 'reviewed_source_access', 'search_failures_retained': True,
            'review_id': review['review_id'], 'source_urls': review['source_urls']}


def tool_evidence(path, reviews=(), direct_source_review=None, *, valid_timeout=False):
    if not valid_timeout:
        require_completed_codex(path)
    successes = {"search": 0, "fetch": 0}
    curl_fetches = 0
    events = []
    for line in path.read_text().splitlines():
        try:
            event = json.loads(line)
            if isinstance(event, dict):
                events.append(event)
        except ValueError:
            continue
    approved = reviewed_tool_events(path, events, reviews)
    downloaded = downloaded_pdf_events(events)
    reviewed_counts = {"search": 0, "fetch": 0}
    for event in events:
        item = event.get("item", {})
        if event.get("type") != "item.completed" or item.get("exit_code") != 0:
            continue
        command = item.get("command", "")
        output = item.get("aggregated_output", "")
        for tool in successes:
            if f"web {tool} " in command and web_output_evidence(output, tool):
                successes[tool] += 1
            elif (item.get("id"), tool) in approved:
                successes[tool] += 1
                reviewed_counts[tool] += 1
        if "web fetch " not in command and (curl_html_evidence(command, output) or curl_pdf_evidence(command, output)):
            successes["fetch"] += 1
            curl_fetches += 1
        if item.get('id') in downloaded:
            successes['fetch'] += 1
    if not successes['search'] and successes['fetch'] and direct_source_review is not None:
        successes['direct_source_review'] = reviewed_direct_sources(path, events, direct_source_review)
    elif not all(successes.values()):
        raise ValueError(f"Research tools need review: {path}, {successes}")
    if curl_fetches:
        successes["fetch_via_curl"] = curl_fetches
    if downloaded:
        successes['fetch_via_guarded_pdf_download'] = len(downloaded)
    for kind, count in reviewed_counts.items():
        if count:
            successes[f"reviewed_{kind}"] = count
    return successes


def stage_check(workspace, stage, tool_reviews=None, direct_source_reviews=None):
    tool_reviews = tool_reviews or {}
    direct_source_reviews = direct_source_reviews or {}
    used_reviews = set()
    used_source_reviews = set()

    def check_tools(path, *, valid_timeout=False):
        key = str(path.relative_to(workspace))
        if key in tool_reviews:
            used_reviews.add(key)
        if key in direct_source_reviews:
            used_source_reviews.add(key)
        return tool_evidence(path, tool_reviews.get(key, ()), direct_source_reviews.get(key),
                             valid_timeout=valid_timeout)

    result = aggregate(workspace, [stage])
    root = workspace / "runs" / stage
    evidence = {"original": {}, "harbor": {}}
    budget_ended = set()
    for task_id in result["per_task_scores"]["original"][0]:
        trial = root / "original" / task_id
        status = json.loads((trial / "result.json").read_text())
        if not native_score_eligible(status):
            raise ValueError(f"Original report needs review: {task_id}")
        timed_out = status.get('status') == 'timed_out'
        if timed_out:
            budget_ended.add(f'original/{task_id}')
        evidence["original"][task_id] = check_tools(trial / "codex.jsonl", valid_timeout=timed_out)
    judge_models = set()
    for trial in (root / "harbor/job").glob("*/result.json"):
        trial_result = json.loads(trial.read_text())
        task_id = Path(trial_result["task_id"]["path"]).name
        timed_out = valid_harbor_timeout(trial_result)
        if timed_out:
            budget_ended.add(f'harbor/{task_id}')
        evidence["harbor"][task_id] = check_tools(trial.parent / "agent/codex.txt", valid_timeout=timed_out)
        summary = json.loads((trial.parent / "verifier/summary.json").read_text())
        judge_models.update(summary.get("judge_models_served", []))
    for line in (root / "original/grading/judge_responses.jsonl").read_text().splitlines():
        judge_models.add(json.loads(line)["response"].get("model"))
    manifest = json.loads((workspace / "run-manifest.json").read_text())
    by_id = {r["sample_id"]: r for r in (json.loads(line) for line in
             (workspace / "parity-data.jsonl").read_text().splitlines() if line.strip())}
    for task_id in result["per_task_scores"]["original"][0]:
        rows = json.loads((root / "original/grading" / f"{task_id}.json").read_text())
        if not isinstance(rows, list) or len(rows) != len(by_id[task_id]["rubrics"]) or not all(r.get("success") for r in rows):
            raise ValueError(f"Incomplete or invalid original rubric judgments: {task_id}")
    for trial in (root / "harbor/job").glob("*/result.json"):
        task_id = Path(json.loads(trial.read_text())["task_id"]["path"]).name
        summary = json.loads((trial.parent / "verifier/summary.json").read_text())
        if summary.get("n_judge_errors") != 0 or summary.get("n_rubrics") != len(by_id[task_id]["rubrics"]):
            raise ValueError(f"Incomplete or invalid Harbor rubric judgments: {task_id}")
    requested = manifest["judge_model"]
    expected_models = set(manifest.get("judge_models_expected", [requested]))
    if requested == "gpt-5.2":
        expected_models.add("gpt-5.2-2025-12-11")
    if not judge_models or not judge_models <= expected_models:
        raise ValueError(f"Unexpected served judge models: {judge_models}")
    if set(tool_reviews) != used_reviews:
        raise ValueError("Unused tool reviews; check their trial paths")
    if set(direct_source_reviews) != used_source_reviews:
        raise ValueError('Unused direct-source reviews; check their trial paths')
    # Score disagreement is recorded, never used to selectively rerun tasks.
    result["research_tool_evidence"] = evidence
    result["judge_models_served"] = sorted(judge_models)
    policy = manifest.get("codex_config", {}).get("developer_instructions", "")
    if "/app/research-state.json" in policy:
        # A completed report does not waive an explicitly configured soft budget.
        # This gate checks saved claims, not complete adherence to the policy.
        ledgers = {}
        for task_id in result["per_task_scores"]["original"][0]:
            ledgers[f"original/{task_id}"] = root / "original" / task_id / "artifacts/research-state.json"
        for trial in (root / "harbor/job").glob("*/result.json"):
            task_id = Path(json.loads(trial.read_text())["task_id"]["path"]).name
            ledgers[f"harbor/{task_id}"] = trial.parent / "artifacts/app/research-state.json"
        budget = re.search(r"End external research at \d+ elapsed minutes or (\d+) retrievals", policy)
        if not budget:
            raise ValueError("Unrecognized research policy budget; explicit review required")
        result["research_policy_ledger_audit"] = audit_policy_ledgers(ledgers, int(budget[1]))
        # Reaching the agent budget does not imply an invalid reward. Preserve
        # the unfinished phase as a diagnostic; host research limits still apply.
        audit = result['research_policy_ledger_audit']
        audit['budget_ended_phases'] = [v for v in audit['violations']
                                      if v['trial'] in budget_ended and v['issue'] == 'phase_not_complete']
        audit['violations'] = [v for v in audit['violations'] if v not in audit['budget_ended_phases']]
        if manifest.get('research_guard', {}).get('version') == 1:
            guards = {name: path.parent for name, path in ledgers.items() if name.startswith('original/')}
            for trial in (root / 'harbor/job').glob('*/result.json'):
                task_id = Path(json.loads(trial.read_text())['task_id']['path']).name
                guards[f'harbor/{task_id}'] = trial.parent / 'agent'
            result['research_guard_audit'] = audit_guard_records(guards, manifest)
            # Model-maintained counts are diagnostic once the host owns admission.
            # Natural completions still require complete phase; valid budget
            # endings retain their phase diagnostic. All guard records must pass.
            result['research_policy_ledger_audit']['model_counter_discrepancies'] = [
                v for v in result['research_policy_ledger_audit']['violations']
                if v['issue'] in {'invalid_retrieval_count', 'retrieval_budget_exceeded'}]
            for name, guard in result['research_guard_audit']['states'].items():
                reported = result['research_policy_ledger_audit']['states'].get(name, {}).get('retrieval_count')
                if reported != guard['admitted']:
                    result['research_policy_ledger_audit']['model_counter_discrepancies'].append({
                        'trial': name, 'issue': 'model_counter_mismatch',
                        'model_count': reported, 'authoritative_count': guard['admitted']})
            result['research_policy_ledger_audit']['violations'] = [
                v for v in result['research_policy_ledger_audit']['violations']
                if v['issue'] not in {'invalid_retrieval_count', 'retrieval_budget_exceeded'}]
            if result['research_guard_audit']['violations']:
                result['continuation_blocked'] = True
                write_json(workspace / f'checked-{stage}.json', result)
                raise ValueError('Authoritative research guard check failed')
        if result["research_policy_ledger_audit"]["violations"]:
            result["continuation_blocked"] = True
            write_json(workspace / f"checked-{stage}.json", result)
            raise ValueError("Research policy ledger check failed; see checked stage record")
    write_json(workspace / f"checked-{stage}.json", result)
    return result


def audit_guard_records(paths, manifest):
    states, violations = {}, []
    expected = manifest['research_guard']
    for name, path in paths.items():
        try:
            state = json.loads((path / 'research-guard.json').read_text())
            events = [json.loads(line) for line in (path / 'research-guard-events.jsonl').read_text().splitlines()]
            allowed = [e for e in events if e['admitted']]
            assert state['image'] == manifest['image_id']
            assert state['max_requests'] == expected['max_requests']
            assert state['max_seconds'] == expected['max_seconds']
            assert state['agent_has_net_admin'] is False
            assert 0 <= state['admitted'] <= state['max_requests']
            assert len(allowed) == state['admitted']
            assert sorted(e['sequence'] for e in allowed) == list(range(1, state['admitted'] + 1))
            assert all(e['epoch'] <= state['started_epoch'] + state['max_seconds'] for e in allowed)
            assert all('finished_epoch' in e for e in allowed)
            assert '-P OUTPUT DROP' in state['firewall']
            states[name] = {'admitted': state['admitted'], 'denied': len(events)-len(allowed),
                            'closed_reason': state['closed_reason'], 'max_requests': state['max_requests']}
        except (OSError, ValueError, KeyError, TypeError, AssertionError) as exc:
            violations.append({'trial': name, 'issue': 'invalid_guard_evidence', 'error_type': type(exc).__name__})
    return {'states': states, 'violations': violations}


def audit_policy_ledgers(paths, max_retrievals=80):
    """Collect every final-ledger problem without changing an agent artifact."""
    states, violations = {}, []
    for name, path in paths.items():
        try:
            state = json.loads(path.read_text())
            count = state.get("retrieval_count")
            states[name] = {key: state.get(key) for key in ("phase", "retrieval_count", "started_epoch")}
            if state.get("phase") != "complete":
                violations.append({"trial": name, "issue": "phase_not_complete"})
            if type(count) is not int or count < 0:
                violations.append({"trial": name, "issue": "invalid_retrieval_count"})
            elif count > max_retrievals:
                violations.append({"trial": name, "issue": "retrieval_budget_exceeded", "observed": count, "limit": max_retrievals})
        except (OSError, ValueError, AttributeError) as exc:
            violations.append({"trial": name, "issue": "unreadable_ledger", "error_type": type(exc).__name__})
    return {"states": states, "violations": violations,
            "limitation": "Final self-reported ledgers cannot prove draft timing, exact request counts or no research after synthesis."}

