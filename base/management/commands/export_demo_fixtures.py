"""
Kept for existing scripts: rebuilds fixtures/basic_data.json and fixtures/demo_data.json, exactly like
`manage.py build_fixtures` (scratch databases; the configured database is not read).

    python manage.py export_demo_fixtures
"""
from base.management.commands.build_fixtures import Command as BuildFixtures


class Command(BuildFixtures):
    help = "Alias of build_fixtures: rebuild fixtures/basic_data.json and fixtures/demo_data.json."
