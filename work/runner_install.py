"""Downloadable standalone Runner, without model credentials or machine tokens."""
import io
import hashlib
import json
import zipfile
from pathlib import Path

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse


@login_required
def bundle(request):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in ("runner.py", "runner_manage.py", "cli_sessions.py", "trae_session.py", "pipeline_actions.py", "release_actions.py", "verified_run.py",
                     "actions.example.json", "pipeline.actions.example.json", "trae.actions.example.json"):
            archive.write(Path(settings.BASE_DIR) / name, "rsi-runner/" + name)
        archive.writestr("rsi-runner/README.txt", """RSI Runner — Python 3.10+ / Linux 或 macOS
1. 在控制面注册机器，取得一次性令牌。
2. 使用工程模板时，在此目录创建 actions.json。以下示例使用已登录的 Codex CLI：
   {"code": {"driver": "codex", "repo": "/srv/rsi/project", "sandbox": "workspace-write"}, "pipeline": {"driver": "pipeline"}}
   将 repo 改为本机 Git 仓库路径。在控制面把 Agent 动作设为 code，脚本动作设为 pipeline，两者选择本机器池。
3. 在此目录执行 bash install.sh，填写机器令牌及可达的控制面地址。
4. 执行 bash run.sh。回到机器池核对心跳和动作。
远端必须 HTTPS；127.0.0.1 仅用于本机。CLI 与登录由机器管理员配置。
systemd 可将 ExecStart 设为 /bin/bash /绝对路径/run.sh，WorkingDirectory 指向此目录。
停止 Runner 前先在控制面排空机器，等在途任务完成。
诊断：python3 runner_manage.py diagnose
自启动：python3 runner_manage.py install-service（当前登录用户）
Linux 注销后继续运行需管理员配置 loginctl enable-linger 用户名。
升级：先排空并停止服务，下载新包，再 python3 runner_manage.py upgrade --bundle 新包.zip。
升级后 systemctl --user restart infra-rsi-runner；macOS 用 launchctl kickstart -k gui/UID/local.infra-rsi.runner。
升级校验用于检测文件损坏，请仅使用可信控制面下载的安装包。
""")
        archive.writestr("rsi-runner/install.sh", '''#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
python3 -c 'import sys; assert sys.version_info >= (3,10), "Python 3.10+ required"'
test -f actions.json || { echo '请先准备 actions.json（参考 examples）'; exit 1; }
umask 077
read -r -p '控制面地址: ' control_url
read -r -s -p '机器令牌: ' machine_token
printf '\\n'
printf '%s' "$control_url" > control-url
printf '%s' "$machine_token" > machine-token
chmod 600 control-url machine-token
echo '安装完成，运行 bash run.sh'
''')
        archive.writestr("rsi-runner/run.sh", '''#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
export RSI_RUNNER_TOKEN="$(cat machine-token)"
exec python3 runner.py --url "$(cat control-url)" --actions actions.json --state .state
''')
        archive.writestr("rsi-runner/manifest.json", json.dumps({name.removeprefix("rsi-runner/"): hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()}))
    response = HttpResponse(stream.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = 'attachment; filename="rsi-runner.zip"'
    response["Cache-Control"] = "no-store"
    return response
