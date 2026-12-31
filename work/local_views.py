from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required as staff_member_required
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET
import subprocess

from . import local_agents as local


class ConnectForm(forms.Form):
    provider = forms.ChoiceField(label="选择 CLI", choices=[(key, value[0]) for key, value in local.PROVIDERS.items()])
    name = forms.CharField(label="Agent 名称", max_length=120, required=False,
                          widget=forms.TextInput(attrs={"placeholder": "留空使用本机 CLI 名称"}))
    project = forms.ModelChoiceField(label="所属项目", queryset=Group.objects.none(), required=False)

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        groups = Group.objects.all() if user.is_superuser else user.groups.all()
        self.fields["project"].queryset = groups
        if groups.exists():
            self.fields["project"].required = True
            self.fields["project"].empty_label = None
            self.fields["project"].initial = groups.first()
        else:
            self.fields["project"].empty_label = "默认项目"


def details(user):
    result = []
    for provider, (label, _) in local.PROVIDERS.items():
        conn = local.connection_for(user, provider)
        row = {"provider": provider, "label": label, "connection": conn,
               "found": bool(local.executable(provider))}
        if conn:
            online = conn.machine.last_seen and timezone.now() - conn.machine.last_seen < timedelta(seconds=90)
            row.update(transport="已暂停" if conn.machine.draining else "已停用" if not conn.machine.enabled
                       else "在线" if online else "离线 / 正在连接",
                       probe=local.probe_status(conn), login=local.login_info(conn))
        result.append(row)
    return result


@staff_member_required
def onboarding(request):
    allowed = local.permitted(request.user)
    form = ConnectForm(request.POST if request.method == "POST" and request.POST.get("op") == "connect" else None,
                       user=request.user)
    error = ""
    if request.method == "POST":
        if not allowed:
            return HttpResponseForbidden("此账号未获准管理控制面所在电脑的 CLI")
        try:
            provider = request.POST.get("provider", "")
            if provider not in local.PROVIDERS:
                raise ValidationError("请选择支持的 CLI")
            op = request.POST.get("op")
            if op == "connect":
                if not form.is_valid():
                    raise ValidationError("请检查接管配置")
                conn = local.connect(request.user, provider, form.cleaned_data["name"], form.cleaned_data["project"])
                local.start(conn)
                local.check_login(conn)
                local.verify(conn)
                messages.success(request, "已接管，正在进行模型验证。结果会出现在下方。")
            else:
                conn = local.connection_for(request.user, provider)
                if not conn:
                    raise ValidationError("请先连接此 CLI")
                if op == "pause":
                    conn.machine.draining = True
                    conn.machine.save(update_fields=["draining"])
                    messages.success(request, "已暂停领取新任务；正在执行的任务会继续完成。")
                elif op == "start":
                    local.start(conn)
                    messages.success(request, "已恢复接管。")
                elif op == "check":
                    local.check_login(conn)
                    messages.success(request, "已检查 CLI 登录状态。模型是否可用请查看验证结果。")
                elif op == "verify":
                    local.verify(conn)
                    messages.success(request, "验证已排队，可打开验证对话查看进展。")
                elif op == "login":
                    local.begin_login(conn)
                    messages.success(request, "已启动官方登录。请在官方页面完成授权，再点击检查登录。")
                elif op == "code":
                    local.submit_code(conn, request.POST.get("code", "").strip())
                    messages.success(request, "授权码已交给本机 CLI，请稍后检查登录。")
                else:
                    raise ValidationError("未知操作")
            return redirect("local_agents")
        except ValidationError as exc:
            error = "；".join(exc.messages)
        except (OSError, subprocess.SubprocessError):
            error = "本机 CLI 操作未完成，请重新检测或检查管理员配置。"
    response = render(request, "local_agents.html", {"kind": "agents", "allowed": allowed, "form": form,
        "error": error, "providers": details(request.user) if allowed else []}, status=400 if error else 200)
    response["Cache-Control"] = "no-store"
    # same-origin keeps the Origin header on same-origin form POSTs; no-referrer
    # makes browsers send "Origin: null", which Django CSRF rejects.
    response["Referrer-Policy"] = "same-origin"
    return response


@staff_member_required
@require_GET
def status(request):
    if not local.permitted(request.user):
        return HttpResponseForbidden("此账号未获准管理本机 CLI")
    result = []
    for row in details(request.user):
        conn = row["connection"]
        if conn:
            result.append({"provider": row["provider"], "transport": row["transport"],
                "probe": row["probe"], "probe_id": conn.probe_id, "login": row["login"],
                "login_status": conn.login_status})
    response = JsonResponse({"connections": result})
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "same-origin"
    return response
