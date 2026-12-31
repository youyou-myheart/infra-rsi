"""Use SQLite online backup; never copy a live WAL database with ordinary cp."""
import hashlib
import json
import os
import sqlite3
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Create an integrity-checked SQLite backup, or restore to a NEW database path"

    def add_arguments(self, parser):
        parser.add_argument("destination", type=Path)
        parser.add_argument("--restore-from", type=Path)

    def handle(self, destination, restore_from=None, **options):
        source = (restore_from or Path(settings.DATABASES["default"]["NAME"])).resolve()
        if not source.is_file():
            raise CommandError("源数据库不存在")
        if destination.exists():
            raise CommandError("目标已存在；恢复必须使用新路径")
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as src, sqlite3.connect(destination) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise CommandError("数据库完整性检查失败")
            digest = hashlib.sha256(destination.read_bytes()).hexdigest()
            self.stdout.write(json.dumps({"path": str(destination), "sha256": digest, "integrity": "ok"}))
        except Exception:
            destination.unlink(missing_ok=True)
            raise
