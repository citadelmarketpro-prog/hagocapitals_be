from decimal import Decimal

from django.db import migrations, models


def set_default_copy_value(apps, schema_editor):
    """Traders still on the old $0 default get the new $100,000 default."""
    Trader = apps.get_model("core", "Trader")
    Trader.objects.filter(copy_value=0).update(copy_value=Decimal("100000"))


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0053_trader_profit_share_copy_value"),
    ]

    operations = [
        migrations.AlterField(
            model_name="trader",
            name="copy_value",
            field=models.DecimalField(decimal_places=2, default=100000, help_text="Total capital currently being copied for this trader (AUM under copy), e.g. 15000000 for $15M.", max_digits=20),
        ),
        migrations.RunPython(set_default_copy_value, migrations.RunPython.noop),
    ]
