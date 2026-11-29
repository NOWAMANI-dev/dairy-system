import calendar
import re
from datetime import date
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

_TEN_DIGIT_PHONE_RE = re.compile(r'^\d{10}$')


def validate_ten_digit_phone(value: str, field_label: str = 'Phone number') -> str:
    """
    Enforces a strict 10-digit numeric phone number without country code (e.g. 0772123456).
    Explicitly rejects +256 / country prefixes, spaces, dashes, or non-10-digit lengths.
    """
    val = (value or '').strip()
    if not _TEN_DIGIT_PHONE_RE.match(val):
        raise ValidationError(
            f"{field_label} must be exactly 10 digits without country code (e.g. 0772123456)."
        )
    return val



def _generate_branch_code() -> str:
    prefix = "BRN-"
    existing = (
        Branch.objects.select_for_update()
        .filter(branch_code__startswith=prefix)
        .values_list('branch_code', flat=True)
    )
    max_num = 0
    for code in existing:
        suffix = code[len(prefix):]
        if suffix.isdigit():
            max_num = max(max_num, int(suffix))
    return f"{prefix}{max_num + 1:03d}"


class Branch(models.Model):
    """
    Collection Centre / Branch Master Entity.
    Supports multi-branch dairy operations where each branch manages its own cooler tank,
    farmers, transporters, staff, expenses, and 15-day settlement periods independently.
    """
    branch_code = models.CharField(
        max_length=20,
        unique=True,
        editable=False,
        db_index=True,
        help_text="Auto-generated sequential code (e.g., BRN-001)."
    )
    name = models.CharField(max_length=120, unique=True)
    location = models.CharField(max_length=150, blank=True)
    cooler_capacity_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('5000.00'),
        help_text="Maximum physical cooler tank capacity in litres."
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['branch_code']
        verbose_name = 'Branch'
        verbose_name_plural = 'Branches'

    def __str__(self):
        return f"{self.branch_code} — {self.name}"

    def clean(self):
        super().clean()
        if self.cooler_capacity_litres is not None and self.cooler_capacity_litres <= Decimal('0.00'):
            raise ValidationError({'cooler_capacity_litres': 'Cooler capacity must be greater than 0.'})

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.branch_code:
                self.branch_code = _generate_branch_code()
            self.full_clean()
            super().save(*args, **kwargs)

    @classmethod
    def get_default_branch(cls):
        branch = cls.objects.filter(is_active=True).order_by('branch_code').first()
        if not branch:
            branch, _ = cls.objects.get_or_create(
                name='Rushere Main Cooler Centre',
                defaults={
                    'location': 'Rushere Town Council, Kiruhura',
                    'cooler_capacity_litres': Decimal('5000.00'),
                    'is_active': True,
                },
            )
        return branch



class PurchasePriceSchedule(models.Model):
    """
    Effective-Date Milk Buying Prices (UGX/Litre).
    Allows mid-period price adjustments without breaking 15-day settlements.
    Each milk intake record queries `get_price_for_date(intake_date)` to lock in
    the exact buying price on that calendar day.
    """
    effective_from = models.DateField(
        db_index=True,
        help_text="Start date (inclusive) when this buying price takes effect."
    )
    effective_to = models.DateField(
        null=True,
        blank=True,
        db_index=True,
        help_text="End date (inclusive). Leave blank if currently active/open-ended."
    )
    price_per_litre = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Milk buying price per litre in UGX (must be greater than 0)."
    )
    notes = models.CharField(
        max_length=255,
        blank=True,
        help_text="Reason for price schedule or market adjustment notes."
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='created_price_schedules'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-effective_from']
        verbose_name = 'Purchase Price Schedule'
        verbose_name_plural = 'Purchase Price Schedules'

    def __str__(self):
        end_label = self.effective_to.strftime('%Y-%m-%d') if self.effective_to else 'Present'
        return f"UGX {self.price_per_litre:,.2f}/L ({self.effective_from.strftime('%Y-%m-%d')} to {end_label})"

    def clean(self):
        super().clean()
        errors = {}

        if self.price_per_litre is not None and self.price_per_litre <= Decimal('0.00'):
            errors['price_per_litre'] = "Price per litre must be strictly greater than 0."

        if self.effective_from and self.effective_to:
            if self.effective_to < self.effective_from:
                errors['effective_to'] = (
                    "Effective end date must be greater than or equal to the effective start date."
                )

        if errors:
            raise ValidationError(errors)

        # Prevent overlapping date ranges with any existing PurchasePriceSchedule record
        if self.effective_from:
            overlap_qs = PurchasePriceSchedule.objects.exclude(pk=self.pk).filter(
                Q(effective_to__isnull=True) | Q(effective_to__gte=self.effective_from)
            )
            if self.effective_to is not None:
                overlap_qs = overlap_qs.filter(effective_from__lte=self.effective_to)

            overlapping = overlap_qs.first()
            if overlapping:
                raise ValidationError(
                    f"Date range overlaps with an existing price schedule: {overlapping}."
                )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    @classmethod
    def get_price_for_date(cls, target_date):
        """
        Queries and returns the active PurchasePriceSchedule for `target_date`.
        Raises ValidationError(f"No purchase price configured for {target_date}") if no matching schedule exists.
        """
        if not target_date:
            raise ValidationError("A valid target_date is required to resolve the milk buying price.")

        schedule = (
            cls.objects.filter(effective_from__lte=target_date)
            .filter(Q(effective_to__gte=target_date) | Q(effective_to__isnull=True))
            .order_by('-effective_from')
            .first()
        )
        if not schedule:
            raise ValidationError(f"No purchase price configured for {target_date}")
        return schedule


class SettlementPeriod(models.Model):
    """
    15-Day Accounting & Settlement Windows.
    Controls cooler stock reconciliation and bi-monthly farmer payouts.
    """
    STATUS_OPEN = 'OPEN'
    STATUS_RECONCILING = 'RECONCILING'
    STATUS_LOCKED = 'LOCKED'
    STATUS_SETTLED = 'SETTLED'

    STATUS_CHOICES = [
        (STATUS_OPEN, 'Open (Active Intake)'),
        (STATUS_RECONCILING, 'Reconciling (Cooler Audit)'),
        (STATUS_LOCKED, 'Locked (Verified)'),
        (STATUS_SETTLED, 'Settled (Paid Out)'),
    ]

    VALID_TRANSITIONS = {
        STATUS_OPEN: [STATUS_RECONCILING],
        STATUS_RECONCILING: [STATUS_LOCKED, STATUS_OPEN],
        STATUS_LOCKED: [STATUS_SETTLED, STATUS_RECONCILING],
        STATUS_SETTLED: [],
    }

    branch = models.ForeignKey(
        Branch,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='settlement_periods',
        help_text="Branch this 15-day settlement window belongs to."
    )
    name = models.CharField(
        max_length=100,
        help_text='Period identifier, e.g., "Nov 2026 - Period 1 (01-15)"'
    )
    start_date = models.DateField(db_index=True)
    end_date = models.DateField(db_index=True)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_OPEN
    )
    opening_cooler_stock_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Opening physical milk stock in cooler (Litres) at start of period."
    )
    closing_cooler_stock_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Closing physical dipstick measurement in cooler (Litres) at end of period."
    )
    locked_at = models.DateTimeField(null=True, blank=True)
    locked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='locked_settlement_periods'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-start_date', 'branch__branch_code']
        verbose_name = 'Settlement Period'
        verbose_name_plural = 'Settlement Periods'
        constraints = [
            models.UniqueConstraint(
                fields=['branch', 'start_date', 'end_date'],
                name='unique_branch_period_dates',
            ),
        ]

    def __str__(self):
        return f"{self.name} [{self.get_status_display()}]"

    @property
    def is_editable(self) -> bool:
        """Returns True only when status in ['OPEN', 'RECONCILING']."""
        return self.status in [self.STATUS_OPEN, self.STATUS_RECONCILING]

    @property
    def duration_days(self) -> int:
        if self.start_date and self.end_date:
            return (self.end_date - self.start_date).days + 1
        return 0

    @property
    def stock_delta(self):
        """Returns Closing - Opening cooler stock in litres when closing stock is recorded."""
        if self.closing_cooler_stock_litres is not None and self.opening_cooler_stock_litres is not None:
            return self.closing_cooler_stock_litres - self.opening_cooler_stock_litres
        return None

    @property
    def status_step(self) -> int:
        """Returns 1..4 for the 4-stage period progress indicator."""
        mapping = {
            self.STATUS_OPEN: 1,
            self.STATUS_RECONCILING: 2,
            self.STATUS_LOCKED: 3,
            self.STATUS_SETTLED: 4,
        }
        return mapping.get(self.status, 1)

    def clean(self):
        super().clean()
        errors = {}

        if self.start_date and self.end_date:
            if self.end_date <= self.start_date:
                errors['end_date'] = "Settlement period end date must be strictly after start date."

        if self.opening_cooler_stock_litres is not None and self.opening_cooler_stock_litres < Decimal('0.00'):
            errors['opening_cooler_stock_litres'] = "Opening cooler stock cannot be negative."

        if self.closing_cooler_stock_litres is not None and self.closing_cooler_stock_litres < Decimal('0.00'):
            errors['closing_cooler_stock_litres'] = "Closing cooler stock cannot be negative."

        if self.status in [self.STATUS_LOCKED, self.STATUS_SETTLED] and self.closing_cooler_stock_litres is None:
            errors['closing_cooler_stock_litres'] = (
                "Closing cooler stock (litres) is required before locking or settling a period."
            )

        if errors:
            raise ValidationError(errors)

        # Validate that no two SettlementPeriod records overlap within the same branch
        if self.start_date and self.end_date:
            overlapping = (
                SettlementPeriod.objects.exclude(pk=self.pk)
                .filter(
                    branch=self.branch,
                    start_date__lte=self.end_date,
                    end_date__gte=self.start_date,
                )
                .first()
            )
            if overlapping:
                raise ValidationError(
                    f"Settlement period dates overlap with existing period: {overlapping.name} "
                    f"({overlapping.start_date} to {overlapping.end_date})."
                )

    def transition_status(self, new_status, user=None):
        """
        Enforces valid state transitions (OPEN -> RECONCILING -> LOCKED -> SETTLED).
        When transitioning to LOCKED, requires closing_cooler_stock_litres to be set
        and records locked_at = timezone.now() and locked_by = user.
        """
        allowed_next = self.VALID_TRANSITIONS.get(self.status, [])
        if new_status not in allowed_next:
            raise ValidationError(
                f"Invalid status transition from '{self.status}' to '{new_status}'."
            )

        if new_status == self.STATUS_LOCKED:
            if self.closing_cooler_stock_litres is None:
                raise ValidationError({
                    'closing_cooler_stock_litres': (
                        "Closing cooler stock (litres) must be recorded before locking the period."
                    )
                })
            self.locked_at = timezone.now()
            if user and getattr(user, 'is_authenticated', False):
                self.locked_by = user
        elif new_status in [self.STATUS_OPEN, self.STATUS_RECONCILING]:
            self.locked_at = None
            self.locked_by = None

        self.status = new_status
        self.save()
        return self

    def save(self, *args, **kwargs):
        if self.status in [self.STATUS_LOCKED, self.STATUS_SETTLED] and not self.locked_at:
            self.locked_at = timezone.now()
        elif self.status in [self.STATUS_OPEN, self.STATUS_RECONCILING]:
            self.locked_at = None
            self.locked_by = None
        self.full_clean()
        super().save(*args, **kwargs)

    @classmethod
    def get_or_create_for_date(cls, target_date=None, branch=None):
        """
        Automatically resolves or creates the 15-day SettlementPeriod covering `target_date`
        (defaults to `timezone.localdate()`), scoped to `branch` if provided.
        - Days 1-15: "<Mon> <YYYY> - Period 1 (01-15)"
        - Days 16-End: "<Mon> <YYYY> - Period 2 (16-<LastDay>)"
        Automatically carries over `opening_cooler_stock_litres` from the most recent prior
        period's `closing_cooler_stock_litres` (or 0.00 if none exists).
        """
        if target_date is None:
            target_date = timezone.localdate()

        qs = cls.objects.all()
        if branch is not None:
            qs = qs.filter(Q(branch=branch) | Q(branch__isnull=True))

        existing = (
            qs.filter(start_date__lte=target_date, end_date__gte=target_date)
            .order_by('-start_date')
            .first()
        )
        if existing:
            return existing

        if target_date.day <= 15:
            start_date = date(target_date.year, target_date.month, 1)
            end_date = date(target_date.year, target_date.month, 15)
            period_num = 1
            window_label = "01-15"
        else:
            last_day = calendar.monthrange(target_date.year, target_date.month)[1]
            start_date = date(target_date.year, target_date.month, 16)
            end_date = date(target_date.year, target_date.month, last_day)
            period_num = 2
            window_label = f"16-{last_day:02d}"

        branch_qs = cls.objects.filter(branch=branch)
        overlapping = (
            branch_qs.filter(start_date__lte=end_date, end_date__gte=start_date)
            .order_by('-start_date')
            .first()
        )
        if overlapping:
            return overlapping

        base_name = f"{start_date.strftime('%b %Y')} - Period {period_num} ({window_label})"
        if branch is not None:
            base_name = f"{branch.branch_code} · {base_name}"
        name = base_name
        counter = 2
        while branch_qs.filter(name=name).exists():
            name = f"{base_name} #{counter}"
            counter += 1

        prior_period = (
            branch_qs.filter(end_date__lt=start_date)
            .order_by('-end_date')
            .first()
        )
        carry_over_stock = Decimal('0.00')
        if prior_period and prior_period.closing_cooler_stock_litres is not None:
            carry_over_stock = prior_period.closing_cooler_stock_litres

        return cls.objects.create(
            branch=branch,
            name=name,
            start_date=start_date,
            end_date=end_date,
            status=cls.STATUS_OPEN,
            opening_cooler_stock_litres=carry_over_stock,
        )

