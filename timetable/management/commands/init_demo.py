import os

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = 'Initialize a fresh public classroom demo once.'

    def handle(self, *args, **options):
        password = os.environ.get('DEMO_ADMIN_PASSWORD', '')
        if len(password) < 12:
            raise CommandError('Set DEMO_ADMIN_PASSWORD to at least 12 characters.')
        users = get_user_model().objects
        if users.filter(username='demo').exists():
            return
        if users.filter(username='admin').exists():
            raise CommandError('Admin already exists; initialize only an empty demo database.')
        with transaction.atomic():
            call_command('seed_demo')
            admin = users.get(username='admin')
            admin.set_password(password)
            admin.save(update_fields=['password'])
