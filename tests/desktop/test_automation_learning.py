from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from kolos_states.automation_learning import Case, Library, ZERO
from kolos_states.automation_learning_cli import _case, _teacher_events


USAGE = {'input_tokens': 42, 'cached_input_tokens': 10, 'output_tokens': 7}
PAUSE = Case('campaign-diagnostic', 1, {'observation': 'paused_with_activity'},
             ('check_pause_reason', 'check_campaign_scope'), None,
             {'observation': 'verified_active'}, 'read-only campaign snapshot')
COVERAGE = Case('report-diagnostic', 1, {'observation': 'incomplete_report'},
                ('check_report_files', 'wait_for_report'), None,
                {'observation': 'complete_report'}, 'read-only report manifest')


class AutomationLearningTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / 'lessons.sqlite3'
        self.library = Library(self.path)

    def _unexpected_call(self, _):
        self.fail('Known diagnostics must never call Codex')

    def test_defined_case_and_fresh_repeat_have_zero_usage(self):
        known = replace(PAUSE, expected='check_pause_reason')
        for slot in ('one', 'two'):
            receipt = self.library.resolve(known, 'example', slot, self._unexpected_call)
            self.assertEqual((receipt['status'], receipt['action'], receipt['usage']),
                             ('local', 'check_pause_reason', ZERO))

    def test_one_batch_filters_known_cases_and_validates_each_answer(self):
        known = replace(PAUSE, facts={'observation': 'pending'}, expected='check_campaign_scope')
        calls = []

        def teacher(prompt):
            cases = json.loads(prompt.split('\n', 1)[1])
            calls.append(cases)
            self.assertEqual([case['facts'] for case in cases.values()], [PAUSE.facts, COVERAGE.facts])
            return dict(model_calls=1, usage=USAGE, error=None, reply=json.dumps({
                '1': {'when': PAUSE.facts, 'action': 'check_pause_reason'},
                '2': {'when': COVERAGE.facts, 'action': 'change_campaign'},
            }))

        rows = self.library.resolve_many([known, PAUSE, COVERAGE, PAUSE], 'example', 'one', teacher)
        self.assertEqual(len(calls), 1)
        self.assertEqual([row['status'] for row in rows], ['local', 'learned', 'unverified', 'learned'])
        self.assertEqual(sum(row['model_calls'] for row in rows), 1)
        self.assertEqual({k: sum(row['usage'][k] for row in rows) for k in USAGE}, USAGE)
        self.assertIsNone(self.library.get(COVERAGE))
        self.assertIsNotNone(self.library.get(PAUSE))

    def test_reuses_lesson_only_for_same_observation_and_version(self):
        self.assertTrue(self.library.add(PAUSE, {'when': PAUSE.facts, 'action': 'check_pause_reason'}, 'example'))
        reused = self.library.resolve(PAUSE, 'other-example', 'next', self._unexpected_call)
        self.assertEqual((reused['status'], reused['usage']), ('reused', ZERO))
        version = self.library.resolve(replace(PAUSE, version=2), 'example', 'next')
        different = self.library.resolve(replace(PAUSE, facts={'observation': 'paused_without_activity'}), 'example', 'next')
        self.assertEqual([version['status'], different['status']], ['needs_lesson', 'needs_lesson'])

    def test_cli_reads_case_receipts_without_model(self):
        known = replace(PAUSE, expected='check_pause_reason')
        packet = json.dumps({'automation': 'example', 'slot': 'one', 'cases': [asdict(known), asdict(COVERAGE)]})
        run = subprocess.run([sys.executable, '-B', '-m', 'kolos_states.automation_learning_cli', '--db', str(self.path)],
                             input=packet, capture_output=True, encoding='utf-8', check=True)
        result = json.loads(run.stdout)
        self.assertFalse(result['may_execute'])
        self.assertEqual([row['status'] for row in result['lessons']], ['local', 'needs_lesson'])

    def test_counterexample_must_differ_in_a_relevant_fact(self):
        weak = replace(PAUSE, counterexample={**PAUSE.facts, 'other_field': 'new'})
        result = self.library.resolve(weak, 'example', 'one', self._unexpected_call)
        self.assertEqual(result['status'], 'unverified')
        with self.assertRaises(ValueError):
            _case({**asdict(weak), 'admissible': list(weak.admissible)})

    def test_case_version_must_fit_sqlite(self):
        with self.assertRaises(ValueError):
            _case({**asdict(PAUSE), 'admissible': list(PAUSE.admissible), 'version': 2**63})

    def test_unexpected_cli_tool_event_prevents_accepting_a_reply(self):
        events = [dict(type='item.started', item={'type': 'command_execution'}),
                  dict(type='item.completed', item={'type': 'agent_message', 'text': '{}'}),
                  dict(type='turn.completed', usage=USAGE)]
        reply = _teacher_events('\n'.join(map(json.dumps, events)))
        self.assertEqual(reply['error'], 'unexpected_codex_tool')
        self.assertEqual(reply['usage'], USAGE)
        self.assertIsNone(reply['reply'])


if __name__ == '__main__':
    unittest.main()
