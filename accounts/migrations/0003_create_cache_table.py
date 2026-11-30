"""
Create the database cache table (settings.CACHES), which holds the login rate
limit's counters so every server process shares them.

Django normally needs a separate `manage.py createcachetable` for this. Doing it
in a migration means `migrate` alone prepares a fresh database, which is all
the evaluation and hosting steps run. createcachetable skips a table that
already exists, so running it again is harmless.
"""

from django.core.management import call_command
from django.db import migrations


def create_cache_table(apps, schema_editor):
    call_command("createcachetable", database=schema_editor.connection.alias, verbosity=0)


def drop_cache_table(apps, schema_editor):
    table = schema_editor.connection.ops.quote_name("django_cache")
    schema_editor.execute(f"DROP TABLE IF EXISTS {table}")


class Migration(migrations.Migration):
    dependencies = [("accounts", "0002_username_case_insensitive_unique")]

    operations = [migrations.RunPython(create_cache_table, drop_cache_table)]
