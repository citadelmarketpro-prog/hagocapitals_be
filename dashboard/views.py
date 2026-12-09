import json
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.core.paginator import Paginator
from django.db.models import Q, Sum, Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST

from core.models import (
    AdminWallet, Card, CopyRelationship, CopyTrade, Notification,
    SavedPaymentMethod, Signal, Trader, Transaction, UserAdminWallet, WalletConnection,
    TraderPortfolio, UserTraderPortfolioMirror,
)
from core.email_service import (
    send_custom_email_batch, send_kyc_approved_email, send_user_deposit_approved_email,
    render_custom_email_preview,
)
from core.fmp_client import search_symbols
from .decorators import superuser_required
from .models import EmailCampaign, EmailCampaignRecipient
from .trader_seed import seed_trader_demo_data
from .trade_ledger import pnl_for, reverse_and_delete, settle
from django.db import transaction as db_transaction
from .forms import (
    AddTradeForm, AdminWalletForm, AdjustFundsForm, CardEditForm, CustomEmailForm,
    UserAdminWalletForm, AdminCreateDepositForm, TraderPortfolioForm,
    EditCopyTradeForm, NotificationForm, RejectKycForm, RejectTransactionForm, ApproveTransactionForm, SetUserPasswordForm,
    SignalForm, TraderForm, TransactionEditForm, WalletConnectionForm,
    UserCreateForm, UserEditForm,
    ASSET_MAP, ASSET_ICON_MAP,
)

User = get_user_model()

# ── Auth ──────────────────────────────────────────────────────────────────────

@ensure_csrf_cookie
def panel_login(request):
    if request.user.is_authenticated and request.user.is_superuser:
        return redirect("panel:dashboard")
    error = None
    if request.method == "POST":
        user = authenticate(request, username=request.POST.get("email","").strip(), password=request.POST.get("password",""))
        if user and user.is_superuser:
            login(request, user)
            return redirect(request.GET.get("next", "panel:dashboard"))
        error = "Invalid credentials or insufficient privileges."
    return render(request, "panel/auth/login.html", {"error": error})


def panel_logout(request):
    logout(request)
    return redirect("panel:login")

# ── Dashboard ─────────────────────────────────────────────────────────────────

@superuser_required
def dashboard_home(request):
    return render(request, "panel/dashboard.html", {
        "total_users":           User.objects.count(),
        "kyc_pending":           User.objects.filter(kyc_status__in=["submitted","under_review"]).count(),
        "kyc_approved":          User.objects.filter(kyc_status="approved").count(),
        "total_traders":         Trader.objects.count(),
        "total_copies":          CopyRelationship.objects.count(),
        "pending_tx":            Transaction.objects.filter(status="pending").count(),
        "completed_deposits":    Transaction.objects.filter(tx_type="deposit",    status="completed").aggregate(s=Sum("amount_usd"))["s"] or 0,
        "completed_withdrawals": Transaction.objects.filter(tx_type="withdrawal", status="completed").aggregate(s=Sum("amount_usd"))["s"] or 0,
        "total_balance":         User.objects.aggregate(s=Sum("balance"))["s"] or 0,
        "total_profit":          User.objects.aggregate(s=Sum("roi"))["s"] or 0,
        "recent_tx":             Transaction.objects.select_related("user").order_by("-created_at")[:8],
        "recent_users":          User.objects.order_by("-date_joined")[:8],
    })

# ── Users ─────────────────────────────────────────────────────────────────────

@superuser_required
def user_list(request):
    qs = User.objects.order_by("-date_joined")
    q  = request.GET.get("q","").strip()
    kf = request.GET.get("kyc","")
    if q:  qs = qs.filter(Q(email__icontains=q)|Q(account_id__icontains=q)|Q(first_name__icontains=q)|Q(last_name__icontains=q))
    if kf: qs = qs.filter(kyc_status=kf)
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(request, "panel/users/list.html", {"page_obj": page, "q": q, "kyc_filter": kf, "kyc_choices": User.KYC_STATUS_CHOICES})


@superuser_required
def user_create(request):
    form = UserCreateForm(request.POST or None)
    if form.is_valid():
        user = form.save()
        messages.success(request, f"User {user.email} created.")
        return redirect("panel:user_detail", pk=user.pk)
    return render(request, "panel/users/create.html", {"form": form})


@superuser_required
def user_detail(request, pk):
    obj = get_object_or_404(User, pk=pk)
    return render(request, "panel/users/detail.html", _user_detail_context(obj))


def _user_detail_context(obj):
    return {
        "obj": obj,
        "transactions": Transaction.objects.filter(user=obj).order_by("-created_at")[:10],
        "copies": CopyRelationship.objects.filter(copier=obj).select_related("trader"),
        "payment_methods": SavedPaymentMethod.objects.filter(user=obj).select_related("wallet"),
        "wallet_connections": WalletConnection.objects.filter(user=obj),
    }


def _humanize_seconds(seconds):
    seconds = int(seconds)
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size and seconds % size == 0:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''}"
    return f"{seconds} seconds"


@superuser_required
@require_POST
def user_generate_reset_link(request, pk):
    """Quick Actions → Generate Reset Link. Support fallback for when the
    automated reset email bounces or is throttled: builds the exact same link
    the password-reset email sends (same token generator, same expiry, same
    /reset-password page), just without sending it, so an admin can hand it
    to the user directly."""
    from django.conf import settings
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    obj = get_object_or_404(User, pk=pk)
    uid = urlsafe_base64_encode(force_bytes(obj.pk))
    token = default_token_generator.make_token(obj)
    ctx = _user_detail_context(obj)
    ctx["generated_reset_link"] = f"{settings.FRONTEND_URL}/reset-password?uid={uid}&token={token}"
    ctx["reset_link_valid_for"] = _humanize_seconds(settings.PASSWORD_RESET_TIMEOUT)
    return render(request, "panel/users/detail.html", ctx)


@superuser_required
def user_edit(request, pk):
    import logging as _log
    obj  = get_object_or_404(User, pk=pk)
    was_approved = obj.kyc_status == "approved"
    form = UserEditForm(request.POST or None, instance=obj)
    if form.is_valid():
        form.save()
        # Admins can also flip kyc_status to "approved" from this general
        # edit form (not just the dedicated Approve KYC button) — send the
        # same verification email, but only on the actual transition so
        # re-saving an already-approved user doesn't re-send it.
        if not was_approved and obj.kyc_status == "approved":
            send_kyc_approved_email(obj)
        messages.success(request, f"User {obj.email} updated.")
        return redirect("panel:user_detail", pk=pk)
    if request.method == "POST":
        _log.getLogger(__name__).warning("user_edit errors pk=%s: %s", pk, form.errors.as_json())
    return render(request, "panel/users/edit.html", {"form": form, "obj": obj})


@superuser_required
def user_delete(request, pk):
    obj = get_object_or_404(User, pk=pk)
    if obj.is_superuser or obj.pk == request.user.pk:
        messages.error(request, "Admin accounts can't be deleted from here.")
        return redirect("panel:user_detail", pk=pk)
    if request.method == "POST":
        email = obj.email
        obj.delete()
        messages.success(request, f"User {email} deleted.")
        return redirect("panel:user_list")
    return render(request, "panel/confirm_delete.html", {
        "title": "Delete user?",
        "subtitle": obj.email,
        "warning": "This will permanently delete the user and all their data.",
        "cancel_url": f"/panel/users/{pk}/",
    })


@superuser_required
@require_POST
def user_toggle_transfer(request, pk):
    obj = get_object_or_404(User, pk=pk)
    obj.allow_transfer = not obj.allow_transfer
    obj.save(update_fields=["allow_transfer"])
    state = "enabled" if obj.allow_transfer else "disabled"
    messages.success(request, f"Transfer {state} for {obj.email}.")
    return redirect("panel:user_detail", pk=pk)


def _approve_kyc(obj):
    """Mark a user verified (KYC approved) and tell them — shared by Approve
    KYC and the Quick Actions Verify button."""
    obj.kyc_status = "approved"
    obj.kyc_reviewed_at = timezone.now()
    obj.kyc_reject_reason = ""
    obj.save(update_fields=["kyc_status","kyc_reviewed_at","kyc_reject_reason"])
    Notification.objects.create(user=obj, notif_type="kyc", title="KYC Approved",
        body="Your identity verification has been approved. You now have full access.")
    send_kyc_approved_email(obj)


@superuser_required
@require_POST
def user_approve_kyc(request, pk):
    obj = get_object_or_404(User, pk=pk)
    _approve_kyc(obj)
    messages.success(request, f"KYC approved for {obj.email}.")
    return redirect("panel:user_detail", pk=pk)


@superuser_required
@require_POST
def user_toggle_verify(request, pk):
    """Quick Actions Verify / Unverify. A verified user here is a KYC-approved
    user (same as the dashboard's "Verified users" count). Unverify moves KYC
    back to "Under review": documents are kept, no forced resubmission."""
    obj = get_object_or_404(User, pk=pk)
    if obj.kyc_status == "approved":
        obj.kyc_status = "under_review"
        obj.kyc_reviewed_at = timezone.now()
        obj.save(update_fields=["kyc_status", "kyc_reviewed_at"])
        messages.success(request, f"{obj.email} unverified — KYC moved back to Under review.")
    else:
        _approve_kyc(obj)
        messages.success(request, f"{obj.email} verified (KYC approved).")
    return redirect("panel:user_detail", pk=pk)


@superuser_required
@require_POST
def user_toggle_active(request, pk):
    """Quick Actions Activate / Deactivate. A deactivated user cannot log in,
    their existing sessions stop working, and their refresh tokens are revoked."""
    obj = get_object_or_404(User, pk=pk)
    if obj.is_superuser or obj.pk == request.user.pk:
        messages.error(request, "Admin accounts can't be deactivated from here.")
        return redirect("panel:user_detail", pk=pk)
    obj.is_active = not obj.is_active
    obj.save(update_fields=["is_active"])
    if obj.is_active:
        messages.success(request, f"{obj.email} activated — they can log in again.")
    else:
        _revoke_refresh_tokens(obj)
        messages.success(request, f"{obj.email} deactivated — they can no longer log in.")
    return redirect("panel:user_detail", pk=pk)


def _revoke_refresh_tokens(user):
    """Blacklist every outstanding refresh token so a deactivated user's
    existing sessions can't mint new access tokens."""
    try:
        from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
    except Exception:
        return
    for token in OutstandingToken.objects.filter(user=user):
        BlacklistedToken.objects.get_or_create(token=token)


@superuser_required
def user_reject_kyc(request, pk):
    obj  = get_object_or_404(User, pk=pk)
    form = RejectKycForm(request.POST or None)
    if form.is_valid():
        obj.kyc_status = "rejected"
        obj.kyc_reviewed_at = timezone.now()
        obj.kyc_reject_reason = form.cleaned_data["reason"]
        obj.save(update_fields=["kyc_status","kyc_reviewed_at","kyc_reject_reason"])
        Notification.objects.create(user=obj, notif_type="kyc", title="KYC Rejected",
            body="Your KYC was rejected. Reason: " + form.cleaned_data["reason"])
        messages.success(request, f"KYC rejected for {obj.email}.")
        return redirect("panel:user_detail", pk=pk)
    return render(request, "panel/users/reject_kyc.html", {"form": form, "obj": obj})


@superuser_required
def user_adjust_funds(request, pk):
    obj  = get_object_or_404(User, pk=pk)
    form = AdjustFundsForm(request.POST or None)
    if form.is_valid():
        field   = form.cleaned_data["field"]
        mode    = form.cleaned_data["mode"]
        amount  = form.cleaned_data["amount"]
        current = getattr(obj, field)
        if   mode == "add":      setattr(obj, field, current + amount)
        elif mode == "subtract": setattr(obj, field, max(Decimal("0"), current - amount))
        else:                    setattr(obj, field, amount)
        obj.save(update_fields=[field])
        messages.success(request, f"{field.capitalize()} updated for {obj.email}.")
        return redirect("panel:user_detail", pk=pk)
    return render(request, "panel/users/adjust_funds.html", {"form": form, "obj": obj})


@superuser_required
def bulk_delete_users(request):
    """Delete a set of regular users by id, picked via checkboxes on the
    users list page. Superuser accounts are excluded as a safety net so an
    admin can't accidentally delete themselves or another admin."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    ids = request.POST.getlist("ids")
    if not ids:
        return JsonResponse({"error": "No items selected"}, status=400)
    deleted_count, _ = User.objects.filter(id__in=ids, is_superuser=False).delete()
    return JsonResponse({"deleted": deleted_count})

# ── Traders ───────────────────────────────────────────────────────────────────

@superuser_required
def trader_list(request):
    qs = Trader.objects.order_by("name")
    q  = request.GET.get("q","").strip()
    if q: qs = qs.filter(Q(name__icontains=q)|Q(username__icontains=q))
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(request, "panel/traders/list.html", {"page_obj": page, "q": q})


TRADER_COUNTRY_CHOICES = [
    "United States", "United Kingdom", "Germany", "France", "Canada",
    "Australia", "Singapore", "Hong Kong", "Japan", "South Korea", "India",
    "Brazil", "Mexico", "Netherlands", "Switzerland", "Sweden", "Norway",
    "Denmark", "Spain", "Italy", "Other",
]


@superuser_required
def trader_create(request):
    form = TraderForm(request.POST or None, request.FILES or None)
    if form.is_valid():
        trader = form.save()
        seed_trader_demo_data(trader)
        messages.success(request, f"Trader '{trader.name}' created — edit any of its detail-page data from this page.")
        return redirect("panel:trader_detail", pk=trader.pk)
    return render(request, "panel/traders/form.html", {
        "form": form, "action": "Create",
        "country_choices": TRADER_COUNTRY_CHOICES,
    })


@superuser_required
def trader_detail(request, pk):
    t = get_object_or_404(Trader, pk=pk)
    all_rels       = CopyRelationship.objects.filter(trader=t).select_related("copier")
    active_copiers = all_rels.filter(status="active")
    return render(request, "panel/traders/detail.html", {
        "obj":                t,
        "copiers":            active_copiers,
        "cancel_requests":    all_rels.filter(status="cancel_requested"),
        "total_copiers_count": active_copiers.count(),
        "positions":          t.portfolios.order_by("-is_active", "-value"),
        "portfolio_access":   t.portfolio_mirrors.select_related("user"),
    })


@superuser_required
def trader_edit(request, pk):
    trader = get_object_or_404(Trader, pk=pk)
    form   = TraderForm(request.POST or None, request.FILES or None, instance=trader)
    if form.is_valid():
        form.save()
        messages.success(request, "Trader updated.")
        return redirect("panel:trader_detail", pk=pk)
    return render(request, "panel/traders/form.html", {
        "form": form, "obj": trader, "action": "Edit",
        "country_choices": TRADER_COUNTRY_CHOICES,
    })


@superuser_required
def trader_delete(request, pk):
    trader = get_object_or_404(Trader, pk=pk)
    if request.method == "POST":
        name = trader.name
        trader.delete()
        messages.success(request, f"Trader '{name}' deleted.")
        return redirect("panel:trader_list")
    return render(request, "panel/confirm_delete.html", {
        "title": "Delete trader?",
        "subtitle": trader.name,
        "warning": "All related data (copiers) will be permanently removed.",
        "cancel_url": f"/panel/traders/{pk}/",
    })


@superuser_required
@require_POST
def trader_disconnect_copier(request, pk, copier_pk):
    rel = get_object_or_404(CopyRelationship, trader_id=pk, copier_id=copier_pk)
    email = rel.copier.email
    rel.delete()
    messages.success(request, f"Disconnected {email} from trader.")
    return redirect("panel:trader_detail", pk=pk)


# ── Trader Portfolio tab: open positions ──────────────────────────────────────

@superuser_required
def trader_position_create(request, pk):
    trader = get_object_or_404(Trader, pk=pk)
    form = TraderPortfolioForm(request.POST or None, initial={"direction": "LONG", "is_active": True})
    if form.is_valid():
        pos = form.save(commit=False)
        pos.trader = trader
        pos.save()
        messages.success(request, f"Position {pos.market} added to {trader.name}'s portfolio.")
        return redirect("panel:trader_detail", pk=pk)
    return render(request, "panel/traders/position_form.html", {"form": form, "trader": trader, "action": "Add"})


@superuser_required
def trader_position_edit(request, pk, position_pk):
    trader = get_object_or_404(Trader, pk=pk)
    pos = get_object_or_404(TraderPortfolio, pk=position_pk, trader=trader)
    form = TraderPortfolioForm(request.POST or None, instance=pos)
    if form.is_valid():
        form.save()
        messages.success(request, f"Position {pos.market} updated.")
        return redirect("panel:trader_detail", pk=pk)
    return render(request, "panel/traders/position_form.html", {"form": form, "trader": trader, "obj": pos, "action": "Edit"})


@superuser_required
def trader_position_delete(request, pk, position_pk):
    trader = get_object_or_404(Trader, pk=pk)
    pos = get_object_or_404(TraderPortfolio, pk=position_pk, trader=trader)
    if request.method == "POST":
        label = f"{pos.get_direction_display()} {pos.market}"
        pos.delete()
        messages.success(request, f"Position {label} removed from {trader.name}'s portfolio.")
        return redirect("panel:trader_detail", pk=pk)
    return render(request, "panel/confirm_delete.html", {
        "title": "Delete position?",
        "subtitle": f"{pos.get_direction_display()} {pos.market} — {trader.name}",
        "warning": "It will no longer appear on this trader's Portfolio tab.",
        "cancel_url": f"/panel/traders/{pk}/",
    })


# ── Trader Portfolio tab: admin-granted access (unlocks a blurred portfolio) ──

@superuser_required
@require_POST
def trader_portfolio_grant(request, pk):
    """Admin grants a user access to a trader's blurred portfolio (the only way to unlock it)."""
    trader = get_object_or_404(Trader, pk=pk)
    email = request.POST.get("email", "").strip()
    user = User.objects.filter(email__iexact=email).first()
    if not user:
        messages.error(request, "Enter the email of an existing user.")
        return redirect("panel:trader_detail", pk=pk)
    _, created = UserTraderPortfolioMirror.objects.get_or_create(
        user=user, trader=trader, defaults={"balance_at_unlock": user.balance},
    )
    if created:
        messages.success(request, f"Granted {user.email} access to {trader.name}'s portfolio.")
    else:
        messages.info(request, f"{user.email} already has access to {trader.name}'s portfolio.")
    return redirect("panel:trader_detail", pk=pk)


@superuser_required
@require_POST
def trader_portfolio_revoke(request, pk, access_pk):
    """Admin removes a user's access to a trader's blurred portfolio."""
    access = get_object_or_404(UserTraderPortfolioMirror.objects.select_related("user", "trader"), pk=access_pk, trader_id=pk)
    email, name = access.user.email, access.trader.name
    access.delete()
    messages.success(request, f"Revoked {email}'s access to {name}'s portfolio.")
    return redirect("panel:trader_detail", pk=pk)


@superuser_required
def bulk_delete_traders(request):
    """Delete a set of Trader rows by id, picked via checkboxes on the
    traders list page."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    ids = request.POST.getlist("ids")
    if not ids:
        return JsonResponse({"error": "No items selected"}, status=400)
    deleted_count, _ = Trader.objects.filter(id__in=ids).delete()
    return JsonResponse({"deleted": deleted_count})


# ── Transactions (Requests: Deposits / Withdrawals / All Transactions) ────────

def _transaction_list_view(request, locked_type=None):
    """Shared list view for Deposits, Withdrawals, and All Transactions.

    `locked_type` (None | "deposit" | "withdrawal") pins the tx_type filter
    and hides the type dropdown — that's what separates the three sidebar
    entries from each other while reusing one view/template."""
    qs = Transaction.objects.select_related("user").order_by("-created_at")
    q  = request.GET.get("q","").strip()
    sf = request.GET.get("status","")
    tf = locked_type or request.GET.get("type","")
    if q:  qs = qs.filter(Q(user__email__icontains=q)|Q(asset__icontains=q))
    if sf: qs = qs.filter(status=sf)
    if tf: qs = qs.filter(tx_type=tf)

    if locked_type == "deposit":
        page_title, page_subtitle, list_url = "Deposits", "All incoming deposit requests", "panel:deposit_list"
        bulk_storage_key = "hc_bulk_deposits"
    elif locked_type == "withdrawal":
        page_title, page_subtitle, list_url = "Withdrawals", "All outgoing withdrawal requests", "panel:withdrawal_list"
        bulk_storage_key = "hc_bulk_withdrawals"
    else:
        page_title, page_subtitle, list_url = "All Transactions", "Every deposit and withdrawal", "panel:transaction_list"
        bulk_storage_key = "hc_bulk_transactions"

    page = Paginator(qs, 30).get_page(request.GET.get("page"))
    return render(request, "panel/transactions/list.html", {
        "page_obj": page, "q": q, "status_f": sf, "type_f": tf, "bulk_storage_key": bulk_storage_key,
        "status_choices": Transaction.STATUS_CHOICES, "type_choices": Transaction.TX_TYPE_CHOICES,
        "locked_type": locked_type, "page_title": page_title,
        "page_subtitle": page_subtitle, "list_url": list_url,
    })


@superuser_required
def transaction_list(request):
    """All Transactions — deposits and withdrawals together, freely filterable."""
    return _transaction_list_view(request)


@superuser_required
def deposit_list(request):
    """Requests > Deposits — deposits only."""
    return _transaction_list_view(request, locked_type="deposit")


@superuser_required
def withdrawal_list(request):
    """Requests > Withdrawals — withdrawals only."""
    return _transaction_list_view(request, locked_type="withdrawal")


@superuser_required
def bulk_delete_transactions(request):
    """Delete a set of Transaction rows by id. Shared by the deposits,
    withdrawals, and all-transactions list pages, since all three just
    show Transaction querysets filtered differently."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    ids = request.POST.getlist("ids")
    if not ids:
        return JsonResponse({"error": "No items selected"}, status=400)
    deleted_count, _ = Transaction.objects.filter(id__in=ids).delete()
    return JsonResponse({"deleted": deleted_count})


def _tx_decision_notification(tx):
    """Title and body of the notification telling the user their deposit or
    withdrawal was approved or rejected, built from the transaction as it is now
    (amount, asset, source and admin_note). Used both when deciding and when the
    transaction is edited later, so the two always read the same."""
    amt = f"${tx.amount_usd:,.2f}"
    note = (tx.admin_note or "").strip()
    source_label = "Profit (ROI)" if tx.withdraw_from == "roi" else "Available Balance"
    if tx.status == "rejected":
        kind = "Deposit" if tx.tx_type == "deposit" else "Withdrawal"
        refund = f" The {amt} has been returned to your {source_label}." if tx.tx_type == "withdrawal" else ""
        return f"{kind} Rejected", f"Your {tx.tx_type} of {amt} ({tx.asset}) was rejected. Reason: {note}{refund}"
    note_suffix = f" Note from our team: {note}" if note else ""
    if tx.tx_type == "deposit":
        return "Deposit Confirmed", f"Your deposit of {amt} ({tx.asset}) has been confirmed and added to your balance.{note_suffix}"
    return "Withdrawal Approved", f"Your withdrawal of {amt} ({tx.asset}) from your {source_label} has been approved and processed.{note_suffix}"


def _find_decision_notification(tx, title, old_amount_usd):
    """The approve/reject notification sent for this transaction. Newer ones are
    linked by FK; older ones (sent before the link existed) are matched by user,
    title, amount and time, then linked so later edits find them directly."""
    notif = tx.notifications.order_by("created_at").first()
    if notif:
        return notif
    notif = (Notification.objects
             .filter(user_id=tx.user_id, notif_type="wallet", transaction__isnull=True, title=title,
                     created_at__gte=tx.created_at,
                     body__startswith=f"Your {tx.tx_type} of ${old_amount_usd:,.2f} ")
             .order_by("created_at").first())
    if notif:
        notif.transaction = tx
        notif.save(update_fields=["transaction"])
    return notif


@superuser_required
def transaction_detail(request, pk):
    obj = get_object_or_404(Transaction, pk=pk)
    edit_form = TransactionEditForm(instance=obj)
    return render(request, "panel/transactions/detail.html", {"obj": obj, "edit_form": edit_form})


@superuser_required
def transaction_edit(request, pk):
    tx = get_object_or_404(Transaction, pk=pk)

    if request.method == "GET":
        form = TransactionEditForm(instance=tx)
        return render(request, "panel/transactions/edit.html", {"obj": tx, "form": form})

    old_amount_usd = tx.amount_usd  # captured before form validation mutates tx in place
    data = request.POST.copy()
    data["units"] = data.get("amount_usd", tx.units)  # units tracks the USD amount 1:1 on this platform
    data["status"] = tx.status  # status is never editable from this form — approve/reject own that
    form = TransactionEditForm(data, instance=tx)
    decided = tx.status in ("completed", "rejected")
    if form.is_valid() and decided and tx.status == "rejected" and not form.cleaned_data["note"].strip():
        form.add_error("note", "A rejected transaction needs a reason — it is shown to the user.")
    if not form.is_valid():
        return render(request, "panel/transactions/edit.html", {"obj": tx, "form": form})

    # Withdrawal funds are reserved (deducted) the instant the request is made,
    # so while it's still pending, changing the amount here must re-reserve the
    # difference — otherwise what's actually deducted drifts from what the
    # transaction says, and a later approve/reject would act on the wrong figure.
    # Once a transaction is no longer pending (completed/rejected/cancelled),
    # editing is purely a record correction — e.g. the admin later discovers
    # the user actually sent/requested a different amount than what was
    # processed. It must NOT re-touch the user's balance/ROI a second time;
    # that already happened (or didn't) when the transaction was decided.
    if tx.tx_type == "withdrawal" and tx.status == "pending":
        field = "roi" if tx.withdraw_from == "roi" else "balance"
        source_label = "Profit (ROI)" if field == "roi" else "Available Balance"
        delta = form.cleaned_data["amount_usd"] - old_amount_usd  # +ve = needs more reserved
        user = tx.user
        if delta > 0:
            available = getattr(user, field) or Decimal("0")
            if available < delta:
                messages.error(request, f"Can't raise the amount — {user.email} only has ${available:,.2f} left in their {source_label}.")
                return redirect("panel:transaction_detail", pk=pk)
        if delta != 0:
            setattr(user, field, getattr(user, field) - delta)
            user.save(update_fields=[field])

    # Editing corrects the record — it must never itself flip the status;
    # approve/reject are the only actions that do that.
    form.instance.status = tx.status
    if decided:
        form.instance.admin_note = form.cleaned_data["note"].strip()
    tx = form.save()

    # Keep the user's approve/reject notification in step with the record —
    # the reason (and amount/asset, if corrected) they see is rewritten in place.
    notif_msg = ""
    if decided:
        title, body = _tx_decision_notification(tx)
        notif = _find_decision_notification(tx, title, old_amount_usd)
        if notif is None:
            notif_msg = " No matching notification was found to update."
        elif notif.body != body or notif.title != title:
            notif.title, notif.body, notif.is_read = title, body, False
            notif.save(update_fields=["title", "body", "is_read"])
            notif_msg = " The user's notification was updated."
    messages.success(request, f"Transaction details updated.{notif_msg}")
    return redirect("panel:transaction_detail", pk=pk)


@superuser_required
@require_POST
def transaction_approve(request, pk):
    from django.db import transaction as db_transaction

    get_object_or_404(Transaction, pk=pk)
    approve_form = ApproveTransactionForm(request.POST)
    note = approve_form.cleaned_data["note"].strip() if approve_form.is_valid() else ""
    # Lock the row and re-check inside the transaction so a double-click (or
    # two admins at once) can't approve — and credit a deposit — twice.
    with db_transaction.atomic():
        tx = Transaction.objects.select_for_update().get(pk=pk)
        if tx.status != "pending":
            messages.error(request, "Only pending transactions can be approved.")
            return redirect("panel:transaction_detail", pk=pk)
        tx.status = "completed"
        tx.admin_note = note
        tx.save(update_fields=["status", "admin_note"])
        user = User.objects.select_for_update().get(pk=tx.user_id)
        if tx.tx_type == "deposit":
            user.balance += tx.amount_usd
            user.save(update_fields=["balance"])
    title, body = _tx_decision_notification(tx)
    Notification.objects.create(user=user, notif_type="wallet", title=title, body=body, transaction=tx)
    if tx.tx_type == "deposit":
        send_user_deposit_approved_email(user, tx)
        user.update_loyalty_tier()
        messages.success(request, f"Deposit approved — ${tx.amount_usd:,.2f} added to {user.email}.")
    else:
        # Funds were already deducted from the user's balance/roi the moment
        # they submitted the request (see core.views.WithdrawalView) — approving
        # just confirms the withdrawal went out. It must NOT deduct a second time.
        source = tx.withdraw_from or "balance"
        source_label = "Profit (ROI)" if source == "roi" else "Available Balance"
        messages.success(request, f"Withdrawal approved — ${tx.amount_usd:,.2f} from {user.email}'s {source_label} sent.")
    return redirect("panel:transaction_detail", pk=pk)


@superuser_required
@require_POST
def transaction_reject(request, pk):
    tx = get_object_or_404(Transaction, pk=pk)
    if tx.status != "pending":
        messages.error(request, "Only pending transactions can be rejected.")
        return redirect("panel:transaction_detail", pk=pk)
    form = RejectTransactionForm(request.POST)
    note = form.cleaned_data["note"].strip() if form.is_valid() else ""
    if not note:
        messages.error(request, "Please give a reason for the rejection — it is sent to the user.")
        return redirect("panel:transaction_detail", pk=pk)
    tx.status = "rejected"
    tx.admin_note = note
    tx.save(update_fields=["status", "admin_note"])

    refund_note = ""  # for the admin message
    if tx.tx_type == "withdrawal":
        # The funds were already deducted when the withdrawal was requested —
        # rejecting it means it never went out, so give them back.
        user = tx.user
        field = "roi" if tx.withdraw_from == "roi" else "balance"
        source_label = "Profit (ROI)" if field == "roi" else "Available Balance"
        setattr(user, field, getattr(user, field) + tx.amount_usd)
        user.save(update_fields=[field])
        refund_note = f" ${tx.amount_usd:,.2f} was returned to their {source_label}."

    title, body = _tx_decision_notification(tx)
    Notification.objects.create(user=tx.user, notif_type="wallet", title=title, body=body, transaction=tx)
    messages.warning(request, f"Transaction rejected for {tx.user.email}.{refund_note}")
    return redirect("panel:transaction_detail", pk=pk)

# ── Wallets ───────────────────────────────────────────────────────────────────

@superuser_required
def wallet_list(request):
    return render(request, "panel/wallets/list.html", {"wallets": AdminWallet.objects.all()})


@superuser_required
def wallet_create(request):
    form = AdminWalletForm(request.POST or None, request.FILES or None)
    if form.is_valid():
        form.save()
        messages.success(request, "Wallet added.")
        return redirect("panel:wallet_list")
    return render(request, "panel/wallets/form.html", {
        "form": form, "action": "Add", "icon_map": AdminWallet.WALLET_ICON_MAP,
    })


@superuser_required
def wallet_edit(request, pk):
    wallet = get_object_or_404(AdminWallet, pk=pk)
    form   = AdminWalletForm(request.POST or None, request.FILES or None, instance=wallet)
    if form.is_valid():
        form.save()
        messages.success(request, "Wallet updated.")
        return redirect("panel:wallet_list")
    return render(request, "panel/wallets/form.html", {
        "form": form, "action": "Edit", "obj": wallet, "icon_map": AdminWallet.WALLET_ICON_MAP,
    })


@superuser_required
def wallet_delete(request, pk):
    wallet = get_object_or_404(AdminWallet, pk=pk)
    if request.method == "POST":
        wallet.delete()
        messages.success(request, "Wallet deleted.")
        return redirect("panel:wallet_list")
    return render(request, "panel/confirm_delete.html", {
        "title": "Delete wallet?",
        "subtitle": wallet.get_name_display(),
        "warning": "This wallet will no longer be available for deposits.",
        "cancel_url": "/panel/wallets/",
    })


# ── Special (per-user) wallets ────────────────────────────────────────────────
# A user's UserAdminWallet supersedes the general AdminWallet of the same
# currency in their deposit modal (see core.deposit_wallets).

@superuser_required
def user_wallet_list(request, pk):
    obj = get_object_or_404(User, pk=pk)
    wallets = obj.special_wallets.all().order_by("-is_active", "order", "name")
    overridden = {w.name for w in wallets if w.is_active}
    return render(request, "panel/users/special_wallets.html", {
        "obj": obj, "wallets": wallets, "overridden": overridden,
        "general_wallets": AdminWallet.objects.filter(is_active=True),
    })


@superuser_required
def user_wallet_create(request, pk):
    obj = get_object_or_404(User, pk=pk)
    initial = {}
    if request.method != "POST" and request.GET.get("name") in AdminWallet.WALLET_DEFAULTS:
        initial["name"] = request.GET["name"]
    form = UserAdminWalletForm(request.POST or None, request.FILES or None, initial=initial)
    if form.is_valid():
        if obj.special_wallets.filter(name=form.cleaned_data["name"]).exists():
            form.add_error("name", f"{obj.email} already has a special wallet for this currency — edit it instead.")
        else:
            wallet = form.save(commit=False)
            wallet.user = obj
            wallet.save()
            messages.success(request, f"Special {wallet.get_name_display()} wallet added for {obj.email}.")
            return redirect("panel:user_wallet_list", pk=obj.pk)
    return render(request, "panel/users/special_wallet_form.html", {
        "form": form, "action": "Add", "user_obj": obj, "icon_map": AdminWallet.WALLET_ICON_MAP,
    })


@superuser_required
def user_wallet_edit(request, pk, wallet_pk):
    obj    = get_object_or_404(User, pk=pk)
    wallet = get_object_or_404(UserAdminWallet, pk=wallet_pk, user=obj)
    form   = UserAdminWalletForm(request.POST or None, request.FILES or None, instance=wallet)
    if form.is_valid():
        if obj.special_wallets.filter(name=form.cleaned_data["name"]).exclude(pk=wallet.pk).exists():
            form.add_error("name", f"{obj.email} already has a special wallet for this currency.")
        else:
            form.save()
            messages.success(request, f"Special {wallet.get_name_display()} wallet updated for {obj.email}.")
            return redirect("panel:user_wallet_list", pk=obj.pk)
    return render(request, "panel/users/special_wallet_form.html", {
        "form": form, "action": "Edit", "user_obj": obj, "obj": wallet, "icon_map": AdminWallet.WALLET_ICON_MAP,
    })


@superuser_required
def user_wallet_delete(request, pk, wallet_pk):
    obj    = get_object_or_404(User, pk=pk)
    wallet = get_object_or_404(UserAdminWallet, pk=wallet_pk, user=obj)
    if request.method == "POST":
        label = wallet.get_name_display()
        wallet.delete()
        messages.success(request, f"Special {label} wallet removed — {obj.email} now sees the general wallet.")
        return redirect("panel:user_wallet_list", pk=obj.pk)
    return render(request, "panel/confirm_delete.html", {
        "title": "Delete special wallet?",
        "subtitle": f"{wallet.get_name_display()} — {obj.email}",
        "warning": "The user will see the general admin wallet for this currency again (if one is active).",
        "cancel_url": f"/panel/users/{obj.pk}/special-wallets/",
    })


# ── Create Deposit (admin, on a user's behalf) ────────────────────────────────

@superuser_required
def deposit_create(request):
    """Same result as the user's deposit modal: a *pending* deposit with the
    asset, USD amount, units (live rate, 1:1 fallback), optional receipt and
    the "Deposit Request Received" notification. Then approve it as usual."""
    from core.deposit_wallets import resolve_deposit_wallet, deposit_units
    from core.models import DepositIntent

    initial = {}
    if request.method != "POST" and (request.GET.get("user") or "").isdigit():
        initial["user"] = request.GET["user"]
    form = AdminCreateDepositForm(request.POST or None, request.FILES or None, initial=initial)
    if form.is_valid():
        user       = form.cleaned_data["user"]
        amount_usd = form.cleaned_data["amount_usd"]
        wallet     = resolve_deposit_wallet(user, form.cleaned_data["wallet_id"])
        if wallet is None:
            form.add_error("wallet_id", f"That payment method is not active for {user.email}.")
        else:
            tx = Transaction.objects.create(
                user=user,
                tx_type="deposit",
                asset=wallet.symbol,
                units=deposit_units(wallet.symbol, amount_usd),
                amount_usd=amount_usd,
                receipt=form.cleaned_data.get("receipt"),
                status="pending",
            )
            Notification.objects.create(
                user=user,
                notif_type="wallet",
                title="Deposit Request Received",
                body=f"Your deposit of ${amount_usd:,.2f} ({wallet.name}) is under review. You will be notified once it is approved.",
            )
            # Same as the user submitting it: an earlier abandoned attempt is
            # now fulfilled, so don't send them a reminder about it.
            DepositIntent.objects.filter(user=user, completed_at__isnull=True).update(completed_at=timezone.now())
            messages.success(request, f"Pending deposit of ${amount_usd:,.2f} ({tx.units:f} {tx.asset}) created for {user.email}. Approve or reject it below.")
            return redirect("panel:transaction_detail", pk=tx.pk)
    return render(request, "panel/transactions/create_deposit.html", {"form": form})


@superuser_required
def deposit_create_options(request):
    """JSON: payment methods (address, live rate) this user sees in their modal."""
    from core.deposit_wallets import deposit_wallets_for, deposit_rate, wallet_api_id

    obj = get_object_or_404(User, pk=request.GET.get("user") or 0)
    wallets = []
    for w in deposit_wallets_for(obj):
        rate = deposit_rate(w.symbol)
        wallets.append({
            "id": wallet_api_id(w),
            "name_display": w.get_name_display(),
            "symbol": w.symbol,
            "network": w.network,
            "address": w.address,
            "rate": str(rate) if rate else None,   # None -> 1:1, as in the modal
            "is_special": isinstance(w, UserAdminWallet),  # admin-only hint
        })
    return JsonResponse({"success": True, "wallets": wallets})

# ── Copy Trades ───────────────────────────────────────────────────────────────

@superuser_required
def copy_trade_list(request):
    qs  = CopyRelationship.objects.select_related("copier", "trader").order_by("-started_at")
    sf  = request.GET.get("status", "")
    q   = request.GET.get("q", "").strip()
    if sf: qs = qs.filter(status=sf)
    if q:  qs = qs.filter(Q(copier__email__icontains=q) | Q(trader__name__icontains=q))
    page = Paginator(qs, 30).get_page(request.GET.get("page"))
    return render(request, "panel/copy_trades/list.html", {
        "page_obj": page, "q": q, "status_f": sf,
        "status_choices": CopyRelationship.STATUS_CHOICES,
    })


@superuser_required
@require_POST
def copy_trade_approve_cancel(request, pk):
    """Admin approves a cancel request — relationship is deleted."""
    rel = get_object_or_404(CopyRelationship, pk=pk, status="cancel_requested")
    user = rel.copier
    trader_name = rel.trader.name
    rel.delete()
    Notification.objects.create(
        user=user, notif_type="trade", title="Copy Cancelled",
        body=f"Your request to stop copying {trader_name} has been approved.",
    )
    messages.success(request, f"Cancel approved — {user.email} disconnected from {trader_name}.")
    return redirect(request.META.get("HTTP_REFERER", "panel:copy_trade_list"))


@superuser_required
@require_POST
def copy_trade_reject_cancel(request, pk):
    """Admin rejects a cancel request — relationship reverts to active."""
    rel = get_object_or_404(CopyRelationship, pk=pk, status="cancel_requested")
    rel.status = "active"
    rel.save(update_fields=["status"])
    Notification.objects.create(
        user=rel.copier, notif_type="trade", title="Cancel Request Rejected",
        body=f"Your request to stop copying {rel.trader.name} has been reviewed and rejected. You are still copying this trader.",
    )
    messages.warning(request, f"Cancel request rejected — {rel.copier.email} remains active on {rel.trader.name}.")
    return redirect(request.META.get("HTTP_REFERER", "panel:copy_trade_list"))


# ── Investors ─────────────────────────────────────────────────────────────────

@superuser_required
def investor_list(request):
    """Users with a positive balance — i.e. everyone eligible to have a trade run for them."""
    q = request.GET.get("q", "").strip()
    qs = User.objects.filter(balance__gt=0).annotate(
        trader_count=Count("copying", distinct=True),
        active_count=Count("copying", filter=Q(copying__status="active"), distinct=True),
        cancel_count=Count("copying", filter=Q(copying__status="cancel_requested"), distinct=True),
    ).order_by("-balance").prefetch_related("copying__trader")
    if q:
        qs = qs.filter(Q(email__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q))
    page = Paginator(qs, 30).get_page(request.GET.get("page"))
    return render(request, "panel/investors/list.html", {"page_obj": page, "q": q})


@superuser_required
def panel_fmp_search(request):
    """Return JSON list of {symbol, name} from FMP symbol search."""
    q = request.GET.get("q", "").strip()
    if not q or len(q) < 1:
        return JsonResponse([], safe=False)
    results = search_symbols(q, limit=20)
    return JsonResponse(results, safe=False)


def _apply_trade(user, cd):
    """Create a CopyTrade and add its P/L to the user's roi/percentage_roi.

    The balance the % applies to is frozen on the trade (base_amount) and the
    amounts added are recorded (applied_*), so later edits/deletes can apply
    exactly the difference -- see trade_ledger.py.
    """
    balance     = user.balance or Decimal("0")
    earning_pct = cd["earning_pct"]
    pnl_amount  = pnl_for(balance, earning_pct)

    asset = cd["asset"]
    _crypto_syms = set(ASSET_MAP.get("crypto", []))
    _forex_syms  = set(ASSET_MAP.get("forex",  []))
    # Known lists first; then pattern-match for FMP assets not in the local map
    if asset in _crypto_syms:
        inferred_type = "crypto"
    elif asset in _forex_syms or "/" in asset:
        inferred_type = "forex"
    else:
        inferred_type = "stock"
    with db_transaction.atomic():
        trade = CopyTrade(
            user        = user,
            asset       = asset,
            asset_type  = inferred_type,
            asset_logo  = f"https://images.financialmodelingprep.com/symbol/{asset}.png",
            direction   = cd["direction"],
            entry       = cd["entry"],
            earning_pct = earning_pct,
            pnl         = pnl_amount,
            base_amount = balance,
            duration    = cd["duration"],
            status      = cd["status"],
            created_at  = cd.get("created_at") or timezone.now(),
        )
        settle(trade)   # saves the trade and adds pnl / earning_pct to the user
    return trade


@superuser_required
def investor_add_trade(request, user_pk):
    """Add a CopyTrade for a specific user."""
    user   = get_object_or_404(User, pk=user_pk)
    form   = AddTradeForm(request.POST or None)
    trades = CopyTrade.objects.filter(user=user).select_related("trader").order_by("-created_at")
    if form.is_valid():
        trade = _apply_trade(user, form.cleaned_data)
        Notification.objects.create(
            user=user, notif_type="trade", title="New Trade",
            body=f"A new {trade.direction} trade on {trade.asset} has been added to your copy portfolio.",
        )
        messages.success(request, f"Trade added for {user.email}.")
        return redirect("panel:investor_add_trade", user_pk=user_pk)
    return render(request, "panel/investors/add_trade.html", {
        "form": form,
        "inv_user": user,
        "trades": trades,
        "asset_icon_map": ASSET_ICON_MAP,
    })


@superuser_required
def investor_bulk_add_trade(request):
    """Bulk add a trade to multiple selected users."""
    user_ids = request.POST.getlist("user_ids") or request.GET.getlist("user_ids")
    users    = User.objects.filter(pk__in=user_ids) if user_ids else User.objects.none()

    if not user_ids:
        messages.error(request, "No investors selected.")
        return redirect("panel:investor_list")

    all_trades = CopyTrade.objects.select_related("user", "trader").order_by("-created_at")

    form = AddTradeForm(request.POST if request.method == "POST" and "asset" in request.POST else None)
    if form.is_valid():
        count = 0
        for user in users:
            trade = _apply_trade(user, form.cleaned_data)
            Notification.objects.create(
                user=user, notif_type="trade", title="New Trade",
                body=f"A new {trade.direction} trade on {trade.asset} has been added to your copy portfolio.",
            )
            count += 1
        messages.success(request, f"Trade added to {count} investor(s).")
        return redirect(request.get_full_path())

    return render(request, "panel/investors/bulk_add_trade.html", {
        "form": form,
        "users": users,
        "user_ids": user_ids,
        "all_trades": all_trades,
        "asset_icon_map": ASSET_ICON_MAP,
    })


@superuser_required
def all_trade_records(request):
    """List all injected CopyTrade records across all users."""
    qs = CopyTrade.objects.select_related("user", "trader").order_by("-created_at")

    q  = request.GET.get("q",      "").strip()
    sf = request.GET.get("status", "").strip()
    tf = request.GET.get("type",   "").strip()

    if q:  qs = qs.filter(Q(user__email__icontains=q) | Q(asset__icontains=q))
    if sf: qs = qs.filter(status=sf)
    if tf: qs = qs.filter(asset_type=tf)

    page = Paginator(qs, 30).get_page(request.GET.get("page"))
    return render(request, "panel/investors/all_trades.html", {
        "page_obj":      page,
        "q":             q,
        "status_f":      sf,
        "type_f":        tf,
        "asset_icon_map": ASSET_ICON_MAP,
        "status_choices": CopyTrade.STATUS_CHOICES,
        "type_choices":   CopyTrade.TYPE_CHOICES,
    })


@superuser_required
def copy_trade_record_edit(request, pk):
    """Edit an individual CopyTrade record; the investor's profit moves by the difference.

    - Earning % changed (PNL left alone): PNL = frozen base x new %.
    - PNL typed in: that amount is used as-is (explicit override).
    Only the difference from what the trade already contributed is applied.
    """
    trade = get_object_or_404(CopyTrade, pk=pk)
    # The ModelForm writes into `trade` during validation, so remember the old values first.
    old_pct, old_pnl = trade.earning_pct, trade.pnl
    form  = EditCopyTradeForm(request.POST or None, instance=trade)
    if form.is_valid():
        new_pct, typed_pnl = form.cleaned_data["earning_pct"], form.cleaned_data["pnl"]
        if typed_pnl != old_pnl:
            new_pnl = typed_pnl
        elif new_pct != old_pct:
            base = trade.base_amount
            if base is None:               # legacy trade whose base couldn't be recovered
                base = trade.user.balance or Decimal("0")
                trade.base_amount = base
            new_pnl = pnl_for(base, new_pct)
        else:
            new_pnl = old_pnl
        with db_transaction.atomic():
            trade = form.save(commit=False)
            trade.pnl = new_pnl
            delta = settle(trade)
        if delta:
            sign = "+" if delta > 0 else "-"
            messages.success(request, f"Trade #{trade.pk} updated. {trade.user.email}'s profit adjusted by {sign}${abs(delta):,.2f}.")
        else:
            messages.success(request, f"Trade #{trade.pk} updated. No change to the investor's profit.")
        # Return to the page we came from (add_trade for single, bulk for all)
        referer = request.META.get("HTTP_REFERER", "")
        if "bulk" in referer:
            return redirect(referer)
        return redirect("panel:investor_add_trade", user_pk=trade.user_id)
    return render(request, "panel/investors/edit_trade.html", {
        "form":  form,
        "trade": trade,
        "asset_map_json": json.dumps(ASSET_MAP),
    })


@superuser_required
@require_POST
def copy_trade_record_delete(request, pk):
    """Delete an individual CopyTrade record."""
    trade   = get_object_or_404(CopyTrade, pk=pk)
    user_pk = trade.user_id
    email   = trade.user.email
    referer = request.META.get("HTTP_REFERER", "")
    delta   = reverse_and_delete(trade)   # removes exactly what this trade had added
    if delta:
        sign = "+" if delta > 0 else "-"
        messages.success(request, f"Trade #{pk} deleted. {email}'s profit adjusted by {sign}${abs(delta):,.2f}.")
    else:
        messages.success(request, f"Trade #{pk} deleted.")
    if "bulk" in referer:
        return redirect(referer)
    return redirect("panel:investor_add_trade", user_pk=user_pk)


# ── Custom / bulk client emails ─────────────────────────────────────────────

@superuser_required
def custom_email_list(request):
    """Pick recipients for a custom email — checkbox selection, same pattern as investors."""
    qs = User.objects.order_by("-date_joined")
    q  = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(email__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q))
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(request, "panel/emails/list.html", {"page_obj": page, "q": q})


@superuser_required
def custom_email_compose(request):
    """
    Stage 1 (POST with only user_ids): show the compose form for the selected recipients.
    Stage 2 (POST with subject/message): validate + send to every selected recipient.
    """
    user_ids = request.POST.getlist("user_ids") or request.GET.getlist("user_ids")
    users    = User.objects.filter(pk__in=user_ids) if user_ids else User.objects.none()

    if not user_ids:
        messages.error(request, "No recipients selected.")
        return redirect("panel:custom_email_list")

    form = CustomEmailForm(request.POST if request.method == "POST" and "subject" in request.POST else None)
    if form.is_valid():
        cd           = form.cleaned_data
        social_links = form.social_links()

        campaign = EmailCampaign.objects.create(
            subject=cd["subject"],
            heading=cd.get("heading", ""),
            message=cd["message"],
            cta_text=cd.get("cta_text", ""),
            cta_url=cd.get("cta_url", ""),
            social_links=social_links,
            recipient_count=users.count(),
            sent_by=request.user,
        )

        results = send_custom_email_batch(
            users,
            subject=cd["subject"],
            message=cd["message"],
            heading=cd.get("heading", ""),
            social_links=social_links,
            cta_text=cd.get("cta_text", ""),
            cta_url=cd.get("cta_url", ""),
        )

        sent = failed = 0
        recipient_rows = []
        for recipient in users:
            ok = results.get(recipient.id, False)
            if ok:
                sent += 1
            else:
                failed += 1
            recipient_rows.append(EmailCampaignRecipient(
                campaign=campaign,
                user=recipient,
                email=recipient.email,
                name=f"{recipient.first_name} {recipient.last_name}".strip(),
                status="sent" if ok else "failed",
            ))
        EmailCampaignRecipient.objects.bulk_create(recipient_rows)

        campaign.sent_count   = sent
        campaign.failed_count = failed
        campaign.save(update_fields=["sent_count", "failed_count"])

        if failed:
            messages.warning(request, f"Email sent to {sent} of {users.count()} recipient(s) — {failed} failed. See details below.")
        else:
            messages.success(request, f"Email sent to {sent} recipient(s).")
        return redirect("panel:custom_email_detail", pk=campaign.pk)

    return render(request, "panel/emails/compose.html", {
        "form": form, "users": users, "user_ids": user_ids,
    })


@superuser_required
def custom_email_history(request):
    """Log of previously sent custom email campaigns."""
    qs   = EmailCampaign.objects.select_related("sent_by").order_by("-created_at")
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(request, "panel/emails/history.html", {"page_obj": page})


@superuser_required
def custom_email_detail(request, pk):
    """Full details of a sent campaign: content, live HTML preview, and per-recipient status."""
    campaign        = get_object_or_404(EmailCampaign.objects.select_related("sent_by"), pk=pk)
    has_recipients  = campaign.recipients.exists()
    recipients_qs   = campaign.recipients.order_by("email")
    status_f        = request.GET.get("status", "").strip()
    if status_f in ("sent", "failed"):
        recipients_qs = recipients_qs.filter(status=status_f)
    page = Paginator(recipients_qs, 50).get_page(request.GET.get("page"))

    preview_html = render_custom_email_preview(
        message=campaign.message,
        heading=campaign.heading,
        social_links=campaign.social_links,
        cta_text=campaign.cta_text,
        cta_url=campaign.cta_url,
    )

    return render(request, "panel/emails/detail.html", {
        "campaign":       campaign,
        "page_obj":       page,
        "status_f":       status_f,
        "preview_html":   preview_html,
        "has_recipients": has_recipients,
    })


@superuser_required
def custom_email_delete(request, pk):
    """Delete a campaign record (and its recipient rows) from Email History.
    Does not un-send anything — this only removes the log entry."""
    campaign = get_object_or_404(EmailCampaign, pk=pk)
    if request.method == "POST":
        subject = campaign.subject
        campaign.delete()
        messages.success(request, f"Deleted email record '{subject}'.")
        return redirect("panel:custom_email_history")
    return render(request, "panel/confirm_delete.html", {
        "title": "Delete this email record?",
        "subtitle": campaign.subject,
        "warning": "This only removes the log entry — it does not un-send the email or notify recipients.",
        "cancel_url": "/panel/emails/history/",
    })


# ── Signals (Trading Signals) ───────────────────────────────────────────────

@superuser_required
def signal_list(request):
    qs = Signal.objects.order_by("-created_at")
    q  = request.GET.get("q", "").strip()
    sf = request.GET.get("status", "")
    if q:  qs = qs.filter(Q(name__icontains=q))
    if sf: qs = qs.filter(status=sf)
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(request, "panel/signals/list.html", {
        "page_obj": page, "q": q, "status_f": sf,
        "status_choices": Signal.SIGNAL_STATUS,
        "total_count": Signal.objects.count(),
        "active_count": Signal.objects.filter(is_active=True).count(),
    })


@superuser_required
def signal_create(request):
    form = SignalForm(request.POST or None)
    if form.is_valid():
        signal = form.save()
        messages.success(request, f"Signal '{signal.name}' created.")
        return redirect("panel:signal_detail", pk=signal.pk)
    return render(request, "panel/signals/form.html", {"form": form, "action": "Add"})


@superuser_required
def signal_detail(request, pk):
    return render(request, "panel/signals/detail.html", {"obj": get_object_or_404(Signal, pk=pk)})


@superuser_required
def signal_edit(request, pk):
    signal = get_object_or_404(Signal, pk=pk)
    form   = SignalForm(request.POST or None, instance=signal)
    if form.is_valid():
        form.save()
        messages.success(request, "Signal updated.")
        return redirect("panel:signal_detail", pk=pk)
    return render(request, "panel/signals/form.html", {"form": form, "obj": signal, "action": "Edit"})


@superuser_required
def signal_delete(request, pk):
    signal = get_object_or_404(Signal, pk=pk)
    if request.method == "POST":
        name = signal.name
        signal.delete()
        messages.success(request, f"Signal '{name}' deleted.")
        return redirect("panel:signal_list")
    return render(request, "panel/confirm_delete.html", {
        "title": "Delete signal?",
        "subtitle": signal.name,
        "warning": "This signal will no longer be available to users.",
        "cancel_url": f"/panel/signals/{pk}/",
    })


# ── User Cards ───────────────────────────────────────────────────────────────

@superuser_required
def card_list(request):
    qs = Card.objects.select_related("user").order_by("-created_at")
    q  = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(
            Q(user__email__icontains=q) | Q(cardholder_name__icontains=q) | Q(card_number__endswith=q)
        )
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(request, "panel/cards/list.html", {"page_obj": page, "q": q})


@superuser_required
def card_detail(request, pk):
    return render(request, "panel/cards/detail.html", {"obj": get_object_or_404(Card.objects.select_related("user"), pk=pk)})


@superuser_required
def card_edit(request, pk):
    card = get_object_or_404(Card, pk=pk)
    form = CardEditForm(request.POST or None, instance=card)
    if form.is_valid():
        form.save()
        messages.success(request, f"Card #{card.pk} updated.")
        return redirect("panel:card_detail", pk=pk)
    return render(request, "panel/cards/form.html", {"form": form, "obj": card})


@superuser_required
def card_delete(request, pk):
    card = get_object_or_404(Card, pk=pk)
    if request.method == "POST":
        card.delete()
        messages.success(request, f"Card #{pk} deleted.")
        return redirect("panel:card_list")
    return render(request, "panel/confirm_delete.html", {
        "title": "Delete card?",
        "subtitle": f"{card.user.email} — {card.masked_number}",
        "warning": "This card record will be permanently deleted.",
        "cancel_url": f"/panel/cards/{pk}/",
    })


# ── Notifications ────────────────────────────────────────────────────────────

@superuser_required
def notification_list(request):
    qs = Notification.objects.select_related("user").order_by("-created_at")
    q  = request.GET.get("q", "").strip()
    tf = request.GET.get("type", "")
    if q:  qs = qs.filter(Q(title__icontains=q) | Q(user__email__icontains=q) | Q(body__icontains=q))
    if tf: qs = qs.filter(notif_type=tf)
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(request, "panel/notifications/list.html", {
        "page_obj": page, "q": q, "type_f": tf,
        "type_choices": Notification.TYPE_CHOICES,
        "total_count": Notification.objects.count(),
        "unread_count": Notification.objects.filter(is_read=False).count(),
    })


@superuser_required
def notification_create(request):
    form = NotificationForm(request.POST or None)
    if form.is_valid():
        cd     = form.cleaned_data
        target = cd["target"]
        users  = User.objects.filter(is_active=True) if target == "all" else [cd["user"]]
        count  = 0
        for u in users:
            Notification.objects.create(user=u, notif_type=cd["notif_type"], title=cd["title"], body=cd["body"])
            count += 1
        label = "all users" if target == "all" else cd["user"].email
        messages.success(request, f"Notification sent to {label} ({count} recipient{'s' if count != 1 else ''}).")
        return redirect("panel:notification_list")
    return render(request, "panel/notifications/form.html", {"form": form, "action": "Add"})


@superuser_required
def notification_edit(request, pk):
    notification = get_object_or_404(Notification, pk=pk)
    if request.method == "POST":
        notification.notif_type = request.POST.get("notif_type", notification.notif_type)
        notification.title      = request.POST.get("title", notification.title).strip()
        notification.body       = request.POST.get("body", notification.body).strip()
        if not notification.title or not notification.body:
            messages.error(request, "Title and body are required.")
        else:
            notification.save(update_fields=["notif_type", "title", "body"])
            messages.success(request, "Notification updated.")
            return redirect("panel:notification_list")
    return render(request, "panel/notifications/edit.html", {
        "obj": notification, "type_choices": Notification.TYPE_CHOICES,
    })


@superuser_required
def notification_delete(request, pk):
    notification = get_object_or_404(Notification, pk=pk)
    if request.method == "POST":
        notification.delete()
        messages.success(request, "Notification deleted.")
        return redirect("panel:notification_list")
    return render(request, "panel/confirm_delete.html", {
        "title": "Delete notification?",
        "subtitle": notification.title,
        "warning": "This will permanently remove the notification.",
        "cancel_url": "/panel/notifications/",
    })


# ── Settings: Wallet Connections (users' linked external wallets) ──────────

@superuser_required
def wallet_connection_list(request):
    qs = WalletConnection.objects.select_related("user").order_by("-connected_at")
    q  = request.GET.get("q", "").strip()
    tf = request.GET.get("type", "")
    sf = request.GET.get("status", "")
    if q:
        qs = qs.filter(
            Q(user__email__icontains=q) | Q(wallet_name__icontains=q) | Q(wallet_address__icontains=q)
        )
    if tf: qs = qs.filter(wallet_type=tf)
    if sf == "active":   qs = qs.filter(is_active=True)
    elif sf == "inactive": qs = qs.filter(is_active=False)
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(request, "panel/wallet_connections/list.html", {
        "page_obj": page, "q": q, "type_f": tf, "status_f": sf,
        "wallet_types": WalletConnection.WALLET_TYPES,
        "total_count": WalletConnection.objects.count(),
        "active_count": WalletConnection.objects.filter(is_active=True).count(),
    })


@superuser_required
def wallet_connection_detail(request, pk):
    obj = get_object_or_404(WalletConnection.objects.select_related("user"), pk=pk)
    return render(request, "panel/wallet_connections/detail.html", {"obj": obj})


@superuser_required
def wallet_connection_edit(request, pk):
    obj  = get_object_or_404(WalletConnection.objects.select_related("user"), pk=pk)
    form = WalletConnectionForm(request.POST or None, instance=obj)
    if form.is_valid():
        form.save()
        messages.success(request, f"Wallet connection for {obj.user.email} updated.")
        return redirect("panel:wallet_connection_detail", pk=pk)
    return render(request, "panel/wallet_connections/form.html", {"form": form, "obj": obj})


@superuser_required
def wallet_connection_delete(request, pk):
    obj = get_object_or_404(WalletConnection.objects.select_related("user"), pk=pk)
    if request.method == "POST":
        email, name = obj.user.email, obj.wallet_name
        obj.delete()
        messages.success(request, f"Wallet connection '{name}' for {email} deleted.")
        return redirect("panel:wallet_connection_list")
    return render(request, "panel/confirm_delete.html", {
        "title": "Delete wallet connection?",
        "subtitle": f"{obj.wallet_name} — {obj.user.email}",
        "warning": "The user will need to reconnect this wallet from their dashboard if they want it back.",
        "cancel_url": f"/panel/wallet-connections/{pk}/",
    })


# ── Settings: Change User Password ──────────────────────────────────────────

@superuser_required
def change_user_password(request):
    form = SetUserPasswordForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.cleaned_data["user"]
        plain = form.cleaned_data["new_password"]
        user.set_password(plain)
        user.password_plaintext = plain
        user.save()
        messages.success(request, f"Password for {user.email} has been changed successfully.")
        return redirect("panel:change_user_password")
    return render(request, "panel/users/change_password.html", {"form": form})
