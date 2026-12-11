from django.core.management import call_command
from django.db import migrations


def create_contact_rate_limit_cache_table(apps, schema_editor):
    call_command(
        "createcachetable",
        "contact_rate_limit_cache",
        database=schema_editor.connection.alias,
        verbosity=0,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("store", "0014_alter_order_payment_status"),
    ]

    operations = [
        migrations.RunPython(
            create_contact_rate_limit_cache_table,
            migrations.RunPython.noop,
        ),
    ]
