"""Offline exact-history append-only input recovery. No real agents/models."""
import json
from pathlib import Path
from uuid import uuid4
import unittest
from super_agent.runtime import RuntimeErrorState
from test_runtime import framed_report as report_for_test
from super_agent.cli import dispatch, parser, payload_for
from test_scheduling_policy import SchedulingPolicyTests

class InputSnapshotTests(unittest.TestCase):
    setUp = SchedulingPolicyTests.setUp
    def fixture(self, role='worker'):
        self.input=self.root/'input.json';self.input.write_text('{"value": 1, "result": "FAIL"}')
        owned=self.root/'owned';owned.mkdir();self.snapshot=owned/'snapshot.json';self.snapshot.write_bytes(self.input.read_bytes())
        self.task=self.runtime.enqueue(role,'Prepare','one',input_files=[str(self.input)],write_paths=[str(owned)] if role=='worker' else [])
        self.runtime.tick()
        self.task=self.runtime._task(self.task['id'])
        self.herdr._agents[self.task['name']]['agent_status']='done'
        self.input.write_text('{"value": 1, "result": "FAIL", "report_read": true}')
        return self.task
    def reconcile(self, **overrides):
        args=dict(task_id=self.task['id'],input_path=str(self.input),snapshot_path=str(self.snapshot),reason='MAIN only appended report-consumption fields')
        args.update(overrides)
        return dispatch(self.runtime,self.herdr.MAIN_SESSION,'reconcile-input-snapshot',args)
    def test_exact_snapshot_allows_original_report_without_reset(self):
        t=self.fixture();before=self.store.snapshot();self.reconcile();after=self.store.snapshot()
        for key in ('deadline','created_at','source_files','source_revision','write_paths','resources','session_id'):
            self.assertEqual(after['tasks'][t['id']][key],before['tasks'][t['id']][key])
        for key in ('goal','limits','created_at','paused','stopped','binding','effects'):
            self.assertEqual(after[key],before[key])
        self.assertEqual(after['events'][:-1],before['events'])
        self.assertEqual(after['events'][-1]['kind'],'task.input_snapshot_reconciled')
        result=self.runtime.collect(t['id'],report_for_test(self.runtime._task(t['id'])))
        self.assertEqual(result['state'],'delivered')
    def test_no_reconciliation_still_rejects(self):
        t=self.fixture();self.assertEqual(self.runtime.collect(t['id'],report_for_test(t))['status'],'needs_report')
    def test_changed_old_facts_rejected(self):
        self.fixture();before=self.store.snapshot()
        for value in ({'value':2,'result':'FAIL'}, {'value':True,'result':'FAIL'}, {'value':1}, []):
            self.input.write_text(json.dumps(value))
            with self.assertRaises(RuntimeErrorState):self.reconcile()
            self.assertEqual(self.store.snapshot(),before)
    def test_foreign_caller_and_reviewer_rejected(self):
        self.fixture()
        with self.assertRaises(RuntimeErrorState):
            dispatch(self.runtime,str(uuid4()),'reconcile-input-snapshot',dict(task_id=self.task['id'],input_path=str(self.input),snapshot_path=str(self.snapshot),reason='not Router'))
        # A Reviewer cannot use an append-only exception to accept changed inputs.
        self.runtime._update(self.task['id'],role='reviewer')
        with self.assertRaises(RuntimeErrorState):self.reconcile()
    def test_wrong_snapshot_unowned_or_undeclared_rejected(self):
        self.fixture()
        with self.assertRaises(RuntimeErrorState):self.reconcile(input_path=str(self.root/'foreign.json'))
        external=self.root/'external.json';external.write_bytes(self.snapshot.read_bytes())
        with self.assertRaises(RuntimeErrorState):self.reconcile(snapshot_path=str(external))
        self.snapshot.write_text('{"value":2}')
        with self.assertRaises(RuntimeErrorState):self.reconcile()
    def test_post_reconciliation_changes_invalidate_collection(self):
        t=self.fixture();self.reconcile();self.input.write_text('{"value":1,"result":"FAIL","report_read":true,"other":1}')
        self.assertEqual(self.runtime.collect(t['id'],report_for_test(t))['status'],'needs_report')
        self.reconcile();self.snapshot.write_text('{}')
        self.assertEqual(self.runtime.collect(t['id'],report_for_test(t))['status'],'needs_report')
    def test_expired_task_history_recovery_never_renews_deadline(self):
        t=self.fixture();self.clock.advance(901);self.runtime.tick();deadline=self.runtime._task(t['id'])['deadline'];self.reconcile()
        self.assertEqual(self.runtime._task(t['id'])['deadline'],deadline)
        self.assertEqual(self.runtime._task(t['id'])['state'],'expired')
    def test_cli_payload(self):
        a=parser().parse_args(['reconcile-input-snapshot','--task-id','id','--input-path','/in','--snapshot-path','/old','--reason','why'])
        self.assertEqual(payload_for(a),dict(task_id='id',input_path='/in',snapshot_path='/old',reason='why'))

def load_tests(loader, tests, pattern):return loader.loadTestsFromTestCase(InputSnapshotTests)
if __name__=='__main__':unittest.main()
