import secrets

from django.db import migrations, models


def backfill_account_ids(apps, schema_editor):
    """Give every existing user a unique random 10-digit account ID."""
    User = apps.get_model("core", "User")
    used = set(User.objects.exclude(account_id=None).values_list("account_id", flat=True))
    for user in User.objects.filter(account_id=None).only("pk"):
        while True:
            account_id = str(secrets.randbelow(9 * 10**9) + 10**9)
            if account_id not in used:
                break
        used.add(account_id)
        User.objects.filter(pk=user.pk).update(account_id=account_id)


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0054_trader_copy_value_default_100k"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="account_id",
            field=models.CharField(blank=True, editable=False, help_text="Auto-generated unique 10-digit account number.", max_length=10, null=True, unique=True),
        ),
        migrations.RunPython(backfill_account_ids, migrations.RunPython.noop),
    ]
