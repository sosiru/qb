import os
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from base.scheduler import should_start_scheduler
from ledger.models import AccountFieldType, BalanceLogEntry, RuleProfileCommand
from ledger.services import ensure_ledger_defaults


@override_settings(ENV="development", DEMO_DATA_ENABLED=True)
class DemoFixtureTests(TestCase):
    def test_fresh_import(self):
        call_command("load_demo_fixtures", stdout=StringIO())
        self.assertTrue(BalanceLogEntry.objects.filter(account_field_type__name="Current").exists())

    def test_import_after_ledger_bootstrap(self):
        ensure_ledger_defaults()
        current = AccountFieldType.objects.get(name="Current")
        commands = set(RuleProfileCommand.objects.values_list("pk", flat=True))
        call_command("load_demo_fixtures", stdout=StringIO())
        self.assertEqual(AccountFieldType.objects.get(name="Current").pk, current.pk)
        self.assertTrue(BalanceLogEntry.objects.filter(account_field_type=current).exists())
        self.assertTrue(commands.issubset(RuleProfileCommand.objects.values_list("pk", flat=True)))
        with self.assertRaisesMessage(CommandError, "already has users"):
            call_command("load_demo_fixtures", stdout=StringIO())

    @override_settings(BACKGROUND_COMMANDS_ENABLED=True)
    @patch.dict(os.environ, QUICKBILLS_BACKGROUND_COMMANDS_ENABLED="1", QUICKBILLS_FORCE_BACKGROUND_COMMANDS="1")
    def test_import_does_not_start_background_payments(self):
        with patch("sys.argv", ["manage.py", "load_demo_fixtures"]):
            self.assertFalse(should_start_scheduler())
