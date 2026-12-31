import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, LiveServerTestCase, TestCase, override_settings
from django.utils import timezone

import local_login
from . import local_agents as local
from .models import Agent, LocalConnection, Machine, Workflow


class LocalAgentHTTPTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.user = get_user_model().objects.create_user("operator", is_staff=True)
        self.group = Group.objects.create(name="our-project")
        self.user.groups.add(self.group)
        self.client.force_login(self.user)
        self.settings_override = override_settings(LOCAL_OPERATORS={"operator"}, BASE_DIR=self.base)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.discovery = patch.object(local, "executable", return_value="/fake/traecli")
        self.discovery.start()
        self.addCleanup(self.discovery.stop)
        self.run = patch.object(local.subprocess, "run", return_value=subprocess.CompletedProcess([], 0,
            "Run TRAE CLI non-interactively", ""))
        self.run.start()
        self.addCleanup(self.run.stop)

    def connect(self):
        with patch.object(local, "start"):
            result = self.client.post("/agents/connect/", {"op": "connect", "provider": "trae", "name": "我的 Agent",
                                                      "project": self.group.pk})
        self.assertEqual(result.status_code, 302)
        return LocalConnection.objects.get(owner=self.user)

    def test_connect_private_agent_workflow_and_probe_then_pause_resume(self):
        conn = self.connect()
        self.assertFalse(conn.agent.shared)
        self.assertEqual(conn.agent.name, "我的 Agent")
        self.assertEqual(conn.machine.project, self.group)
        self.assertEqual(conn.probe.requested_by, self.user)
        self.assertEqual(conn.probe.status, "queued")
        self.assertEqual((local.state(conn) / "token").stat().st_mode & 0o777, 0o600)
        result = self.client.get("/agents/connect/")
        self.assertContains(result, "我的 Agent")
        self.assertContains(result, "接管并验证")
        self.assertNotContains(result, (local.state(conn) / "token").read_text())
        self.client.post("/agents/connect/", {"op": "pause", "provider": "trae"})
        conn.machine.refresh_from_db()
        self.assertTrue(conn.machine.draining)
        self.assertEqual(self.client.post("/agents/connect/", {"op": "verify", "provider": "trae"}).status_code, 400)
        with patch.object(local, "start") as start:
            self.assertEqual(self.client.post("/agents/connect/", {"op": "start", "provider": "trae"}).status_code, 302)
            start.assert_called_once()

    def test_connect_and_verify_are_idempotent_while_pending(self):
        conn = self.connect()
        first_probe = conn.probe_id
        self.connect()
        self.client.post("/agents/connect/", {"op": "verify", "provider": "trae"})
        conn.refresh_from_db()
        self.assertEqual(conn.probe_id, first_probe)
        self.assertEqual(Agent.objects.count(), 1)
        self.assertEqual(Machine.objects.count(), 1)
        self.assertEqual(Workflow.objects.count(), 1)

    def test_membership_block_distinguished_from_runner_and_login(self):
        conn = self.connect()
        conn.machine.last_seen = timezone.now()
        conn.machine.save()
        task = conn.probe
        task.status = "failed"
        task.save()
        attempt = task.attempt_set.get()
        attempt.exit_code = 1
        attempt.output = "会员可使用 CLI 功能，请升级权益"
        attempt.save()
        data = self.client.get("/agents/connect/status/").json()["connections"][0]
        self.assertEqual(data["transport"], "在线")
        self.assertEqual(data["login_status"], "已登录")
        self.assertEqual(data["probe"][0], "账号权益不足")

    def test_non_operator_cannot_detect_or_control_host_even_as_staff(self):
        other = get_user_model().objects.create_user("staff", is_staff=True)
        self.client.force_login(other)
        self.assertContains(self.client.get("/agents/connect/"), "尚未开通本机接管")
        for op in ("connect", "check", "login", "pause", "start", "verify", "code"):
            self.assertEqual(self.client.post("/agents/connect/", {"op": op, "provider": "trae"}).status_code, 403)
        self.assertEqual(self.client.get("/agents/connect/status/").status_code, 403)
        self.assertFalse(LocalConnection.objects.exists())

    def test_other_operator_cannot_manage_another_owners_connection(self):
        self.connect()
        other = get_user_model().objects.create_user("other", is_staff=True)
        self.client.force_login(other)
        with override_settings(LOCAL_OPERATORS={"operator", "other"}):
            self.assertEqual(self.client.get("/agents/connect/status/").json(), {"connections": []})
            self.assertEqual(self.client.post("/agents/connect/", {"op": "pause", "provider": "trae"}).status_code, 400)

    def test_project_and_provider_validation_and_csrf(self):
        stranger = Group.objects.create(name="other-project")
        for values in ({"provider": "../../bin/sh", "project": self.group.pk},
                       {"provider": "trae", "project": stranger.pk}):
            self.assertEqual(self.client.post("/agents/connect/", {"op": "connect", **values}).status_code, 400)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(csrf.post("/agents/connect/", {"op": "connect", "provider": "trae"}).status_code, 403)
        self.assertFalse(LocalConnection.objects.exists())

    def test_adopts_existing_trae_without_overwriting_settings_or_token(self):
        token = "existing-private-token"
        machine = Machine.objects.create(name="本机 TRAE Runner", pool="local-trae", creator=self.user,
            project=self.group, token_hash=hashlib.sha256(token.encode()).hexdigest())
        agent = Agent.objects.create(name="Existing", pool=machine.pool, action="trae", creator=self.user,
                                    project=self.group, model="keep-model", shared=False)
        flow = Workflow.objects.create(name="本机 TRAE 对话 · operator", creator=self.user, project=self.group,
            version=1, definition={"start": "reply", "nodes": {"reply": {"kind": "agent", "agent": agent.pk,
                         "success": "done", "failure": "failed"}}})
        local.private_write(self.base / ".runner/local-trae/token", token)
        conn = self.connect()
        self.assertEqual(conn.machine_id, machine.pk)
        self.assertEqual(conn.agent_id, agent.pk)
        self.assertEqual(conn.workflow_id, flow.pk)
        self.assertEqual(conn.agent.model, "keep-model")
        self.assertEqual((local.state(conn) / "token").read_text(), token)

    def test_rotated_token_prevents_start_and_no_secret_in_response(self):
        conn = self.connect()
        conn.machine.token_hash = hashlib.sha256(b"different").hexdigest()
        conn.machine.save()
        result = self.client.post("/agents/connect/", {"op": "start", "provider": "trae"})
        self.assertContains(result, "令牌与注册信息不一致", status_code=400)

    def test_login_status_does_not_disclose_cli_output_or_authorization_code(self):
        self.connect()
        with patch.object(local.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "PRIVATE-CREDENTIAL", "")):
            self.client.post("/agents/connect/", {"op": "check", "provider": "trae"})
        self.assertNotContains(self.client.get("/agents/connect/"), "PRIVATE-CREDENTIAL")
        with patch.object(local, "submit_code") as submit:
            result = self.client.post("/agents/connect/", {"op": "code", "provider": "trae", "code": "PRIVATE-CODE"})
            self.assertEqual(result.status_code, 302)
            self.assertEqual(submit.call_args.args[1], "PRIVATE-CODE")
        self.assertNotContains(self.client.get("/agents/connect/"), "PRIVATE-CODE")

    def test_missing_cli_does_not_create_connection(self):
        with patch.object(local, "executable", return_value=""):
            self.assertContains(self.client.post("/agents/connect/", {"op": "connect", "provider": "trae",
                "project": self.group.pk}), "未发现此 CLI", status_code=400)
        self.assertFalse(LocalConnection.objects.exists())

    def test_official_auth_urls_are_strictly_allowlisted(self):
        self.assertEqual(local_login.official_url("https://evil.example/?next=https://www.trae.cn", "trae"), "")
        self.assertEqual(local_login.official_url("https://www.trae.cn.evil.example/login", "trae"), "")
        self.assertEqual(local_login.official_url("https://user@www.trae.cn/login", "trae"), "")
        self.assertEqual(local_login.official_url("Open https://www.trae.cn/auth?state=one", "trae"),
                         "https://www.trae.cn/auth?state=one")

    def test_official_login_worker_accepts_code_and_deduplicates_launch(self):
        conn = self.connect()
        (self.base / "local_login.py").symlink_to(Path(local_login.__file__))
        cli = self.base / "login-cli"
        cli.write_text(f"#!{sys.executable}\n" + '''import sys
assert sys.argv[1:] == ['login', '--personal']
print('Open https://www.trae.cn/auth?state=login-test', flush=True)
assert sys.stdin.readline().strip() == 'one-time-code'
''')
        cli.chmod(0o700)
        children = []
        popen = subprocess.Popen
        def capture(*args, **kwargs):
            proc = popen(*args, **kwargs)
            children.append(proc)
            return proc
        try:
            with patch.object(local, "executable", return_value=str(cli)), patch.object(local.subprocess, "Popen", side_effect=capture):
                local.begin_login(conn)
                local.begin_login(conn)
                self.assertEqual(len(children), 1)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not local.login_info(conn).get("url"):
                    time.sleep(.05)
                self.assertEqual(local.login_info(conn)["url"], "https://www.trae.cn/auth?state=login-test")
                local.submit_code(conn, "one-time-code")
                children[0].wait(timeout=5)
                self.assertEqual(local.login_info(conn)["phase"], "complete")
                self.assertFalse((local.state(conn) / "login-input").exists())
                self.assertNotIn("one-time-code", (local.state(conn) / "login.log").read_text())
        finally:
            for proc in children:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=5)


class LocalConnectionRunnerTests(LiveServerTestCase):
    def test_page_connect_starts_one_real_runner_and_receives_model_probe(self):
        user = get_user_model().objects.create_user("operator", is_staff=True)
        self.client.force_login(user)
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / "runner.py").symlink_to(Path(__file__).resolve().parents[1] / "runner.py")
            fake = base / "traecli"
            fake.write_text(f"#!{sys.executable}\n" + '''
import json,sys
if '--help' in sys.argv:
 print('Run TRAE CLI non-interactively')
elif '--version' in sys.argv:
 print('traecli 2 test')
elif 'login' in sys.argv:
 print('Logged in')
else:
 json.load(sys.stdin)
 for event in [{'type':'thread.started','thread_id':'local-test'},
  {'type':'item.completed','item':{'type':'agent_message','text':'RSI_AGENT_OK'}}, {'type':'turn.completed'}]:
  print(json.dumps(event), flush=True)
''')
            fake.chmod(0o700)
            children = []
            popen = subprocess.Popen
            def capture(*args, **kwargs):
                proc = popen(*args, **kwargs)
                if str(base / "runner.py") in args[0]:
                    children.append(proc)
                return proc
            try:
                with override_settings(BASE_DIR=base, LOCAL_OPERATORS={"operator"}, LOCAL_RUNNER_URL=self.live_server_url), \
                     patch.object(local, "executable", return_value=str(fake)), patch.object(local.subprocess, "Popen", side_effect=capture):
                    result = self.client.post("/agents/connect/", {"op": "connect", "provider": "trae"})
                    self.assertEqual(result.status_code, 302, result.content)
                    conn = LocalConnection.objects.get()
                    self.client.post("/agents/connect/", {"op": "start", "provider": "trae"})
                    self.assertEqual(len(children), 1)
                    deadline = time.monotonic() + 12
                    while time.monotonic() < deadline:
                        conn.probe.refresh_from_db()
                        if conn.probe.status not in ("queued", "running"):
                            break
                        time.sleep(.1)
                    self.assertEqual(conn.probe.status, "done", conn.probe.attempt_set.get().output)
                    status = self.client.get("/agents/connect/status/").json()["connections"][0]
                    self.assertEqual(status["probe"][0], "验证通过")
                    self.assertEqual(status["transport"], "在线")
            finally:
                for proc in children:
                    proc.terminate()
                    proc.wait(timeout=5)
