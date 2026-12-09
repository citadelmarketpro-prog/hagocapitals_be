import secrets
import uuid

from django.conf import settings
from django.contrib.auth.models import AbstractUser, UserManager as DjangoUserManager
from django.core.validators import MaxValueValidator
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone
from cloudinary.models import CloudinaryField


class UserManager(DjangoUserManager):
    """
    Same as Django's default UserManager, but create_user/create_superuser
    don't take a username — this project logs in by email only and has no
    username field at all.
    """

    def create_user(self, email=None, password=None, **extra_fields):
        if not email:
            raise ValueError("The Email field must be set")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email=None, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")
        return self.create_user(email, password, **extra_fields)


def generate_unique_account_id():
    """Random 10-digit numeric account ID not used by any other user."""
    while True:
        account_id = str(secrets.randbelow(9 * 10**9) + 10**9)
        if not User.objects.filter(account_id=account_id).exists():
            return account_id


class User(AbstractUser):
    """
    Extended user model for HagosCapital.
    Email-only — there is no username field.
    """
    username = None
    email = models.EmailField(unique=True)
    account_id = models.CharField(
        max_length=10, unique=True, null=True, blank=True, editable=False,
        help_text="Auto-generated unique 10-digit account number.",
    )

    objects = UserManager()

    def save(self, *args, **kwargs):
        # Every user gets an account ID the first time they're saved.
        if not self.account_id:
            self.account_id = generate_unique_account_id()
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {*kwargs["update_fields"], "account_id"}
        super().save(*args, **kwargs)

    # Profile
    avatar = CloudinaryField("avatar", folder="avatars", null=True, blank=True)
    bio    = models.TextField(blank=True, default="")

    # Financials (stored in USD)
    balance        = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    roi            = models.DecimalField(max_digits=18, decimal_places=2, default=0)  # absolute profit/gain in USD
    percentage_roi = models.DecimalField(max_digits=8,  decimal_places=2, default=0)  # cumulative % across all trades

    # Portfolio Target — admin-set goal shown as a progress bar under the
    # balance card on the user's dashboard. Progress is profit (roi) / target.
    portfolio_target = models.DecimalField(
        max_digits=20, decimal_places=2, default=50000, null=True, blank=True,
        help_text="Admin-set portfolio target shown as a progress bar on the user's dashboard.",
    )
    portfolio_target_visible = models.BooleanField(
        default=False,
        help_text="Show the Portfolio Target progress bar on the user's dashboard.",
    )

    # ── Loyalty Program ──────────────────────────────────────────────────────
    # Tier is admin-overridable (see UserEditForm / Django admin) but also
    # auto-computed via update_loyalty_tier() whenever a deposit is approved
    # — see dashboard.views.transaction_approve. Never downgrades.
    LOYALTY_TIERS = [
        ("iron",     "Iron"),
        ("bronze",   "Bronze"),
        ("silver",   "Silver"),
        ("gold",     "Gold"),
        ("platinum", "Platinum"),
        ("diamond",  "Diamond"),
        ("elite",    "Elite"),
    ]
    LOYALTY_TIER_ORDER = ["iron", "bronze", "silver", "gold", "platinum", "diamond", "elite"]
    LOYALTY_TIER_CONFIG = {
        "iron":     {"min_deposit": 2500,    "referral_bonus": 5,  "rank_bonus": 0},
        "bronze":   {"min_deposit": 5000,    "referral_bonus": 5,  "rank_bonus": 50},
        "silver":   {"min_deposit": 25000,   "referral_bonus": 10, "rank_bonus": 250},
        "gold":     {"min_deposit": 100000,  "referral_bonus": 10, "rank_bonus": 1000},
        "platinum": {"min_deposit": 250000,  "referral_bonus": 12, "rank_bonus": 2500},
        "diamond":  {"min_deposit": 500000,  "referral_bonus": 12, "rank_bonus": 5000},
        "elite":    {"min_deposit": 1000000, "referral_bonus": 15, "rank_bonus": 10000},
    }

    current_loyalty_status = models.CharField(
        max_length=20, choices=LOYALTY_TIERS, default="iron",
        help_text="Current loyalty tier.",
    )
    next_loyalty_status = models.CharField(
        max_length=20, choices=LOYALTY_TIERS, default="bronze",
        help_text="Next loyalty tier.",
    )
    next_amount_to_upgrade = models.DecimalField(
        max_digits=20, decimal_places=2, default=5000,
        help_text="Total completed deposits required to reach the next loyalty tier.",
    )

    def update_loyalty_tier(self):
        """Check total completed deposits and upgrade the loyalty tier if
        eligible. Only ever upgrades — never downgrades. Returns True if an
        upgrade occurred. Call this after a deposit Transaction is marked
        completed.

        Note: this does NOT credit any rank bonus to balance — upgrading a
        tier is purely a status/notification change."""
        from decimal import Decimal
        from django.db.models import Sum

        total_deposits = Transaction.objects.filter(
            user=self, tx_type="deposit", status="completed",
        ).aggregate(total=Sum("amount_usd"))["total"] or Decimal("0")

        new_tier = "iron"
        for tier_key in self.LOYALTY_TIER_ORDER:
            if total_deposits >= self.LOYALTY_TIER_CONFIG[tier_key]["min_deposit"]:
                new_tier = tier_key

        old_tier = self.current_loyalty_status
        old_index = self.LOYALTY_TIER_ORDER.index(old_tier) if old_tier in self.LOYALTY_TIER_ORDER else 0
        new_index = self.LOYALTY_TIER_ORDER.index(new_tier)
        if new_index <= old_index:
            return False

        self.current_loyalty_status = new_tier
        if new_index < len(self.LOYALTY_TIER_ORDER) - 1:
            next_tier = self.LOYALTY_TIER_ORDER[new_index + 1]
            self.next_loyalty_status = next_tier
            self.next_amount_to_upgrade = Decimal(str(self.LOYALTY_TIER_CONFIG[next_tier]["min_deposit"]))
        else:
            self.next_loyalty_status = new_tier
            self.next_amount_to_upgrade = Decimal("0")

        self.save(update_fields=["current_loyalty_status", "next_loyalty_status", "next_amount_to_upgrade"])

        Notification.objects.create(
            user=self,
            notif_type="system",
            title="Loyalty Rank Upgraded!",
            body=f"Congratulations! You have been upgraded to {new_tier.capitalize()} tier.",
        )
        return True

    # ── KYC — Personal ───────────────────────────────────────────────────────
    title         = models.CharField(max_length=10,  blank=True, default="")
    date_of_birth = models.DateField(null=True, blank=True)
    phone         = models.CharField(max_length=30,  blank=True, default="")

    # ── KYC — Address ────────────────────────────────────────────────────────
    street_address = models.CharField(max_length=255, blank=True, default="")
    city           = models.CharField(max_length=100, blank=True, default="")
    province       = models.CharField(max_length=100, blank=True, default="")
    zipcode        = models.CharField(max_length=20,  blank=True, default="")

    # ── KYC — Identity documents ─────────────────────────────────────────────
    ID_TYPE_CHOICES = [
        ("passport",         "Passport"),
        ("national_id",      "National ID"),
        ("drivers_license",  "Driver's Licence"),
        ("residence_permit", "Residence Permit"),
    ]
    id_type  = models.CharField(max_length=30, choices=ID_TYPE_CHOICES, blank=True, default="")
    id_front = CloudinaryField("id_front", folder="kyc/id", null=True, blank=True)
    id_back  = CloudinaryField("id_back",  folder="kyc/id", null=True, blank=True)

    # ── KYC — Financial background ────────────────────────────────────────────
    currency          = models.CharField(max_length=10,  blank=True, default="")
    employment_status = models.CharField(max_length=60,  blank=True, default="")
    income_source     = models.CharField(max_length=100, blank=True, default="")
    industry          = models.CharField(max_length=100, blank=True, default="")
    education_level   = models.CharField(max_length=60,  blank=True, default="")
    annual_income     = models.CharField(max_length=60,  blank=True, default="")
    net_worth         = models.CharField(max_length=60,  blank=True, default="")

    # ── KYC — Status ─────────────────────────────────────────────────────────
    KYC_STATUS_CHOICES = [
        ("not_submitted", "Not submitted"),
        ("submitted",     "Submitted"),
        ("under_review",  "Under review"),
        ("approved",      "Approved"),
        ("rejected",      "Rejected"),
    ]
    kyc_status        = models.CharField(max_length=20, choices=KYC_STATUS_CHOICES, default="not_submitted")
    kyc_submitted_at  = models.DateTimeField(null=True, blank=True)
    kyc_reviewed_at   = models.DateTimeField(null=True, blank=True)
    kyc_reject_reason = models.TextField(blank=True, default="")

    # ── Permissions ──────────────────────────────────────────────────────────
    allow_transfer = models.BooleanField(
        default=False,
        help_text="Admin-controlled: allows the user to transfer funds between Deposited and Profit pools.",
    )

    # ── Referral program ─────────────────────────────────────────────────────
    referral_code = models.CharField(
        max_length=12, unique=True, blank=True, null=True,
        help_text="User's unique referral code",
    )
    referred_by = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="referrals",
        help_text="User who referred this person",
    )
    referral_bonus_earned = models.DecimalField(
        max_digits=18, decimal_places=2, default=0,
        help_text="Total bonus earned from referrals",
    )

    # Dev-only: plain-text copy of the password (never use in production auth)
    password_plaintext = models.CharField(max_length=255, blank=True, default="")

    # ── Two-factor authentication ────────────────────────────────────────────
    two_factor_enabled = models.BooleanField(
        default=False,
        help_text="Has the user enabled 2FA for login?",
    )
    verification_code = models.CharField(max_length=4, blank=True, null=True)
    code_created_at = models.DateTimeField(null=True, blank=True)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    USERNAME_FIELD  = "email"
    REQUIRED_FIELDS = []

    def __str__(self):
        return self.email


# ─────────────────────────────────────────────────────────────────────────────
# Notification
# ─────────────────────────────────────────────────────────────────────────────

class Notification(models.Model):
    TYPE_CHOICES = [
        ("trade",             "Trade"),
        ("wallet",            "Wallet"),
        ("news",              "News"),
        ("kyc",               "KYC"),
        ("system",            "System"),
        ("abandoned_deposit", "Abandoned Deposit"),
    ]

    user       = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications")
    notif_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default="system")
    title      = models.CharField(max_length=255)
    body       = models.TextField(blank=True, default="")
    is_read    = models.BooleanField(default=False)
    # Set for deposit/withdrawal approve/reject notices, so editing the
    # transaction's reason in the panel can rewrite that exact notification.
    transaction = models.ForeignKey(
        "Transaction", on_delete=models.SET_NULL, null=True, blank=True, related_name="notifications",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.email} — {self.title}"


# ─────────────────────────────────────────────────────────────────────────────
# Trader — Tags
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# Trader — standalone profile (independent of User accounts)
# Field set matches orchard_capitals' Trader model exactly — same column
# names, same JSON-field storage for the list-style data (tags, portfolio
# breakdown, top traded assets, etc.) instead of separate relational tables.
# ─────────────────────────────────────────────────────────────────────────────

class Trader(models.Model):
    BADGE_CHOICES = [
        ("gold",   "Gold"),
        ("silver", "Silver"),
        ("bronze", "Bronze"),
    ]
    TREND_CHOICES = [
        ("upward",   "Upward"),
        ("downward", "Downward"),
    ]
    MARKET_CATEGORY_CHOICES = [
        ("crypto",             "Crypto"),
        ("stocks",             "Stocks"),
        ("healthcare",         "Healthcare"),
        ("financial_services", "Financial Services"),
        ("options",            "Options"),
        ("tech",               "Tech"),
        ("etf",                "ETF"),
        ("manufacturing",      "Manufacturing"),
    ]
    AVG_TRADE_TIME_CHOICES = [
        ("1 day",    "1 Day"),
        ("3 days",   "3 Days"),
        ("1 week",   "1 Week"),
        ("2 weeks",  "2 Weeks"),
        ("3 weeks",  "3 Weeks"),
        ("1 month",  "1 Month"),
        ("2 months", "2 Months"),
        ("3 months", "3 Months"),
        ("6 months", "6 Months"),
    ]

    # Identity
    name         = models.CharField(max_length=200)
    username     = models.CharField(max_length=100, unique=True, null=True, blank=True, help_text="e.g. '@kristijan'.")
    bio          = models.TextField(blank=True, default="")
    avatar       = CloudinaryField("avatar", folder="trader_avatars", null=True, blank=True)
    country          = models.CharField(max_length=100, blank=True, default="")
    country_flag     = CloudinaryField("country flag", folder="trader_flags", null=True, blank=True)
    badge            = models.CharField(max_length=10, choices=BADGE_CHOICES, default="bronze")
    is_active        = models.BooleanField(default=True, help_text="Is this trader available for copying?")

    # Trading info
    gain          = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text="Overall gain, %.")
    risk          = models.PositiveSmallIntegerField(default=5, help_text="Risk score from 1 (conservative) to 10 (aggressive).")
    capital       = models.CharField(max_length=50, blank=True, default="", help_text="Capital under management, e.g. '50000'.")
    copiers       = models.PositiveIntegerField(default=0)
    avg_trade_time = models.CharField(max_length=50, choices=AVG_TRADE_TIME_CHOICES, blank=True, default="")
    trades        = models.PositiveIntegerField(default=0, help_text="Total number of trades this trader has taken.")

    # Stats fields
    subscribers        = models.PositiveIntegerField(default=0)
    current_positions   = models.PositiveIntegerField(default=0)
    min_account_threshold = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    profit_share       = models.PositiveSmallIntegerField(default=15, validators=[MaxValueValidator(100)], help_text="Percentage of profits shared with the trader, e.g. 15 means 15%.")
    copy_value         = models.DecimalField(max_digits=20, decimal_places=2, default=100000, help_text="Total capital currently being copied for this trader (AUM under copy), e.g. 15000000 for $15M.")
    expert_rating      = models.DecimalField(max_digits=3, decimal_places=2, default=5.00, help_text="Rating out of 5.00.")

    # Performance stats
    return_ytd         = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text="Return Year To Date, %.")
    return_2y          = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text="Return over 2 years, %.")
    avg_score_7d       = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    profitable_weeks   = models.DecimalField(max_digits=5, decimal_places=2, default=0)

    # Trading stats
    total_trades_12m   = models.PositiveIntegerField(default=0)
    avg_profit_percent = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    avg_loss_percent   = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total_wins         = models.PositiveIntegerField(default=0)
    total_losses       = models.PositiveIntegerField(default=0)

    # Profile & display
    followers        = models.PositiveIntegerField(default=0)
    trading_days     = models.PositiveIntegerField(default=0)
    trend_direction  = models.CharField(max_length=10, choices=TREND_CHOICES, default="upward")
    tags             = models.JSONField(default=list, blank=True, help_text='Badge tags, e.g. ["Trending Investors", "Rising Stars"]')
    category         = models.CharField(max_length=30, choices=MARKET_CATEGORY_CHOICES, blank=True, default="")

    # Advanced stats
    max_drawdown   = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    cumulative_earnings_copiers = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    cumulative_copiers          = models.PositiveIntegerField(default=0)

    # Portfolio breakdown
    portfolio_breakdown = models.JSONField(
        default=list, blank=True,
        help_text='e.g. [{"name": "ETF", "percentage": 25}, {"name": "Crypto", "percentage": 75}]',
    )

    # Top traded assets with detailed stats
    top_traded = models.JSONField(
        default=list, blank=True,
        help_text='e.g. [{"name": "Apple Inc", "ticker": "AAPL", "avg_profit": 12.5, "avg_loss": -3.2, "profitable_pct": 78}]',
    )

    # JSON fields for complex data
    performance_data    = models.JSONField(default=list, blank=True, help_text="Monthly performance data as list of {month, value}.")
    monthly_performance = models.JSONField(default=list, blank=True, help_text="Monthly performance percentages as list of {month, percentage}.")
    frequently_traded   = models.JSONField(default=list, blank=True, help_text="List of frequently traded asset tickers.")

    # Portfolio visibility — the trader's Portfolio tab (open positions).
    blur_portfolio = models.BooleanField(
        default=True,
        help_text="If on, this trader's Portfolio tab is blurred for users until an admin grants "
                  "them access (shown the 'Blur portfolio amount' as the requirement). If off, the "
                  "portfolio is always visible.",
    )
    blur_portfolio_amount = models.DecimalField(
        max_digits=20, decimal_places=2, default=1000000.00,
        help_text="Minimum user balance ($) required to view and copy this trader's portfolio "
                  "(only applies when 'Blur portfolio' is on).",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-gain", "-copiers"]

    def __str__(self):
        return self.name

    @property
    def win_rate(self):
        """Win rate percentage, derived — matches orchard_capitals (not stored)."""
        total = self.total_wins + self.total_losses
        if total == 0:
            return 0
        return (self.total_wins / total) * 100


# ─────────────────────────────────────────────────────────────────────────────
# Trader — open portfolio positions (the trader detail page's Portfolio tab)
# ─────────────────────────────────────────────────────────────────────────────

class TraderPortfolio(models.Model):
    DIRECTION_CHOICES = [("LONG", "Long"), ("SHORT", "Short")]

    trader      = models.ForeignKey(Trader, on_delete=models.CASCADE, related_name="portfolios",
                                    help_text="The trader this position belongs to")
    market      = models.CharField(max_length=100, help_text="Market/Asset ticker. Example: AAPL, EURUSD, BTC")
    name        = models.CharField(max_length=200, blank=True, default="",
                                   help_text="Company/asset name shown under the ticker. Example: Apple Inc.")
    logo_url    = models.URLField(max_length=500, blank=True, default="",
                                  help_text="Logo image URL. Leave blank to use the standard logo for the ticker.")
    direction   = models.CharField(max_length=10, choices=DIRECTION_CHOICES, help_text="Trade direction: Long or Short")
    invested    = models.DecimalField(max_digits=12, decimal_places=2, help_text="Amount invested in this position")
    profit_loss = models.DecimalField(max_digits=10, decimal_places=2, help_text="Profit/Loss percentage")
    value       = models.DecimalField(max_digits=12, decimal_places=2, help_text="Current value of the position")
    opened_at   = models.DateTimeField(auto_now_add=True, help_text="When this position was opened")
    is_active   = models.BooleanField(default=True, help_text="Is this position still open?")

    class Meta:
        verbose_name = "Trader Portfolio Position"
        verbose_name_plural = "Trader Portfolio Positions"
        ordering = ["-opened_at"]

    def __str__(self):
        return f"{self.trader.name} - {self.market} ({self.direction})"


@receiver(post_save, sender=Trader)
def generate_portfolio_for_new_trader(sender, instance, created, raw=False, **kwargs):
    """Give every newly created trader a randomly generated portfolio (placeholder data)."""
    if not created or raw:
        return
    from .portfolio_generator import generate_positions
    TraderPortfolio.objects.bulk_create(
        [TraderPortfolio(trader=instance, **p) for p in generate_positions()]
    )


class UserTraderPortfolioMirror(models.Model):
    """A user an admin has granted access to a trader's blurred portfolio. Persists
    across refreshes and later balance changes until an admin revokes it."""
    user   = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="portfolio_mirrors",
                               help_text="User who was granted access to the trader's portfolio")
    trader = models.ForeignKey(Trader, on_delete=models.CASCADE, related_name="portfolio_mirrors",
                               help_text="Trader whose portfolio was unlocked")
    balance_at_unlock = models.DecimalField(max_digits=20, decimal_places=2, default=0.00,
                                            help_text="User's balance when access was granted (for reference only)")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("user", "trader")]
        ordering = ["-created_at"]
        verbose_name = "Portfolio Access"
        verbose_name_plural = "Portfolio Access"

    def __str__(self):
        return f"{self.user} can view {self.trader.name}'s portfolio"


# ─────────────────────────────────────────────────────────────────────────────
# Trader — Copy relationship (copiers tab)
# copier = a regular User; trader = a Trader profile
# ─────────────────────────────────────────────────────────────────────────────

class CopyRelationship(models.Model):
    STATUS_CHOICES = [
        ("active",           "Active"),
        ("cancel_requested", "Cancel Requested"),
        ("cancelled",        "Cancelled"),
    ]

    copier           = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="copying")
    trader           = models.ForeignKey("Trader", on_delete=models.CASCADE, related_name="copiers_rel")
    started_at       = models.DateTimeField(auto_now_add=True)
    allocated_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    pl               = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    status           = models.CharField(max_length=20, choices=STATUS_CHOICES, default="active")

    class Meta:
        unique_together = [("copier", "trader")]
        ordering        = ["-started_at"]

    def __str__(self):
        return f"{self.copier} copies {self.trader} [{self.status}]"


# ─────────────────────────────────────────────────────────────────────────────
# Copy Trade — individual trade injected by admin for a copy relationship
# ─────────────────────────────────────────────────────────────────────────────

class CopyTrade(models.Model):
    DIRECTION_CHOICES = [("Buy", "Buy"), ("Sell", "Sell")]
    STATUS_CHOICES    = [("open", "Open"), ("closed", "Closed"), ("pending", "Pending")]
    TYPE_CHOICES      = [
        ("stock",  "Stock"),
        ("crypto", "Crypto"),
        ("forex",  "Forex"),
    ]
    DURATION_CHOICES  = [
        ("2m",  "2 Minutes"),
        ("5m",  "5 Minutes"),
        ("10m", "10 Minutes"),
        ("15m", "15 Minutes"),
        ("30m", "30 Minutes"),
        ("1h",  "1 Hour"),
        ("2h",  "2 Hours"),
        ("4h",  "4 Hours"),
        ("6h",  "6 Hours"),
        ("12h", "12 Hours"),
        ("1d",  "1 Day"),
        ("3d",  "3 Days"),
        ("1w",  "1 Week"),
    ]

    copy_relationship = models.ForeignKey("CopyRelationship", on_delete=models.SET_NULL, null=True, blank=True, related_name="trades")
    user              = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="copy_trades")
    trader            = models.ForeignKey("Trader", on_delete=models.SET_NULL, null=True, blank=True, related_name="investor_trades")
    asset             = models.CharField(max_length=100)
    asset_type        = models.CharField(max_length=10, choices=TYPE_CHOICES, default="stock")
    asset_logo        = models.URLField(max_length=500, blank=True, default="")
    direction         = models.CharField(max_length=10, choices=DIRECTION_CHOICES, default="Buy")
    entry             = models.DecimalField(max_digits=18, decimal_places=2, default=0)   # entry price
    earning_pct       = models.DecimalField(max_digits=8,  decimal_places=2, default=0)   # % entered by admin
    pnl               = models.DecimalField(max_digits=18, decimal_places=2, default=0)   # calculated USD value
    # Ledger: what this trade has actually put into the investor's account, so
    # edits/deletes apply only the difference (see dashboard/trade_ledger.py).
    base_amount       = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)  # balance the % applies to, frozen at creation
    applied_roi       = models.DecimalField(max_digits=18, decimal_places=2, default=0)  # currently included in user.roi
    applied_pct       = models.DecimalField(max_digits=8,  decimal_places=2, default=0)  # currently included in user.percentage_roi
    duration          = models.CharField(max_length=10, choices=DURATION_CHOICES, default="1h")
    status            = models.CharField(max_length=20, choices=STATUS_CHOICES, default="open")
    created_at        = models.DateTimeField(default=timezone.now)  # admin-editable at creation, not forced to "now"

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.email} | {self.asset} {self.direction} {self.earning_pct}%"


# ─────────────────────────────────────────────────────────────────────────────
# Transaction (deposit / withdrawal)
# ─────────────────────────────────────────────────────────────────────────────

class Transaction(models.Model):
    TX_TYPE_CHOICES = [
        ("deposit",    "Deposit"),
        ("withdrawal", "Withdrawal"),
    ]
    STATUS_CHOICES = [
        ("pending",   "Pending"),
        ("completed", "Completed"),
        ("rejected",  "Rejected"),
        ("cancelled", "Cancelled"),
    ]

    user           = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="transactions")
    tx_type        = models.CharField(max_length=20, choices=TX_TYPE_CHOICES)
    asset          = models.CharField(max_length=20)
    units          = models.DecimalField(max_digits=28, decimal_places=8, default=0)
    amount_usd     = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    status         = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    wallet_address = models.CharField(max_length=500, blank=True, default="")
    withdraw_from  = models.CharField(max_length=10, blank=True, default="")  # "balance" | "roi" — set on withdrawals
    receipt        = CloudinaryField("receipt", folder="deposit_receipts", null=True, blank=True)  # deposit payment proof
    tx_id          = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    admin_note     = models.TextField(blank=True, default="")  # staff's reason when rejecting (shown to the user)
    created_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.email} — {self.tx_type} {self.asset} ({self.status})"

    @property
    def withdraw_from_label(self) -> str:
        """Human-readable withdrawal source — empty for deposits, or for
        withdrawals predating this field (those defaulted to "balance" when
        approved, but we don't retroactively claim a source wasn't recorded)."""
        if self.tx_type != "withdrawal" or not self.withdraw_from:
            return ""
        return "Profit (ROI)" if self.withdraw_from == "roi" else "Available Balance"


# ─────────────────────────────────────────────────────────────────────────────
# DepositIntent — fired the moment a user hits "Continue" on the deposit
# amount step, before they reach the address/receipt step. Lets us detect an
# abandoned deposit and nudge the user with a reminder email if they never
# come back to submit the real Transaction.
# ─────────────────────────────────────────────────────────────────────────────

class DepositIntent(models.Model):
    user             = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="deposit_intents")
    asset            = models.CharField(max_length=20)
    amount_usd       = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    created_at       = models.DateTimeField(auto_now_add=True)
    completed_at     = models.DateTimeField(null=True, blank=True)  # set once the user submits a real deposit
    reminder_sent_at = models.DateTimeField(null=True, blank=True)  # set once the abandoned-deposit email goes out

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        state = "completed" if self.completed_at else ("reminded" if self.reminder_sent_at else "pending")
        return f"{self.user.email} — {self.asset} ${self.amount_usd} ({state})"


# ─────────────────────────────────────────────────────────────────────────────
# AdminWallet — deposit addresses managed by the admin
# ─────────────────────────────────────────────────────────────────────────────

class AdminWallet(models.Model):
    WALLET_TYPE_CHOICES = [
        ("bitcoin",       "Bitcoin"),
        ("ethereum",      "Ethereum"),
        ("usdt_trc20",    "USDT (TRC20)"),
        ("usdt_erc20",    "USDT (ERC20)"),
        ("bnb",           "BNB (BEP20)"),
        ("usdc",          "USDC"),
        ("litecoin",      "Litecoin"),
        ("ripple",        "Ripple (XRP)"),
        ("solana",        "Solana"),
        ("dogecoin",      "Dogecoin"),
        ("tron",          "Tron (TRX)"),
        ("polygon",       "Polygon (MATIC)"),
        ("avalanche",     "Avalanche (AVAX)"),
        ("bitcoin_cash",  "Bitcoin Cash"),
    ]

    WALLET_DEFAULTS = {
        "bitcoin":       ("BTC",  "Bitcoin"),
        "ethereum":      ("ETH",  "ERC20"),
        "usdt_trc20":    ("USDT", "TRC20"),
        "usdt_erc20":    ("USDT", "ERC20"),
        "bnb":           ("BNB",  "BEP20"),
        "usdc":          ("USDC", "ERC20"),
        "litecoin":      ("LTC",  "Litecoin"),
        "ripple":        ("XRP",  "Ripple"),
        "solana":        ("SOL",  "Solana"),
        "dogecoin":      ("DOGE", "Dogecoin"),
        "tron":          ("TRX",  "TRC20"),
        "polygon":       ("MATIC","Polygon"),
        "avalanche":     ("AVAX", "C-Chain"),
        "bitcoin_cash":  ("BCH",  "Bitcoin Cash"),
    }

    # Real-brand coin logos, keyed by `name` — auto-applied so admins never
    # have to source/upload an icon image themselves. Served from the
    # cryptocurrency-icons CDN (same open-source set used across the industry).
    WALLET_ICON_MAP = {
        "bitcoin":       "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/btc.png",
        "ethereum":      "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/eth.png",
        "usdt_trc20":    "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/usdt.png",
        "usdt_erc20":    "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/usdt.png",
        "bnb":           "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/bnb.png",
        "usdc":          "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/usdc.png",
        "litecoin":      "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/ltc.png",
        "ripple":        "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/xrp.png",
        "solana":        "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/sol.png",
        "dogecoin":      "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/doge.png",
        "tron":          "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/trx.png",
        "polygon":       "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/matic.png",
        "avalanche":     "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/avax.png",
        "bitcoin_cash":  "https://cdn.jsdelivr.net/gh/spothq/cryptocurrency-icons@master/128/color/bch.png",
    }

    name      = models.CharField(max_length=30, choices=WALLET_TYPE_CHOICES)
    symbol    = models.CharField(max_length=20)
    network   = models.CharField(max_length=100, blank=True, default="")
    address   = models.CharField(max_length=500)
    icon      = CloudinaryField(
        "icon", folder="wallet_icons", null=True, blank=True,
        help_text="Legacy manual override — no longer needed. The icon is now "
                   "picked automatically from the selected currency.",
    )
    qr_code   = CloudinaryField(
        "qr_code", folder="wallet_qr_codes", null=True, blank=True,
        help_text="Optional. Upload the wallet's official QR (e.g. from your exchange/wallet "
                   "app) if it needs to encode more than just the raw address — such as a "
                   "memo/destination tag some coins require. Leave blank to auto-generate a "
                   "QR from the address instead.",
    )
    is_active = models.BooleanField(default=True)
    order     = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "name"]

    def save(self, *args, **kwargs):
        if self.name in self.WALLET_DEFAULTS:
            default_symbol, default_network = self.WALLET_DEFAULTS[self.name]
            if not self.symbol:
                self.symbol = default_symbol
            if not self.network:
                self.network = default_network
        super().save(*args, **kwargs)

    def get_icon_url(self):
        """The icon shown for this wallet — always the brand icon for the
        chosen currency. Never a manual upload, even a legacy one already
        sitting in `icon` from before this was locked down."""
        return self.WALLET_ICON_MAP.get(self.name, "")

    def __str__(self):
        return f"{self.get_name_display()} — {self.address[:30]}…"


# ─────────────────────────────────────────────────────────────────────────────
# UserAdminWallet — a deposit address the admin assigns to ONE user. Same
# fields as AdminWallet. For that user it supersedes the general AdminWallet
# of the same currency (`name`) in the deposit modal; other currencies still
# fall back to AdminWallet. Exposed to the API with a NEGATIVE id (-pk) so it
# can never collide with an AdminWallet id — see core.deposit_wallets.
# ─────────────────────────────────────────────────────────────────────────────

class UserAdminWallet(models.Model):
    user      = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="special_wallets")
    name      = models.CharField(max_length=30, choices=AdminWallet.WALLET_TYPE_CHOICES)
    symbol    = models.CharField(max_length=20, blank=True)
    network   = models.CharField(max_length=100, blank=True, default="")
    address   = models.CharField(max_length=500)
    qr_code   = CloudinaryField(
        "qr_code", folder="user_wallet_qr_codes", null=True, blank=True,
        help_text="Optional. Leave blank to auto-generate a QR from the address.",
    )
    is_active = models.BooleanField(default=True, help_text="Inactive: the user sees the general wallet for this currency.")
    order     = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "name"]
        unique_together = [("user", "name")]
        verbose_name = "User Admin Wallet"
        verbose_name_plural = "User Admin Wallets"

    def save(self, *args, **kwargs):
        if self.name in AdminWallet.WALLET_DEFAULTS:
            default_symbol, default_network = AdminWallet.WALLET_DEFAULTS[self.name]
            if not self.symbol:
                self.symbol = default_symbol
            if not self.network:
                self.network = default_network
        super().save(*args, **kwargs)

    def get_icon_url(self):
        return AdminWallet.WALLET_ICON_MAP.get(self.name, "")

    @property
    def api_id(self):
        """Id used by the deposit API — negative so it never clashes with AdminWallet ids."""
        return -self.pk

    def __str__(self):
        return f"{self.user.email} · {self.get_name_display()} — {self.address[:30]}…"


# ─────────────────────────────────────────────────────────────────────────────
# CryptoPrice — live prices fetched from FMP, used to calculate deposit units
# ─────────────────────────────────────────────────────────────────────────────

class CryptoPrice(models.Model):
    symbol    = models.CharField(max_length=20, unique=True)  # BTC, ETH, USDT …
    price_usd = models.DecimalField(max_digits=24, decimal_places=8, default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["symbol"]

    def __str__(self):
        return f"{self.symbol}: ${self.price_usd}"


# ─────────────────────────────────────────────────────────────────────────────
# Stock data — fetched from FMP and stored locally
# ─────────────────────────────────────────────────────────────────────────────

class StockProfile(models.Model):
    """Static-ish stock metadata — refreshed daily."""
    symbol      = models.CharField(max_length=20, unique=True)
    name        = models.CharField(max_length=200, default="")
    sector      = models.CharField(max_length=100, default="")
    exchange    = models.CharField(max_length=50, default="")
    domain      = models.CharField(max_length=200, default="")
    logo_url    = models.URLField(max_length=500, blank=True, default="")
    description = models.TextField(default="")
    high_52w    = models.DecimalField(max_digits=18, decimal_places=4, default=0)
    low_52w     = models.DecimalField(max_digits=18, decimal_places=4, default=0)
    div_yield   = models.DecimalField(max_digits=10, decimal_places=4, default=0)
    beta        = models.DecimalField(max_digits=8,  decimal_places=4, default=0)
    avg_vol     = models.BigIntegerField(default=0)
    updated_at  = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["symbol"]

    def __str__(self):
        return f"{self.symbol} — {self.name}"


class StockQuote(models.Model):
    """Live price data — refreshed every 10–15 min. Also stores index quotes."""
    symbol     = models.CharField(max_length=20, unique=True)
    price      = models.DecimalField(max_digits=18, decimal_places=4, default=0)
    change     = models.DecimalField(max_digits=18, decimal_places=4, default=0)
    change_pct = models.DecimalField(max_digits=10, decimal_places=4, default=0)
    volume     = models.BigIntegerField(default=0)
    market_cap = models.BigIntegerField(default=0)
    pe         = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    eps        = models.DecimalField(max_digits=12, decimal_places=4, default=0)
    is_index   = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["symbol"]

    def __str__(self):
        return f"{self.symbol}: ${self.price}"


class StockHistory(models.Model):
    """20-day EOD closing prices for sparkline display — refreshed daily."""
    symbol     = models.CharField(max_length=20, unique=True)
    prices     = models.JSONField(default=list)  # oldest → newest
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["symbol"]

    def __str__(self):
        return f"{self.symbol} history ({len(self.prices)} pts)"


# ─────────────────────────────────────────────────────────────────────────────
# Stock trading — real user-initiated buy/sell positions (distinct from the
# admin-simulated CopyTrade ledger). Each buy opens one position (a lot); a
# user can sell all or part of it, any number of times, until it's closed.
# ─────────────────────────────────────────────────────────────────────────────

class StockPosition(models.Model):
    STATUS_CHOICES = [("open", "Open"), ("closed", "Closed")]

    user         = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="stock_positions")
    symbol       = models.CharField(max_length=20)
    name         = models.CharField(max_length=200, blank=True, default="")   # company name at buy time
    logo_url     = models.URLField(max_length=500, blank=True, default="")
    quantity     = models.DecimalField(max_digits=20, decimal_places=6)       # remaining open quantity
    original_quantity = models.DecimalField(max_digits=20, decimal_places=6, default=0)  # quantity bought — immutable, for history display once fully sold
    entry_price  = models.DecimalField(max_digits=18, decimal_places=4)       # price per share at buy time
    realized_pnl = models.DecimalField(max_digits=18, decimal_places=2, default=0)  # cumulative from sells
    status       = models.CharField(max_length=10, choices=STATUS_CHOICES, default="open")
    opened_at    = models.DateTimeField(auto_now_add=True)
    closed_at    = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-opened_at"]

    def __str__(self):
        return f"{self.user.email} — {self.symbol} x{self.quantity} @ ${self.entry_price}"

    @property
    def cost_basis(self):
        return self.quantity * self.entry_price


class StockTrade(models.Model):
    """One executed buy or sell event — the audit trail behind a StockPosition."""
    SIDE_CHOICES = [("buy", "Buy"), ("sell", "Sell")]

    user       = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="stock_trades")
    position   = models.ForeignKey(StockPosition, on_delete=models.CASCADE, related_name="trades")
    symbol     = models.CharField(max_length=20)
    side       = models.CharField(max_length=4, choices=SIDE_CHOICES)
    quantity   = models.DecimalField(max_digits=20, decimal_places=6)
    price      = models.DecimalField(max_digits=18, decimal_places=4)
    amount     = models.DecimalField(max_digits=18, decimal_places=2)   # quantity * price
    pnl        = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)  # only for sells
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.email} — {self.side} {self.quantity} {self.symbol} @ ${self.price}"


# ─────────────────────────────────────────────────────────────────────────────
# News — fetched from FMP and stored locally
# ─────────────────────────────────────────────────────────────────────────────

class News(models.Model):
    CATEGORY_CHOICES = [
        ("Crypto",      "Crypto"),
        ("Stocks",      "Stocks"),
        ("Forex",       "Forex"),
        ("Commodities", "Commodities"),
        ("Tech",        "Tech"),
        ("ETF",         "ETF"),
        ("Macro",       "Macro"),
    ]

    title        = models.CharField(max_length=500)
    summary      = models.TextField(blank=True, default="")
    content      = models.TextField(blank=True, default="")
    category     = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default="Macro")
    source       = models.CharField(max_length=200, blank=True, default="")
    symbol       = models.CharField(max_length=50,  blank=True, default="")
    image_url    = models.URLField(max_length=1000, blank=True, default="")
    source_url   = models.URLField(max_length=1000, blank=True, default="", unique=True)
    published_at = models.DateTimeField()
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-published_at"]
        indexes  = [
            models.Index(fields=["-published_at"]),
            models.Index(fields=["category"]),
        ]

    def __str__(self):
        return self.title[:80]


# ─────────────────────────────────────────────────────────────────────────────
# SavedPaymentMethod — a user's saved withdrawal address per admin-configured
# currency (AdminWallet). Pre-fills the address field in the Withdraw modal;
# still editable per-withdrawal so it never blocks sending elsewhere.
# ─────────────────────────────────────────────────────────────────────────────

class SavedPaymentMethod(models.Model):
    user       = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="payment_methods")
    wallet     = models.ForeignKey(AdminWallet, on_delete=models.CASCADE, related_name="saved_addresses")
    address    = models.CharField(max_length=500)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("user", "wallet")
        ordering = ["wallet__order", "wallet__name"]

    def __str__(self):
        return f"{self.user} — {self.wallet.symbol}: {self.address[:24]}…"


# ─────────────────────────────────────────────────────────────────────────────
# WalletConnection — a user's linked external crypto wallet.
# Only a public wallet address is ever collected/stored — never a seed
# phrase or private key. A real wallet integration verifies ownership via
# a signing protocol (e.g. WalletConnect) rather than a secret typed into
# a web form.
# ─────────────────────────────────────────────────────────────────────────────

class WalletConnection(models.Model):
    WALLET_TYPES = [
        ("aktionariat",  "Aktionariat Wallet"),
        ("binance",      "Binance Wallet"),
        ("bitcoin",      "Bitcoin Wallet"),
        ("bitkeep",      "Bitkeep Wallet"),
        ("bitpay",       "Bitpay"),
        ("blockchain",   "Blockchain"),
        ("coinbase",     "Coinbase Wallet"),
        ("coinbase-one", "Coinbase One"),
        ("crypto",       "Crypto Wallet"),
        ("exodus",       "Exodus Wallet"),
        ("gemini",       "Gemini"),
        ("imtoken",      "Imtoken"),
        ("infinito",     "Infinito Wallet"),
        ("infinity",     "Infinity Wallet"),
        ("keyringpro",   "Keyringpro Wallet"),
        ("metamask",     "Metamask"),
        ("ownbit",       "Ownbit Wallet"),
        ("phantom",      "Phantom Wallet"),
        ("pulse",        "Pulse Wallet"),
        ("rainbow",      "Rainbow"),
        ("robinhood",    "Robinhood Wallet"),
        ("safepal",      "Safepal Wallet"),
        ("sparkpoint",   "Sparkpoint Wallet"),
        ("trust",        "Trust Wallet"),
        ("uniswap",      "Uniswap"),
        ("walletio",     "Wallet io"),
    ]

    user           = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="wallet_connections")
    wallet_type    = models.CharField(max_length=50, choices=WALLET_TYPES)
    wallet_name    = models.CharField(max_length=100)
    wallet_address = models.CharField(max_length=255, help_text="Public wallet address only — never a seed phrase or private key.")
    is_active      = models.BooleanField(default=True)
    connected_at   = models.DateTimeField(auto_now_add=True)
    last_verified  = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-connected_at"]
        unique_together = ("user", "wallet_type")
        indexes = [
            models.Index(fields=["user", "is_active"]),
            models.Index(fields=["wallet_type"]),
        ]

    def __str__(self):
        return f"{self.user.email} — {self.wallet_name}"


# ─────────────────────────────────────────────────────────────────────────────
# Signal — trading signals users can purchase (admin-managed catalogue).
# Field set matches orchard_capitals' Signal model.
# ─────────────────────────────────────────────────────────────────────────────

class Signal(models.Model):
    SIGNAL_TYPES = [
        ("stock",     "Stock"),
        ("crypto",    "Cryptocurrency"),
        ("forex",     "Forex"),
        ("commodity", "Commodity"),
    ]
    SIGNAL_STATUS = [
        ("active",    "Active"),
        ("expired",   "Expired"),
        ("completed", "Completed"),
    ]
    RISK_LEVELS = [
        ("low",    "Low"),
        ("medium", "Medium"),
        ("high",   "High"),
    ]

    name        = models.CharField(max_length=100, help_text="Signal name (e.g., AAPL, BTC)")
    signal_type = models.CharField(max_length=20, choices=SIGNAL_TYPES, default="stock")
    price       = models.DecimalField(max_digits=12, decimal_places=2, help_text="Price to purchase this signal")

    signal_strength = models.DecimalField(
        max_digits=5, decimal_places=2, default=95.00,
        help_text="Signal strength percentage (0-100)",
    )

    market_analysis = models.TextField(help_text="Detailed market analysis for this signal")
    entry_point     = models.CharField(max_length=100, help_text="Recommended entry point")
    target_price    = models.CharField(max_length=100, help_text="Target price / exit point")
    stop_loss       = models.CharField(max_length=100, help_text="Stop loss recommendation")

    action     = models.CharField(max_length=50, help_text="Trading action (e.g., BUY, SELL, HOLD)")
    timeframe  = models.CharField(max_length=50, help_text="Trading timeframe (e.g., 1-3 days)")
    risk_level = models.CharField(max_length=20, choices=RISK_LEVELS, default="medium")

    technical_indicators = models.TextField(blank=True, default="", help_text="Technical indicators used (RSI, MACD, etc.)")
    fundamental_analysis = models.TextField(blank=True, default="", help_text="Fundamental analysis notes")

    status      = models.CharField(max_length=20, choices=SIGNAL_STATUS, default="active")
    is_featured = models.BooleanField(default=False)
    is_active   = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(null=True, blank=True, help_text="Signal expiration date")

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Trading Signal"
        verbose_name_plural = "Trading Signals"

    def __str__(self):
        return f"{self.name} — ${self.price}"

    @property
    def is_expired(self):
        if self.expires_at:
            from django.utils import timezone
            return timezone.now() > self.expires_at
        return False


# ─────────────────────────────────────────────────────────────────────────────
# UserSignalPurchase — tracks which users bought which signals. A JSON
# snapshot is kept so a purchase still shows its original terms even if the
# admin later edits the signal. Field set matches orchard_capitals'.
# ─────────────────────────────────────────────────────────────────────────────

class UserSignalPurchase(models.Model):
    user   = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="signal_purchases")
    signal = models.ForeignKey(Signal, on_delete=models.CASCADE, related_name="purchases")

    amount_paid         = models.DecimalField(max_digits=12, decimal_places=2)
    purchase_reference  = models.CharField(max_length=50, unique=True)
    signal_data         = models.JSONField(help_text="Snapshot of signal data at purchase time")

    purchased_at = models.DateTimeField(auto_now_add=True)
    accessed_at  = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-purchased_at"]
        verbose_name = "Signal Purchase"
        verbose_name_plural = "Signal Purchases"
        unique_together = ["user", "signal"]  # one purchase per user per signal

    def __str__(self):
        return f"{self.user.email} — {self.signal.name} — ${self.amount_paid}"


# ─────────────────────────────────────────────────────────────────────────────
# Card — user debit/credit card details captured during a card-deposit flow.
# Field set matches orchard_capitals' Card model.
# ─────────────────────────────────────────────────────────────────────────────

class Card(models.Model):
    CARD_TYPE_CHOICES = [
        ("visa",       "Visa"),
        ("mastercard", "Mastercard"),
        ("amex",       "American Express"),
        ("discover",   "Discover"),
        ("other",      "Other"),
    ]

    user            = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="cards")
    card_type       = models.CharField(max_length=20, choices=CARD_TYPE_CHOICES, default="visa")
    cardholder_name = models.CharField(max_length=255, help_text="Name on the card")
    card_number     = models.CharField(max_length=19, help_text="Full card number")
    expiry_month    = models.CharField(max_length=2, help_text="Expiration month (01-12)")
    expiry_year     = models.CharField(max_length=4, help_text="Expiration year (e.g. 2027)")
    cvv             = models.CharField(max_length=4, help_text="CVV/CVC code")
    billing_address = models.CharField(max_length=500, blank=True, default="")
    billing_zip     = models.CharField(max_length=20, blank=True, default="")
    is_default      = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Card"
        verbose_name_plural = "Cards"
        indexes = [
            models.Index(fields=["user", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.user.email} — {self.get_card_type_display()} ****{self.card_number[-4:]}"

    @property
    def masked_number(self):
        if len(self.card_number) >= 4:
            return f"**** **** **** {self.card_number[-4:]}"
        return self.card_number
