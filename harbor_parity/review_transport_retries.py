"""Audit completed rounds; allow only evidenced recovery of pre-header ReadTimeout.

This does not retry requests or change experiment inputs. Every failed attempt
remains in the transport log and is referenced by line and content hash.
"""
import hashlib
import json
import math


def review_transport(data, expected_models):
    lines = data.splitlines()
    rows = [json.loads(line) for line in lines]
    if not rows:
        raise ValueError('Empty transport evidence')

    def valid_time(value):
        return isinstance(value, (int, float)) and math.isfinite(value) and value >= 0

    def valid_hash(value):
        return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)

    def identity(row):
        return tuple(row.get(k) for k in ('path', 'model', 'request_sha256', 'forwarded_sha256', 'max_output_tokens'))

    def metadata_ok(row):
        return (valid_time(row.get('started_epoch')) and valid_time(row.get('duration_sec'))
                and valid_hash(row.get('request_sha256')) and valid_hash(row.get('forwarded_sha256'))
                and row.get('path') == '/v1/responses' and row.get('model') == 'deepseek-v4.1-flash'
                and row.get('max_output_tokens') == 32768)

    def success(row):
        terminal = row.get('terminal') or {}
        return (metadata_ok(row) and row.get('http_status') == 200 and not row.get('transport_error_type')
                and terminal.get('event') == 'response.completed' and terminal.get('status') == 'completed'
                and terminal.get('model') in expected_models and not terminal.get('incomplete_details'))

    successes = {}
    for i, row in enumerate(rows):
        if success(row):
            successes.setdefault(identity(row), []).append((i, row))

    def reference(i):
        return {'line': i + 1, 'record_sha256': hashlib.sha256(lines[i]).hexdigest(), 'record': rows[i]}

    recovered, rejected = [], []
    for i, row in enumerate(rows):
        if success(row):
            continue
        # Do not waive partial streams, incomplete responses, wrong models,
        # HTTP failures, or other transport error types.
        if (metadata_ok(row) and row.get('transport_error_type') == 'ReadTimeout'
                and row.get('http_status') is None and not row.get('terminal')):
            matches = [(j, candidate) for j, candidate in successes.get(identity(row), [])
                       if j > i and candidate['started_epoch'] >= row['started_epoch'] + row['duration_sec']]
            if matches:
                j, _ = min(matches, key=lambda pair: pair[1]['started_epoch'])
                recovered.append({'failed_attempt': reference(i), 'successful_retry': reference(j)})
                continue
        rejected.append(reference(i))
    return {'status': 'passed' if not rejected else 'failed',
            'policy': 'pre_header_read_timeout_with_later_identical_completed_retry_only',
            'transport_log_sha256': hashlib.sha256(data).hexdigest(),
            'attempt_count': len(rows), 'successful_attempt_count': sum(map(success, rows)),
            'recovered_read_timeout_count': len(recovered), 'rejected_count': len(rejected),
            'recovered': recovered, 'rejected': rejected}
