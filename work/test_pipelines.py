import json
import socket
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import LiveServerTestCase

import pipeline_actions
import runner
from . import engine, operations
from .models import Artifact, Machine, Task, Workflow


class ScriptPipelineTests(LiveServerTestCase):
    def setUp(self):
        import hashlib
        self.user = get_user_model().objects.create_user("pipeline-owner", is_staff=True)
        self.client.force_login(self.user)
        self.machine = Machine.objects.create(name="pipeline-machine", pool="test",
            token_hash=hashlib.sha256(b"pipeline-token").hexdigest())
        self.script = (Path(__file__).resolve().parents[1] / "examples/service-pipeline.sh").read_text()

    def publish(self, script=None, **changes):
        data = {"name": "service cases", "project": "", "mode": "script", "budget": 3,
            "script": self.script if script is None else script, "script_pool": "test", "script_action": "pipeline",
            "script_timeout": 30, "script_artifacts": "reports/results.json\nreports/cases.log\nreports/cleanup.log",
            "inputs-TOTAL_FORMS": 1, "inputs-INITIAL_FORMS": 0,
            "inputs-0-name": "suite", "inputs-0-label": "Case 集", "inputs-0-type": "text", "inputs-0-default": "smoke",
            "op": "publish", **changes}
        return self.client.post("/settings/workflows/new/", data)

    def task(self):
        flow = Workflow.objects.get(name="service cases")
        response = self.client.post("/", {"workflow": flow.pk, "title": "deploy and test", "field:suite": "smoke"})
        self.assertEqual(response.status_code, 302, response.content.decode())
        return Task.objects.get(title="deploy and test")

    def test_publish_deploy_service_run_cases_collect_reports_and_cleanup(self):
        response = self.publish()
        self.assertEqual(response.status_code, 302, response.content.decode())
        task = self.task()
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            self.assertTrue(runner.run_once(self.live_server_url, "pipeline-token", {"pipeline": {"driver": "pipeline"}}, state / "receipt.json"))
            task.refresh_from_db()
            job = task.attempt_set.get()
            self.assertEqual(task.status, "done", job.output)
            self.assertIn("[deploy]", job.output)
            self.assertIn("[cases]", job.output)
            self.assertTrue(job.event_set.exists())
            result = json.loads(bytes(Artifact.objects.get(attempt=job, name="results.json").content))
            self.assertEqual(result, {"suite": "smoke", "passed": 1, "failed": 0})
            self.assertEqual(bytes(Artifact.objects.get(attempt=job, name="cleanup.log").content), b"cleanup complete\n")
            port = int((state / "workspaces" / str(job.pk) / "service.port").read_text())
            with socket.socket() as sock:
                self.assertNotEqual(sock.connect_ex(("127.0.0.1", port)), 0)

    def test_failed_case_stops_pipeline_preserves_error_and_runs_cleanup(self):
        script = "trap 'printf cleaned > cleanup.log' EXIT\necho '[deploy] ok'\necho 'case failed'\nfalse\necho 'must not execute'\n"
        response = self.publish(script, script_artifacts="cleanup.log\nmissing-report.json")
        self.assertEqual(response.status_code, 302)
        task = self.task()
        with tempfile.TemporaryDirectory() as temp:
            runner.run_once(self.live_server_url, "pipeline-token", {"pipeline": {"driver": "pipeline"}}, Path(temp) / "receipt.json")
        task.refresh_from_db()
        job = task.attempt_set.get()
        self.assertEqual(task.status, "failed")
        self.assertIn("case failed", job.output)
        self.assertNotIn("must not execute", job.output)
        self.assertEqual(bytes(job.artifact_set.get(name="cleanup.log").content), b"cleaned")

    def test_timeout_and_cancel_allow_cleanup(self):
        script = "trap 'echo cleaned > cleanup.log' EXIT\ntrap 'exit 130' TERM INT\necho started > started\nsleep 30\n"
        self.assertEqual(self.publish(script, script_timeout=1, script_artifacts="cleanup.log").status_code, 302)
        task = self.task()
        job = engine.claim(self.machine, ["pipeline"])
        payload = operations.payload(job)
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            def call(op, data):
                return {"cancel": False, "messages": []}
            code, _ = runner.execute({"driver": "pipeline"}, payload, state, call)
            self.assertEqual(code, 124)
            self.assertEqual((state / "workspaces" / str(job.pk) / "cleanup.log").read_text(), "cleaned\n")
        payload["timeout"] = 30
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            def cancel(op, data):
                return {"cancel": (state / "workspaces" / str(job.pk) / "started").exists(), "messages": []}
            code, _ = runner.execute({"driver": "pipeline"}, payload, state, cancel)
            self.assertEqual(code, 130)
            self.assertTrue((state / "workspaces" / str(job.pk) / "cleanup.log").exists())

    def test_script_requires_runner_opt_in_and_valid_paths_and_syntax(self):
        self.assertEqual(self.publish("if then\n").status_code, 400)
        self.assertFalse(Workflow.objects.filter(name="service cases").exists())
        self.assertEqual(self.publish("echo ok", script_artifacts="../secret").status_code, 400)
        self.assertEqual(self.publish("echo ok", script_artifacts="").status_code, 302)
        task = self.task()
        job = engine.claim(self.machine, ["pipeline"])
        with tempfile.TemporaryDirectory() as temp, self.assertRaisesRegex(ValueError, "未启用"):
            runner.execute(["bash", "-c", "exit 0"], operations.payload(job), Path(temp), lambda *_: {})
        with self.assertRaises(ValueError):
            pipeline_actions.validate_artifacts(["a/result.json", "b/result.json"])
        flow = task.workflow
        flow.definition["nodes"]["流水线"]["settings"]["pipeline"]["script"] = "echo changed"
        with self.assertRaises(ValidationError):
            flow.save()
