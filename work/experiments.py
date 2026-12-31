"""Frozen paired comparisons, with an optimistic generation fence at promotion."""
import math
from statistics import median

from django.core.exceptions import ValidationError
from django.db import transaction

from .models import Baseline, Experiment


def require(value, message):
    if not value:
        raise ValidationError(message)


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate(plan):
    for field in ("scope", "baseline", "candidate"):
        require(isinstance(plan.get(field), str) and 0 < len(plan[field]) <= 120, field)
    require(plan["baseline"] != plan["candidate"], "候选与基线相同")
    policy = plan.get("policy")
    require(isinstance(policy, dict), "缺少 policy")
    groups = policy.get("groups")
    require(isinstance(groups, list) and 2 <= len(groups) <= 64 and
            all(isinstance(g, str) and g for g in groups) and len(set(groups)) == len(groups),
            "至少两个独立样本组")
    require(policy.get("holdout") in groups, "指定独立保留组 holdout")
    require(type(policy.get("samples")) is int and 1 <= policy["samples"] <= 1000, "样本数无效")
    require(policy.get("direction") in ("lower", "higher") and number(policy.get("gain"))
            and policy["gain"] >= 0, "指定指标方向和最低改善比例")


def start(task, plan):
    validate(plan)
    scope, _ = Baseline.objects.get_or_create(scope=f"{task.project_id or 0}:{plan['scope']}",
                                               defaults={"version": plan["baseline"]})
    require(scope.version == plan["baseline"], "基线已变化")
    Experiment.objects.create(task=task, scope=scope, generation=scope.generation,
                              baseline=scope.version, candidate=plan["candidate"], policy=plan["policy"])


def evaluate(experiment, report, job):
    require(isinstance(report, dict) and report.get("baseline") == experiment.baseline and
            report.get("candidate") == experiment.candidate, "评估版本不匹配")
    policy = experiment.policy
    groups = report.get("groups")
    require(isinstance(groups, dict) and set(groups) == set(policy["groups"]), "样本分组不匹配")
    gains = {}
    passed = True
    for name, pairs in groups.items():
        require(isinstance(pairs, list) and len(pairs) >= policy["samples"], "样本不足")
        deltas = []
        for row in pairs:
            require(isinstance(row, dict) and number(row.get("before")) and row["before"] > 0
                    and number(row.get("after")) and type(row.get("checks_ok")) is bool, "样本格式错误")
            change = (row["after"] - row["before"]) / row["before"]
            deltas.append(change if policy["direction"] == "higher" else -change)
            passed = passed and row["checks_ok"]
        gains[name] = median(deltas)
        passed = passed and gains[name] >= policy["gain"]
    experiment.verdict = "passed" if passed else "failed"
    experiment.evidence = {"attempt": job.pk, "report": report, "median_gains": gains}
    experiment.save(update_fields=["evidence", "verdict"])
    return passed


@transaction.atomic
def promote(task):
    experiment = Experiment.objects.get(task=task)
    if experiment.promoted:
        return
    require(task.status == "done" and experiment.verdict == "passed", "须完成流程并通过评估")
    changed = Baseline.objects.filter(pk=experiment.scope_id, generation=experiment.generation,
                                      version=experiment.baseline).update(
        version=experiment.candidate, generation=experiment.generation + 1)
    require(changed, "其他候选已晋升；请使用新基线重新评估")
    experiment.promoted = True
    experiment.save(update_fields=["promoted"])
