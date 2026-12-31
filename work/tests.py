import hashlib
import json
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import LiveServerTestCase, TestCase
from django.utils import timezone

import runner
from . import engine
from .models import Attempt, Comment, Machine, Task, Workflow


def setup_data():
    call_command("bootstrap")
    machine = Machine.objects.create(name="dev01", pool="dev",
                                     token_hash=hashlib.sha256(b"local-test").hexdigest())
    return Workflow.objects.get(name="机器验证"), machine


class ControlTests(TestCase):
    def setUp(self):
        self.flow, self.machine = setup_data()
        self.user = get_user_model().objects.create_user("reviewer", is_staff=True)
        self.client.force_login(self.user)
        self.task = engine.create_task(self.flow, "构建", "检查🙂缓存", "reviewer")

    def change(self, **data):
        return self.client.post(f"/tasks/{self.task.pk}/", data)

    def test_review_uses_versioned_selection(self):
        self.change(op="ask", base=1, start=2, end=5, question="如何分组？")
        comment = Comment.objects.get()
        job = engine.claim(self.machine, ["review"])
        self.assertIn("选区：🙂缓存", job.context.text)
        engine.finish(self.machine, job.pk, 0, "冷热缓存")
        self.assertContains(self.client.get(f"/tasks/{self.task.pk}/"), "冷热缓存")
        self.change(op="accept", base=1, comment=comment.pk, replacement="冷热缓存")
        self.task.refresh_from_db()
        self.assertEqual(engine.current(self.task).text, "检查冷热缓存")
        self.assertEqual(self.task.revisions.count(), 2)

    def test_conflict_and_close(self):
        self.change(op="ask", base=1, start=0, end=2, question="为什么？")
        comment = Comment.objects.get()
        job = engine.claim(self.machine, ["review"])
        self.change(op="edit", base=1, text="新的说明")
        engine.finish(self.machine, job.pk, 0, "建议")
        self.assertEqual(self.change(op="accept", base=2, comment=comment.pk, replacement="过期").status_code, 400)
        self.change(op="close", base=2, comment=comment.pk)
        self.task.refresh_from_db()
        self.assertEqual(engine.current(self.task).text, "新的说明")
        self.assertEqual(Comment.objects.get().status, "close")

    def test_authorization_routing_and_replay(self):
        self.assertEqual(self.client.post("/runner/claim/", {}).status_code, 403)
        other = Machine.objects.create(name="stage01", pool="stage")
        self.assertIsNone(engine.claim(other, ["check"]))
        job = engine.claim(self.machine, ["check"])
        self.assertIsNone(engine.claim(self.machine, ["check"]))
        with self.assertRaises(Attempt.DoesNotExist):
            engine.finish(other, job.pk, 0, "ok")
        engine.finish(self.machine, job.pk, 0, "ok")
        engine.finish(self.machine, job.pk, 0, "ok")
        with self.assertRaises(ValidationError):
            engine.finish(self.machine, job.pk, 1, "different")
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "waiting")
        self.change(op="failure", step=2, base=1)
        self.assertEqual(Attempt.objects.filter(task=self.task).count(), 2)
        self.assertEqual(self.change(op="success", step=2, base=1).status_code, 400)

    def test_expiry_does_not_repeat_job(self):
        job = engine.claim(self.machine, ["check"])
        Attempt.objects.filter(pk=job.pk).update(deadline=timezone.now() - timedelta(seconds=1))
        call_command("reconcile_runs")
        self.assertIsNone(engine.claim(self.machine, ["check"]))
        self.change(op="failure", step=1, base=1)
        engine.finish(self.machine, job.pk, 0, "late")
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "failed")
        self.assertEqual(Attempt.objects.get().output, "late")

    def test_old_result_requires_review(self):
        job = engine.claim(self.machine, ["check"])
        self.change(op="edit", base=1, text="new")
        engine.finish(self.machine, job.pk, 0, "ok")
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "review")

    def test_invalid_template_and_budget(self):
        with self.assertRaises(ValidationError):
            engine.validate_flow({"start": "bad", "nodes": {}})
        flow = Workflow.objects.create(name="loop", version=1, definition={
            "start": "retry", "budget": 1, "nodes": {"retry": {"kind": "job", "pool": "dev",
            "action": "loop", "success": "done", "failure": "retry"}}})
        task = engine.create_task(flow, "loop", "", "owner")
        job = engine.claim(self.machine, ["loop"])
        engine.finish(self.machine, job.pk, 1, "failure")
        task.refresh_from_db()
        self.assertEqual(task.status, "exhausted")


class RunnerIntegrationTest(LiveServerTestCase):
    def test_real_http_worker_handoff(self):
        flow, machine = setup_data()
        flow.definition["nodes"]["验收"] = {"kind": "agent", "pool": "dev", "action": "inspect",
                                        "success": "done", "failure": "failed"}
        second = Workflow.objects.create(name=flow.name, version=2, definition=flow.definition)
        user = get_user_model().objects.create_user("operator", is_staff=True)
        self.client.force_login(user)
        self.assertContains(self.client.get("/"), "任务看板")
        self.client.post("/", {"workflow": second.pk, "title": "two stages", "text": "from task"})
        actions = {"check": [sys.executable, "-c", "import json,sys;print(json.load(sys.stdin)['context'])"],
                   "inspect": [sys.executable, "-c", "import json,sys;print(json.load(sys.stdin)['prior_results'][0]['output'])"]}
        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / "result.json"
            for _ in actions:
                self.assertTrue(runner.run_once(self.live_server_url, "local-test", actions, receipt))
            self.assertFalse(runner.run_once(self.live_server_url, "local-test", actions, receipt))
        self.assertEqual(Task.objects.get().status, "done")
        self.assertEqual(Attempt.objects.latest("sequence").output.strip(), "from task")
