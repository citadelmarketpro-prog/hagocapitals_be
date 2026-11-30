import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0052_copytrade_ledger"),
    ]

    operations = [
        migrations.AddField(
            model_name="trader",
            name="profit_share",
            field=models.PositiveSmallIntegerField(default=15, help_text="Percentage of profits shared with the trader, e.g. 15 means 15%.", validators=[django.core.validators.MaxValueValidator(100)]),
        ),
        migrations.AddField(
            model_name="trader",
            name="copy_value",
            field=models.DecimalField(decimal_places=2, default=0, help_text="Total capital currently being copied for this trader (AUM under copy), e.g. 15000000 for $15M.", max_digits=20),
        ),
    ]
