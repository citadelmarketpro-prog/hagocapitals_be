"""Keep an investor's profit in step with the admin-entered trades.

Every CopyTrade records what it has actually put into its investor's account
(``applied_roi`` -> user.roi, ``applied_pct`` -> user.percentage_roi). Adding,
editing or deleting a trade only ever moves the *difference* between what the
trade should contribute now and what it already contributed, so the result is
correct no matter how the balance or other trades changed in between.

Money moves as soon as a trade exists (open, closed or pending), same as the
panel has always done on add; only ``roi`` (profit) is touched, never balance.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F

CENT = Decimal("0.01")


def pnl_for(base, pct) -> Decimal:
    return ((base or Decimal("0")) * (pct or Decimal("0")) / Decimal("100")).quantize(CENT)


def _shift(user_id, roi_delta: Decimal, pct_delta: Decimal) -> None:
    """Add the deltas to the user's totals atomically (row lock + DB arithmetic)."""
    if not roi_delta and not pct_delta:
        return
    User = get_user_model()
    User.objects.select_for_update().filter(pk=user_id).first()  # lock the row
    User.objects.filter(pk=user_id).update(
        roi=F("roi") + roi_delta,
        percentage_roi=F("percentage_roi") + pct_delta,
    )


def settle(trade) -> Decimal:
    """Bring the user's totals in line with ``trade.pnl`` / ``trade.earning_pct``.

    Applies only the difference from what this trade already applied, records
    the new applied amounts, saves the trade and returns the profit change.
    Call inside ``transaction.atomic()``.
    """
    roi_delta = (trade.pnl or Decimal("0")) - (trade.applied_roi or Decimal("0"))
    pct_delta = (trade.earning_pct or Decimal("0")) - (trade.applied_pct or Decimal("0"))
    _shift(trade.user_id, roi_delta, pct_delta)
    trade.applied_roi = trade.pnl or Decimal("0")
    trade.applied_pct = trade.earning_pct or Decimal("0")
    trade.save()
    return roi_delta


def reverse_and_delete(trade) -> Decimal:
    """Remove exactly what this trade contributed, then delete it. Returns the profit change."""
    with transaction.atomic():
        roi_delta = -(trade.applied_roi or Decimal("0"))
        _shift(trade.user_id, roi_delta, -(trade.applied_pct or Decimal("0")))
        trade.delete()
    return roi_delta
