"""Record what each CopyTrade has put into its investor's account.

Backfill for existing trades: the panel added `pnl` to user.roi and
`earning_pct` to user.percentage_roi when each trade was created, so those
are taken as the amounts already applied. The base balance is recovered as
pnl / earning_pct (left empty when earning_pct is 0; an edit then uses the
investor's balance at that time).
"""
from decimal import Decimal

from django.db import migrations, models


def backfill(apps, schema_editor):
    CopyTrade = apps.get_model("core", "CopyTrade")
    cent = Decimal("0.01")
    for t in CopyTrade.objects.all():
        t.applied_roi = t.pnl or Decimal("0")
        t.applied_pct = t.earning_pct or Decimal("0")
        if t.earning_pct:
            t.base_amount = (t.pnl * Decimal("100") / t.earning_pct).quantize(cent)
        t.save(update_fields=["applied_roi", "applied_pct", "base_amount"])


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0051_trader_portfolio_blur"),
    ]

    operations = [
        migrations.AddField(
            model_name="copytrade",
            name="base_amount",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=18, null=True),
        ),
        migrations.AddField(
            model_name="copytrade",
            name="applied_roi",
            field=models.DecimalField(decimal_places=2, default=0, max_digits=18),
        ),
        migrations.AddField(
            model_name="copytrade",
            name="applied_pct",
            field=models.DecimalField(decimal_places=2, default=0, max_digits=8),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
