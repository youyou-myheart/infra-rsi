import hashlib
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
from urllib.error import URLError

from django.contrib.auth import get_user_model
from django.test import LiveServerTestCase, TestCase

import runner
import verified_run
from release_actions import git
from . import engine
from .models import Agent, Machine, Workflow


class AccessRecoveryTests(TestCase):
    def test_runner_classifies_only_clean_auth_failures_and_probes_before_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            tree = state / "workspaces" / "task-1"
            tree.mkdir(parents=True)
            git(tree, "init", "-q")
            git(tree, "-c","user.name=Test","-c","user.email=test@localhost","commit","--allow-empty","-qm","base")
            spec = {"driver":"trae"}
            job = {"workspace":"task-1","settings":{},"id":1}
            with patch("cli_sessions.run",return_value=(1,"会员可使用 CLI")):
                self.assertEqual(runner.execute(spec,job,state,None)[0],77)
                (tree/"change").write_text("pending")
                self.assertEqual(runner.execute(spec,job,state,None)[0],125)
            (tree/"change").unlink()
            with patch("cli_sessions.run",side_effect=[(0,"RSI_AGENT_OK"),(0,"edited")]) as run:
                self.assertEqual(runner.execute(spec,{**job,"verify_access":True},state,None),(0,"edited"))
                self.assertNotEqual(run.call_args_list[0].args[2],tree)
                self.assertEqual(run.call_args_list[1].args[2],tree.resolve())

    def test_same_report_can_roll_back_or_promote(self):
        report = {"head_ok": True, "no_store": False}
        self.assertTrue(verified_run.passes(report,verified_run.conditions("head_ok == true")))
        self.assertFalse(verified_run.passes(report,verified_run.conditions("head_ok == true\nno_store == true")))
        with self.assertRaises(ValueError):
            verified_run.passes(report,verified_run.conditions("latency <= 3"))

    def test_continue_rechecks_same_machine_and_cycle(self):
        user = get_user_model().objects.create_user("owner")
        self.client.force_login(user)
        agent = Agent.objects.create(name="agent", creator=user, action="code", pool="dev")
        flow = Workflow.objects.create(name="run", version=1, creator=user, definition={"start":"edit","nodes":{
            "edit":{"kind":"agent", "agent":agent.pk, "success":"done","failure":"failed"}}})
        task = engine.create_task(flow, "trial", "test", "owner")
        machine = Machine.objects.create(name="m",pool="dev",token_hash="token",capabilities={"code":{"access_probe":True}})
        original = engine.claim(machine, ["code"])
        engine.finish(machine, original.pk, 77, "RSI_ACCESS: 账号权益不足")
        page = f"/tasks/{task.pk}/"
        self.assertContains(self.client.get(page), "验证并继续")
        data = {"op":"verify_access","attempt":original.pk}
        self.assertEqual(self.client.post(page,data).status_code,302)
        self.assertEqual(self.client.post(page,data).status_code,400)
        retry = engine.claim(machine, ["code"])
        self.assertTrue(retry.config["verify_access"])
        self.assertEqual((retry.node,retry.cycle,retry.target),("edit",1,"m"))
        engine.finish(machine,retry.pk,0,"ok")
        task.refresh_from_db()
        self.assertEqual(task.status,"done")


class VerifiedWorkflowTests(LiveServerTestCase):
    def test_two_cycles_pin_deploy_test_and_merge_and_reject_drift(self):
        user = get_user_model().objects.create_user("builder")
        self.client.force_login(user)
        agent = Agent.objects.create(name="builder", creator=user, pool="dev", action="code")
        self.assertContains(self.client.get("/templates/engineering/?preset=self"), "head_ok == true")
        data = dict(name="verified",agent=agent.pk,action="pipeline",pool="dev",max_cycles=3,goal="two steps",
                    fixed="on",baseline="HEAD",repository="source",accept="level >= 1",stop="level >= 2",
                    cases="""printf '{"level":%s}\n' "$(cat value)" """)
        response = self.client.post("/templates/engineering/",data)
        self.assertEqual(response.status_code,302,response.content.decode())
        flow = Workflow.objects.get(name="verified")
        flow.published=True
        flow.save()
        Machine.objects.create(name="runner",pool="dev",token_hash=hashlib.sha256(b"token").hexdigest())
        task = engine.create_task(flow,"run","","builder")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root/"source"
            source.mkdir()
            git(source,"init","-q")
            (source/"value").write_text("0")
            git(source,"add","value")
            git(source,"-c","user.name=Test","-c","user.email=test@localhost","commit","-qm","base")
            fixture = root/"edit.py"
            fixture.write_text('import json,sys,pathlib\nj=json.load(sys.stdin)\nif j["node"]=="代码修改": pathlib.Path("value").write_text(str(j["cycle"]))\nelse: pathlib.Path("review.cache").write_text("temporary")\nprint(json.dumps({"decision":"success"}))')
            actions = {"code":{"driver":"command","argv":[sys.executable,str(fixture)],"repo":str(source)},
                       "pipeline":{"driver":"pipeline"}}
            post = runner.post
            lost_response = False
            for _ in range(22):
                task.refresh_from_db()
                if task.node == "代码合入" and not lost_response:
                    def lose_ack(url, token, operation, data):
                        result = post(url, token, operation, data)
                        if operation == "finish":
                            raise URLError("connection lost after server committed")
                        return result
                    with patch.object(runner,"post",side_effect=lose_ack), self.assertRaises(URLError):
                        runner.run_once(self.live_server_url,"token",actions,root/"result.json")
                    with patch.object(runner,"execute",side_effect=AssertionError("merge replayed")):
                        runner.run_once(self.live_server_url,"token",actions,root/"result.json")
                    lost_response = True
                elif not runner.run_once(self.live_server_url,"token",actions,root/"result.json"):
                    break
            self.assertTrue(lost_response)
            task.refresh_from_db()
            self.assertEqual((task.status,task.cycles),("done",2),list(task.attempt_set.values_list("node","output")))
            store = root/"releases"/f"task-{task.pk}"
            tree = root/"workspaces"/f"task-{task.pk}"
            first, second = [json.loads((store/f"cycle-{n}.json").read_text()) for n in (1,2)]
            self.assertEqual(first["merged"],second["baseline"])
            self.assertEqual(second["tested"],second["merged"])
            self.assertEqual(second["deployed"],second["merged"])
            self.assertEqual(second["report"],{"level":2})
            self.assertEqual((source/"value").read_text(),"0")
            job={"task":task.pk,"cycle":2,"settings":{"release_step":"merge"},"release":flow.definition["release"]}
            self.assertEqual(verified_run.run(store,job,tree)["merged"],second["merged"])
            (tree/"value").write_text("untested")
            with self.assertRaisesRegex(ValueError,"候选不一致"):
                verified_run.run(store,job,tree)
            git(tree,"restore","value")
            git(store/"repository.git","update-ref",f"refs/heads/rsi/task-{task.pk}",first["merged"])
            with self.assertRaisesRegex(ValueError,"分支不匹配"):
                verified_run.run(store,job,tree)
