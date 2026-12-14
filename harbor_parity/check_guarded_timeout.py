# /// script
# requires-python = ">=3.13"
# dependencies = ["huggingface-hub==0.36.0", "toml==0.10.2"]
# ///
"""Offline regression checks for valid timeout rewards and native snapshots."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from guarded_aggregate import TIMEOUT_POLICY, harbor_scores, native_score_eligible, require_valid_harbor_result
from guarded_run import original_task


class TimeoutOutcomes(unittest.TestCase):
    def result(self):
        return {'reward_valid': True, 'task_id': {'path': '/tasks/example'},
                'exception_info': {'exception_type': 'AgentTimeoutError', 'policy': dict(TIMEOUT_POLICY)},
                'verifier_result': {'rewards': {'reward': .78}}}

    def test_timeout_without_completed_turn_is_scored_and_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trial = root/'job/trial'
            trial.mkdir(parents=True)
            result = self.result()
            path = trial/'result.json'
            path.write_text(json.dumps(result))
            before = path.read_bytes()
            self.assertEqual(harbor_scores(root, {'example'}), {'example': .78})
            self.assertEqual(path.read_bytes(), before)

    def test_invalid_or_missing_rewards_do_not_become_scores(self):
        for change in ({'reward_valid': False}, {'reward_valid': None},
                       {'verifier_result': {'rewards': {'reward': float('nan')}}},
                       {'verifier_result': {'rewards': {}}}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp);trial = root/'job/trial';trial.mkdir(parents=True)
                (trial/'result.json').write_text(json.dumps(dict(self.result(), **change)))
                with self.assertRaises(ValueError):
                    harbor_scores(root, {'example'})

    def test_infrastructure_and_additional_step_errors_remain_blocked(self):
        for name in ('ApiRateLimitError', 'VerifierTimeoutError', 'SandboxBuildFailedError'):
            result = self.result();result['exception_info']['exception_type'] = name
            with self.assertRaises(ValueError): require_valid_harbor_result(result)
        result = self.result();result['step_results'] = [{'exception_info': {'exception_type': 'ApiError'}}]
        with self.assertRaises(ValueError): require_valid_harbor_result(result)

    def test_natural_completion_still_requires_completed_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);trial = root/'job/trial';(trial/'agent').mkdir(parents=True)
            result = self.result();result['exception_info'] = None
            (trial/'result.json').write_text(json.dumps(result))
            (trial/'agent/codex.txt').write_text('{"type":"turn.failed"}\n')
            with self.assertRaises(ValueError): harbor_scores(root, {'example'})

    def native(self, *, timeout=True, missing=False, capture_error=False, stop_error=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);(root/'tasks-codex/example').mkdir(parents=True)
            (root/'tasks-codex/example/instruction.md').write_text('fixture question')
            directory = root/'original';(directory/'reports').mkdir(parents=True)
            operations = []

            def command(args, **kwargs):
                operations.append(args)
                if args[:2] == ['docker', 'stop'] and stop_error:
                    raise subprocess.CalledProcessError(1, args)
                return subprocess.CompletedProcess(args, 0)

            def process(args, **kwargs):
                operations.append(args)
                if args[:2] == ['docker', 'cp'] and args[2].endswith(':/app/report.md'):
                    if missing or capture_error:
                        return subprocess.CompletedProcess(args, 1, '',
                            'daemon unavailable' if capture_error else 'Could not find the file /app/report.md')
                    Path(args[3]).write_text('Report at deadline, unchanged.')
                return subprocess.CompletedProcess(args, 0, '', '')

            def agent(*args, **kwargs):
                if timeout: raise subprocess.TimeoutExpired('fixture', 7200)
                kwargs['output'].write('{"type":"turn.completed"}\n')
                return 0

            with patch('guarded_run.run_command', side_effect=command), \
                 patch('guarded_run.subprocess.run', side_effect=process), \
                 patch('guarded_run.run_agent_command', side_effect=agent), \
                 patch('research_guard.install_guard', return_value='fixture'), \
                 patch('research_guard.export_guard'):
                result = original_task(root, directory, 'example', {'image_id': 'fixture', 'codex_config': {}},
                    {'API_KEY': 'fixture-not-a-key', 'RR_GUARD_DIRECTORY': str(root),
                     'RR_GUARD_URL': 'http://localhost:8772', 'OPENAI_BASE_URL': 'http://localhost:8771'})
            if not stop_error:
                stop = next(i for i, args in enumerate(operations) if args[:2] == ['docker', 'stop'])
                capture = next(i for i, args in enumerate(operations)
                               if args[:2] == ['docker', 'cp'] and args[2].endswith(':/app/report.md'))
                self.assertLess(stop, capture)
            return result, (directory/'reports/example.md').exists()

    def test_native_timeout_grades_snapshot_without_faking_completion(self):
        result, report = self.native()
        self.assertEqual(result['status'], 'timed_out')
        self.assertTrue(native_score_eligible(result));self.assertTrue(report)

    def test_native_normal_completion_preserved(self):
        result, report = self.native(timeout=False)
        self.assertEqual(result['status'], 'completed');self.assertTrue(report)

    def test_missing_report_eligible_for_existing_zero_report_rule(self):
        result, report = self.native(missing=True)
        self.assertTrue(native_score_eligible(result));self.assertFalse(report)

    def test_capture_or_stop_failure_is_never_valid_timeout_score(self):
        for opts in ({'capture_error': True}, {'stop_error': True}):
            result, report = self.native(**opts)
            self.assertFalse(native_score_eligible(result));self.assertFalse(report)


if __name__ == '__main__':
    unittest.main()
