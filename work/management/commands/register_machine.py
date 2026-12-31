import hashlib
import secrets

from django.core.management.base import BaseCommand, CommandError

from work.models import Machine


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("name")
        parser.add_argument("pool")

    def handle(self, name, pool, **options):
        token = secrets.token_urlsafe(32)
        _, created = Machine.objects.get_or_create(name=name, defaults={
            "pool": pool, "token_hash": hashlib.sha256(token.encode()).hexdigest()})
        if not created:
            raise CommandError("机器名称已注册")
        self.stdout.write(token)
