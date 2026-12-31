"""Configuration HTTP contracts and real Runner handoff regression tests."""
import hashlib
import json
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import LiveServerTestCase, TestCase
from django.utils import timezone

import runner
from . import automations, engine, operations
from .config_views import stamp
from .models import Agent, Automation, Machine, Skill, Task, Trigger, Workflow


def fixture():
    user = get_user_model().objects.create_user("config-owner", is_staff=True)
    skill = Skill.objects.create(name="证据核验", creator=user, content="返回可核对的证据")
    agent = Agent.objects.create(name="审阅者", creator=user, action="review", pool="dev", instructions="先验证再回答", model="local-model")
    agent.skills.add(skill)
    flow = Workflow.objects.create(name="Agent 验收", version=1, creator=user, definition={"start": "分析", "nodes": {
        "分析": {"kind": "agent", "agent": agent.pk, "success": "确认", "failure": "failed"},
        "确认": {"kind": "human", "success": "done", "failure": "分析"}}})
    machine = Machine.objects.create(name="local", pool="dev", creator=user, token_hash=hashlib.sha256(b"test-token").hexdigest(), slots=4)
    return user, skill, agent, flow, machine


class ConfigurationHTTPTests(TestCase):
    def setUp(self):
        self.user, self.skill, self.agent, self.flow, self.machine = fixture()
        self.client.force_login(self.user)

    def test_all_configuration_pages_render(self):
        for kind in ("agents", "skills", "machines", "automations", "workflows"):
            self.assertContains(self.client.get(f"/settings/{kind}/"), "基础架构")
            self.assertContains(self.client.get(f"/settings/{kind}/new/"), "所属项目")
        for kind, obj in (("agents", self.agent), ("skills", self.skill), ("machines", self.machine), ("workflows", self.flow)):
            self.assertEqual(self.client.get(f"/settings/{kind}/{obj.pk}/").status_code, 200)
        self.assertEqual(self.client.get("/inbox/").status_code, 200)

    def test_agent_snapshot_disable_and_global_concurrency(self):
        first = engine.create_task(self.flow, "first", "", self.user.username)
        second = engine.create_task(self.flow, "second", "", self.user.username)
        self.agent.instructions = "updated"
        self.agent.model = "next-model"
        self.agent.version = 2
        self.agent.save()
        self.agent.skills.clear()
        claimed = engine.claim(self.machine, ["review"])
        payload = operations.payload(claimed)
        self.assertEqual(payload["agent"]["instructions"], "先验证再回答")
        self.assertEqual(payload["agent"]["skills"][0]["content"], self.skill.content)
        self.assertEqual(payload["settings"]["model"], "local-model")
        self.assertIsNone(engine.claim(self.machine, ["review"]))
        engine.finish(self.machine, claimed.pk, 0, "ok")
        self.agent.enabled = False
        self.agent.save()
        self.assertIsNone(engine.claim(self.machine, ["review"]))
        self.agent.enabled = True
        self.agent.save()
        self.assertEqual(engine.claim(self.machine, ["review"]).task_id, second.pk)
        self.assertContains(self.client.get("/inbox/"), first.title)

    def test_private_agent_and_foreign_project_cannot_be_used(self):
        other = get_user_model().objects.create_user("other", is_staff=True)
        self.agent.shared = False
        self.agent.save()
        self.client.force_login(other)
        self.assertEqual(self.client.get(f"/settings/agents/{self.agent.pk}/").status_code, 404)
        with self.assertRaises(ValidationError):
            engine.create_task(self.flow, "denied", "", other.username)
        self.agent.allowed_users.add(other)
        task = engine.create_task(self.flow, "allowed", "", other.username)
        self.agent.allowed_users.clear()
        self.assertIsNone(engine.claim(self.machine, ["review"]))
        self.assertEqual(task.attempt_set.get().status, "queued")
        group = Group.objects.create(name="isolated")
        foreign = Workflow.objects.create(name="foreign", version=1, creator=other, project=group, definition=self.flow.definition)
        self.assertEqual(self.client.post("/", {"workflow": foreign.pk, "title": "bypass"}).status_code, 404)
        response = self.client.post(f"/tasks/{task.pk}/", {"op": "converse", "workflow": foreign.pk, "text": "private"})
        self.assertEqual(response.status_code, 400)

    def flow_post(self, **extra):
        return {"name": "UI pipeline", "description": "HTTP configured", "project": "", "start": "分析", "budget": 5,
                "nodes-TOTAL_FORMS": 1, "nodes-INITIAL_FORMS": 0, "nodes-MIN_NUM_FORMS": 0, "nodes-MAX_NUM_FORMS": 50,
                "nodes-0-name": "分析", "nodes-0-kind": "agent", "nodes-0-agent": self.agent.pk,
                "nodes-0-success": "done", "nodes-0-failure": "failed", "nodes-0-timeout": 60, "nodes-0-decision": "auto",
                "inputs-TOTAL_FORMS": 1, "inputs-INITIAL_FORMS": 0, "inputs-MIN_NUM_FORMS": 0, "inputs-MAX_NUM_FORMS": 50,
                "inputs-0-name": "branch", "inputs-0-label": "分支", "inputs-0-type": "text", "inputs-0-required": "on",
                "inputs-0-default": "main", "op": "publish", **extra}

    def test_template_publish_clone_immutable_and_task_fields(self):
        response = self.client.post("/settings/workflows/new/", self.flow_post())
        self.assertEqual(response.status_code, 302, response.content.decode())
        flow = Workflow.objects.get(name="UI pipeline")
        self.assertTrue(flow.published)
        response = self.client.post("/", {"workflow": flow.pk, "title": "from-ui"})
        self.assertEqual(response.status_code, 302)
        task = Task.objects.get(title="from-ui")
        self.assertEqual(task.inputs["branch"], "main")
        self.assertEqual(task.attempt_set.get().agent_id, self.agent.pk)
        response = self.client.post(f"/settings/workflows/{flow.pk}/", self.flow_post(stamp=stamp(flow)))
        self.assertContains(response, "不可修改", status_code=400)
        self.client.post(f"/settings/workflows/{flow.pk}/", {"op": "clone"})
        self.assertFalse(Workflow.objects.get(name=flow.name, version=2).published)
        flow.definition = {}
        with self.assertRaises(ValidationError):
            flow.save()

    def test_template_rejects_broken_edges_and_duplicate_nodes(self):
        response = self.client.post("/settings/workflows/new/", self.flow_post(**{"nodes-0-success": "missing"}))
        self.assertContains(response, "目标节点不存在", status_code=400)
        data = self.flow_post(**{"nodes-TOTAL_FORMS": 2})
        data.update({key.replace("nodes-0-", "nodes-1-"): value for key, value in list(data.items()) if key.startswith("nodes-0-")})
        self.assertContains(self.client.post("/settings/workflows/new/", data), "不可重复", status_code=400)
        self.assertFalse(Workflow.objects.filter(name="UI pipeline").exists())

    def test_skill_publishes_new_version_and_preserves_binding(self):
        response = self.client.post(f"/settings/skills/{self.skill.pk}/", {"name": self.skill.name, "project": "",
            "content": "新版本要求", "stamp": stamp(self.skill)})
        self.assertEqual(response.status_code, 302, response.content.decode())
        self.assertEqual(Skill.objects.get(name=self.skill.name, version=2).content, "新版本要求")
        self.skill.refresh_from_db()
        self.assertEqual(self.skill.content, "返回可核对的证据")
        self.assertEqual(self.agent.skills.get(), self.skill)

    def test_machine_token_is_one_time_and_rotates(self):
        response = self.client.post("/settings/machines/new/", {"name": "registered", "pool": "dev", "slots": 2,
                                                              "project": "", "labels": "linux, test", "enabled": "on"})
        self.assertEqual(response.status_code, 200, response.content.decode())
        token = response.context["token"]
        machine = Machine.objects.get(name="registered")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(machine.token_hash, hashlib.sha256(token.encode()).hexdigest())
        self.assertNotContains(self.client.get(f"/settings/machines/{machine.pk}/"), token)
        rotated = self.client.post(f"/settings/machines/{machine.pk}/", {"op": "rotate", "stamp": stamp(machine)})
        self.assertNotEqual(rotated.context["token"], token)
        self.assertEqual(self.client.post("/runner/claim/", json.dumps({"actions": []}), content_type="application/json",
                                        HTTP_AUTHORIZATION="Bearer " + token).status_code, 403)

    def test_webhook_idempotency_budget_auth_and_pause(self):
        auto = Automation.objects.create(name="hook", creator=self.user, workflow=self.flow, title="triggered", kind="webhook",
                                         enabled=True, daily_limit=1, token_hash=hashlib.sha256(b"hook-token").hexdigest())
        def send(key, token="hook-token"):
            return self.client.post(f"/hooks/{auto.pk}/", HTTP_AUTHORIZATION="Bearer " + token, HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(send("event", "wrong").status_code, 403)
        first = send("event").json()
        self.assertTrue(first["created"])
        self.assertFalse(send("event").json()["created"])
        self.assertEqual(Trigger.objects.count(), 1)
        self.assertEqual(send("other").status_code, 409)
        self.assertEqual(send("").status_code, 409)
        self.assertEqual(first["task"], Trigger.objects.get().task_id)
        auto.enabled = False
        auto.save()
        self.assertEqual(send("paused").status_code, 409)

    def test_interval_tick_skips_busy_does_not_catch_up_or_duplicate(self):
        auto = Automation.objects.create(name="schedule", creator=self.user, workflow=self.flow, title="scheduled", kind="interval",
                                         enabled=True, next_due=timezone.now() - timedelta(days=1))
        self.assertEqual(automations.tick(), 1)
        self.assertEqual(automations.tick(), 0)
        auto.refresh_from_db()
        auto.next_due = timezone.now() - timedelta(seconds=1)
        auto.save()
        self.assertEqual(automations.tick(), 0)
        auto.refresh_from_db()
        self.assertIn("尚未结束", auto.last_error)
        self.assertGreater(auto.next_due, timezone.now())

    def test_agent_form_save_conflict_and_owner_permissions(self):
        data = {"name": "new-agent", "project": "", "action": "review", "pool": "dev", "model": "model",
                "instructions": "验证", "concurrency": 2, "shared": "on", "enabled": "on", "version": 1,
                "skills": [self.skill.pk]}
        response = self.client.post("/settings/agents/new/", data)
        self.assertEqual(response.status_code, 302, response.content.decode())
        agent = Agent.objects.get(name="new-agent")
        self.assertEqual(agent.skills.get(), self.skill)
        data["stamp"] = stamp(agent)
        data["instructions"] = "新说明"
        self.assertEqual(self.client.post(f"/settings/agents/{agent.pk}/", data).status_code, 302)
        self.assertContains(self.client.post(f"/settings/agents/{agent.pk}/", data), "已有新版本", status_code=400)
        other = get_user_model().objects.create_user("reader", is_staff=True)
        self.client.force_login(other)
        agent.refresh_from_db()
        data.update(stamp=stamp(agent), version=agent.version)
        self.assertEqual(self.client.post(f"/settings/agents/{agent.pk}/", data).status_code, 403)

    def test_automation_form_checks_inputs_and_triggers_saved_template(self):
        data = {"name": "UI automation", "project": "", "workflow": self.flow.pk, "kind": "webhook",
                "interval_minutes": 60, "daily_limit": 4, "title": "自动创建", "inputs": "{}", "enabled": "on"}
        response = self.client.post("/settings/automations/new/", data)
        self.assertEqual(response.status_code, 200, response.content.decode())
        auto = Automation.objects.get(name=data["name"])
        token = response.context["token"]
        result = self.client.post(f"/hooks/{auto.pk}/", HTTP_AUTHORIZATION="Bearer " + token,
                                  HTTP_IDEMPOTENCY_KEY="form-created")
        self.assertEqual(result.status_code, 200)
        task = Task.objects.get(pk=result.json()["task"])
        self.assertEqual(task.title, "自动创建")
        self.assertEqual(task.bindings["分析"]["id"], self.agent.pk)

    def test_comment_uses_selected_agent_template(self):
        task = engine.create_task(self.flow, "文档", "需要复核的内容", self.user.username)
        response = self.client.post(f"/tasks/{task.pk}/", {"op": "ask", "base": 1, "start": 0, "end": 4,
                                    "question": "核对事实", "workflow": self.flow.pk})
        self.assertEqual(response.status_code, 302)
        child = Task.objects.get(parent=task)
        self.assertEqual(child.workflow, self.flow)
        self.assertEqual(child.bindings["分析"]["skills"][0]["id"], self.skill.pk)

    def test_archived_skill_remains_on_existing_agent_edits(self):
        self.skill.archived = True
        self.skill.save()
        self.assertContains(self.client.get(f"/settings/agents/{self.agent.pk}/"), self.skill.name)
        response = self.client.post(f"/settings/agents/{self.agent.pk}/", {"name": self.agent.name, "project": "",
            "action": "review", "pool": "dev", "concurrency": 2, "version": 1, "enabled": "on", "shared": "on",
            "skills": [self.skill.pk], "stamp": stamp(self.agent)})
        self.assertEqual(response.status_code, 302, response.content.decode())
        self.assertEqual(self.agent.skills.get(), self.skill)


class AgentRunnerHTTPTests(LiveServerTestCase):
    def test_configured_agent_runs_real_child_process_with_pinned_skill(self):
        user, skill, agent, flow, machine = fixture()
        self.client.force_login(user)
        response = self.client.post("/", {"workflow": flow.pk, "title": "runner-config", "text": "验证配置"})
        self.assertEqual(response.status_code, 302)
        task = Task.objects.get(title="runner-config")
        script = "import json,sys; j=json.loads(sys.stdin.readline()); print(json.dumps({'instructions':j['agent']['instructions'],'skill':j['agent']['skills'][0]['content'],'model':j['settings']['model']}))"
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(runner.run_once(self.live_server_url, "test-token", {"review": [sys.executable, "-c", script]}, Path(temp) / "result.json"))
        task.refresh_from_db()
        self.assertEqual(task.status, "waiting")
        self.assertEqual(json.loads(task.attempt_set.get().output), {
            "instructions": agent.instructions, "skill": skill.content, "model": agent.model})
        self.assertContains(self.client.get("/inbox/"), "runner-config")
