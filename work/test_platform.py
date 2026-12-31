import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import LiveServerTestCase, SimpleTestCase, TestCase

import cli_sessions
import release_actions
import runner
from . import engine, experiments, operations
from .models import Attempt, Baseline, Comment, Machine, Task, Workflow
from .tests import setup_data


class CollaborationTests(TestCase):
    def setUp(self):
        self.flow, self.machine = setup_data()
        self.task = engine.create_task(self.flow, "正文", "第一段\n第二段", "editor")
        self.user = get_user_model().objects.create_user("editor", is_staff=True)
        self.client.force_login(self.user)

    def change(self, op, **data):
        return self.client.post(f"/tasks/{self.task.pk}/", {"op": op, **data})

    def test_selected_text_rebase_and_followup(self):
        self.change("ask", base=1, start=4, end=7, question="依据？")
        comment = Comment.objects.get()
        engine.finish(self.machine, engine.claim(self.machine, ["review"]).pk, 0, "原始答复")
        self.change("followup", comment=comment.pk, question="再确认？")
        comment.refresh_from_db()
        job = engine.claim(self.machine, ["review"])
        self.assertIn("原始答复", job.context.text)
        engine.finish(self.machine, job.pk, 0, "第二次答复")
        self.change("edit", base=1, text="新增段落\n第一段\n第二段")
        self.change("accept", base=2, comment=comment.pk, replacement="新的结论")
        self.task.refresh_from_db()
        self.assertEqual(engine.current(self.task).text, "新增段落\n第一段\n新的结论")

    def test_live_logs_messages_artifacts_and_cancellation(self):
        job = engine.claim(self.machine, ["check"])
        record = {"sequence": 1, "channel": "tool", "text": "build log"}
        data = {"id": job.pk, "events": [record], "session": "session01"}
        self.change("message", thread="验证", recipient="check", text="核对最新样本")
        self.assertEqual(operations.pulse(self.machine, data)["messages"][0]["text"], "核对最新样本")
        operations.pulse(self.machine, data)
        self.assertEqual(job.event_set.count(), 1)
        self.change("evidence", attempt=job.pk, event=job.event_set.get().pk)
        doc = Task.objects.get(source=f"event:{job.event_set.get().pk}")
        self.assertEqual(engine.current(doc).text, "build log")
        ref = operations.save_artifact(self.machine, {"id": job.pk, "name": "report", "content": "YWJj"})
        self.assertEqual(self.client.get(f"/artifacts/{ref['artifact']}/").content, b"abc")
        self.change("cancel", attempt=job.pk)
        self.assertTrue(operations.pulse(self.machine, data)["cancel"])
        engine.finish(self.machine, job.pk, 130, "cancel")
        self.change("resume", attempt=job.pk)
        resumed = engine.claim(self.machine, ["check"])
        self.assertEqual(operations.payload(resumed)["resume"], "session01")
        self.assertEqual(operations.payload(resumed)["workspace"], job.pk)

    def test_project_isolation(self):
        group = Group.objects.create(name="other")
        isolated = engine.create_task(self.flow, "受限任务", "private", "owner", project=group)
        self.assertEqual(self.client.get(f"/tasks/{isolated.pk}/").status_code, 404)
        self.assertNotContains(self.client.get("/"), "受限任务")
        self.machine.project = group
        self.machine.save()
        self.assertEqual(engine.claim(self.machine, ["check"]).task_id, isolated.pk)

    def test_agent_decision_and_pinned_inputs(self):
        flow = Workflow.objects.create(name="审核流水线", version=1, definition={"start": "run", "nodes": {
            "run": {"kind": "job", "pool": "dev", "action": "pipeline", "decision": "agent", "judge": "judge",
                    "success": "done", "failure": "failed"}}})
        task = engine.create_task(flow, "test", "", "owner")
        engine.finish(self.machine, engine.claim(self.machine, ["pipeline"]).pk, 0, "evidence")
        decision = engine.claim(self.machine, ["judge"])
        self.assertIn("evidence", decision.context.text)
        engine.finish(self.machine, decision.pk, 0, '{"decision":"failure","reason":"missing results"}')
        task.refresh_from_db()
        self.assertEqual(task.status, "failed")

    def test_duplicate_promotion_fenced(self):
        plan = {"scope": "ci", "baseline": "v1", "candidate": "v2", "policy": {
            "groups": ["train", "holdout"], "holdout": "holdout", "direction": "lower", "gain": .1, "samples": 1}}
        tasks = [engine.create_task(self.flow, name, "", "owner", inputs={"experiment": plan}) for name in ("a", "b")]
        for task in tasks:
            exp = task.experiment
            evidence = {"baseline": "v1", "candidate": "v2", "groups": {g: [{"before": 10, "after": 8,
                        "checks_ok": True}] for g in plan["policy"]["groups"]}}
            self.assertTrue(experiments.evaluate(exp, evidence, task.attempt_set.get()))
            engine.enter(task, "done")
        experiments.promote(tasks[0])
        experiments.promote(tasks[0])
        with self.assertRaises(ValidationError):
            experiments.promote(tasks[1])


class ProtocolTests(SimpleTestCase):
    def test_codex_steer_resume_and_usage(self):
        adapter = """
import json,sys
def read(): return json.loads(sys.stdin.readline())
def send(d): print(json.dumps(d),flush=True)
assert read()['method']=='initialize'
send({'id':1,'result':{}})
assert read()['method']=='initialized'
request=read()
assert request['method']=='thread/resume' and request['params']['threadId']=='old'
send({'id':2,'result':{'thread':{'id':'old'}}})
assert read()['method']=='turn/start'
send({'id':3,'result':{'turn':{'id':'t'}}})
assert read()['method']=='turn/steer'
send({'method':'thread/tokenUsage/updated','params':{}})
send({'method':'item/completed','params':{'item':{'type':'agentMessage','text':'answer'}}})
send({'method':'turn/completed','params':{'turn':{'status':'completed'}}})
"""
        events = []
        def call(op, data):
            events.extend(data["events"])
            return {"cancel": False, "messages": [{"id": 1, "text": "steer"}]}
        with tempfile.TemporaryDirectory() as tmp:
            status = cli_sessions.run({"driver": "codex", "argv": [sys.executable, "-c", adapter]},
                                      {"id": 7, "resume": "old", "timeout": 5}, Path(tmp), call)
        self.assertEqual(status, (0, "answer"))
        self.assertIn("usage", [e["channel"] for e in events])

    def test_claude_protocol(self):
        script = ("import json,sys; assert json.loads(input())['type']=='user'; "
                  "print(json.dumps({'type':'result','session_id':'xyz','result':'ok'}),flush=True)")
        seen = []
        def call(op, data):
            seen.append(data.get("session"))
            return {"cancel": False, "messages": []}
        with tempfile.TemporaryDirectory() as tmp:
            result = cli_sessions.run({"driver": "claude", "argv": [sys.executable, "-c", script]},
                                      {"id": 3, "timeout": 5}, Path(tmp), call)
        self.assertEqual(result, (0, "ok"))
        self.assertIn("xyz", seen)


class ReleaseTests(LiveServerTestCase):
    def run_round(self, candidate_value):
        _, machine = setup_data()
        machine.pool = "release"
        machine.save()
        flow = Workflow.objects.get(name="基础设施灰度实验")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "repo"
            subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
            def make(value):
                (source / "value").write_text(str(value))
                release_actions.git(source, "add", "value")
                release_actions.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                    "commit", "-qm", str(value))
                return release_actions.git(source, "rev-parse", "HEAD")
            before, after = make(10), make(candidate_value)
            bare = root / "integration.git"
            subprocess.run(["git", "clone", "-q", "--bare", str(source), str(bare)], check=True)
            release_actions.git(bare, "update-ref", "refs/heads/main", before)
            release_actions.git(bare, "config", "user.name", "Test")
            release_actions.git(bare, "config", "user.email", "test@example.org")
            base = {"repo": str(bare)}
            actions = {k: {**base, "driver": k, "branch": "main"} for k in ("merge", "revert")}
            for phase in ("canary", "expand"):
                target = root / phase
                actions[phase] = {**base, "driver": "deploy", "root": str(target)}
                actions["undo-" + phase] = {**base, "driver": "rollback", "root": str(target)}
            actions["benchmark"] = {**base, "driver": "benchmark", "benchmark": [sys.executable, "-c",
                "import json;print(json.dumps({'value':int(open('value').read()),'checks_ok':True}))"]}
            inputs = {"experiment": {"scope": "ci", "baseline": before, "candidate": after,
                      "policy": {"groups": ["cold", "holdout"], "holdout": "holdout", "samples": 2,
                                 "direction": "lower", "gain": .1}}}
            task = engine.create_task(flow, "比较构建版本", "", "owner", inputs=inputs)
            user = get_user_model().objects.create_user("admin", is_staff=True)
            self.client.force_login(user)
            def approve():
                response = self.client.post(f"/tasks/{task.pk}/", {"op": "success", "base": 1, "step": task.steps})
                self.assertEqual(response.status_code, 302)
            approve()
            for _ in range(12):
                if not runner.run_once(self.live_server_url, "local-test", actions, root / "result.json"):
                    break
            task.refresh_from_db()
            if candidate_value < 10:
                self.assertEqual(task.node, "验收", list(task.attempt_set.values_list("output", flat=True)))
                for phase in ("canary", "expand"):
                    self.assertEqual((root / phase / "current" / "value").read_text(), str(candidate_value))
                approve()
                task.refresh_from_db()
                experiments.promote(task)
                self.assertEqual(Baseline.objects.get().version, after)
                follow = operations.apply_action(task, {"op": "next", "title": "下一轮", "candidate": "new"}, "owner")
                self.assertEqual(follow.experiment.baseline, after)
            else:
                self.assertEqual(task.status, "failed")
                self.assertFalse((root / "canary" / "current").exists())
                self.assertEqual(task.experiment.verdict, "failed")
                self.assertEqual(release_actions.git(bare, "show", "main:value"), "10")
                self.assertEqual(Baseline.objects.get().version, before)

    def test_evaluate_canary_expand_promote_next(self):
        self.run_round(7)

    def test_regression_rolls_back_code_and_canary(self):
        self.run_round(13)
