import hashlib
import json
import sys
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import LiveServerTestCase

import cli_sessions
import runner
import trae_session
from . import engine
from .models import Agent, Machine, Workflow


class TraeRunnerTests(LiveServerTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("trae-owner", is_staff=True)
        agent = Agent.objects.create(name="TRAE", creator=self.user, action="trae", pool="trae", instructions="核对结果")
        self.flow = Workflow.objects.create(name="TRAE 对话", version=1, creator=self.user, definition={"start": "回答", "nodes": {
            "回答": {"kind": "agent", "agent": agent.pk, "success": "done", "failure": "failed", "timeout": 10}}})
        Machine.objects.create(name="mac", pool="trae", token_hash=hashlib.sha256(b"trae-test").hexdigest())

    def run_cli(self, source, protocol="legacy"):
        task = engine.create_task(self.flow, "TRAE integration", "hello", self.user.username)
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            fake = state / "fake_cli.py"
            fake.write_text(source)
            runner.run_once(self.live_server_url, "trae-test", {"trae": {"driver": "trae", "protocol": protocol,
                "argv": [sys.executable, str(fake)]}}, state / "result.json")
        task.refresh_from_db()
        return task, task.attempt_set.get()

    def test_cli_reply_session_and_no_internal_configuration_in_events(self):
        source = '''import json,sys
assert '--print' in sys.argv and '--json' in sys.argv
job=json.loads(sys.argv[-1])
assert job['agent']['instructions']=='核对结果'
session=sys.argv[sys.argv.index('--session-id')+1]
print(json.dumps({'session_id':session,'agent_states':[{'instruction':'PRIVATE_INTERNAL_CONFIG',
 'messages':[{'role':'user','content':'hidden input'}, {'role':'assistant','content':'TRAE answer'}]}], 'error':None}, indent=2))
'''
        task, job = self.run_cli(source)
        self.assertEqual(task.status, "done", job.output)
        self.assertEqual(job.output, "TRAE answer")
        self.assertTrue(job.session)
        events = "\n".join(job.event_set.values_list("text", flat=True))
        self.assertNotIn("PRIVATE_INTERNAL_CONFIG", events)
        self.assertNotIn("hidden input", events)
        self.assertIn("TRAE answer", events)

    def test_zero_exit_auth_error_is_not_success(self):
        source = "import json; print(json.dumps({'session_id':'failed-session','agent_states':[], 'error':'401 Unauthorized: invalid token'}))"
        task, job = self.run_cli(source)
        self.assertEqual(task.status, "failed")
        self.assertEqual(job.exit_code, 1)
        self.assertIn("401 Unauthorized", job.output)

    def test_malformed_or_empty_responses_are_failures(self):
        task, job = self.run_cli("print('not JSON')")
        self.assertEqual(task.status, "failed")
        self.assertIn("解析失败", job.output)
        with self.assertRaises(ValueError):
            trae_session.result({"agent_states": []})
        with self.assertRaises(ValueError):
            trae_session.result({"agent_states": "invalid"})

    def test_resume_passes_session_and_reports_capability(self):
        script = "import json,sys; assert sys.argv[sys.argv.index('--resume')+1]=='previous'; print(json.dumps({'session_id':'previous','agent_states':[{'messages':[{'role':'assistant','content':'continued'}]}]}))"
        events = []
        def call(op, data):
            events.append(data.get("session"))
            return {"cancel": False, "messages": []}
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "cli.py"
            source.write_text(script)
            spec = {"driver": "trae", "argv": [sys.executable, str(source)]}
            self.assertTrue(cli_sessions.capabilities({"trae": spec})["trae"]["resume"])
            self.assertFalse(cli_sessions.capabilities({"trae": spec})["trae"]["steer"])
            self.assertEqual(cli_sessions.run(spec, {"id": 1, "timeout": 5, "resume": "previous"}, Path(temp), call), (0, "continued"))
        self.assertIn("previous", events)

    def test_v2_exec_stream_success_and_session(self):
        source = '''import json,sys
assert 'exec' in sys.argv and '--json' in sys.argv and '--query-timeout' not in sys.argv
assert sys.argv[sys.argv.index('--sandbox')+1]=='workspace-write'
job=json.load(sys.stdin)
assert job['agent']['instructions']=='核对结果'
for event in [{'type':'thread.started','thread_id':'v2-session'},
              {'type':'item.completed','item':{'type':'reasoning','text':'PRIVATE_REASONING'}},
              {'type':'item.completed','item':{'type':'agent_message','text':'CLI 2.0 answer'}},
              {'type':'turn.completed','usage':{'input_tokens':1}}]:
 print(json.dumps(event),flush=True)
'''
        task, job = self.run_cli(source, protocol="exec")
        self.assertEqual(task.status, "done", job.output)
        self.assertEqual(job.session, "v2-session")
        self.assertEqual(job.output, "CLI 2.0 answer")
        self.assertNotIn("PRIVATE_REASONING", "\n".join(job.event_set.values_list("text", flat=True)))

    def test_v2_entitlement_failure_is_reported(self):
        source = '''import json,sys
json.load(sys.stdin)
print(json.dumps({'type':'thread.started','thread_id':'blocked'}))
print(json.dumps({'type':'turn.failed','error':{'message':'会员可使用 CLI 功能，请升级权益'}}))
sys.exit(1)
'''
        task, job = self.run_cli(source, protocol="exec")
        self.assertEqual(task.status, "failed")
        self.assertIn("请升级权益", job.output)
        self.assertEqual(job.session, "blocked")

    def test_v2_resume_uses_exec_resume_and_stdin(self):
        script = '''import json,sys
assert sys.argv[sys.argv.index('resume')+1]=='v2-previous'
assert sys.argv[-1]=='-'
json.load(sys.stdin)
print(json.dumps({'type':'thread.started','thread_id':'v2-previous'}))
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'resumed'}}))
print(json.dumps({'type':'turn.completed'}))
'''
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "cli.py"
            source.write_text(script)
            spec = {"driver": "trae", "protocol": "exec", "argv": [sys.executable, str(source)]}
            result = cli_sessions.run(spec, {"id": 1, "timeout": 5, "resume": "v2-previous"}, Path(temp),
                                      lambda *_: {"cancel": False, "messages": []})
            self.assertEqual(result, (0, "resumed"))
