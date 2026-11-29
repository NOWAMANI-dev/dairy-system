"""
Phase 4 — Finance Part 1
  Module 4: Farmer Advances (issuance & balance tracking)
  Module 5: Advance Repayments, 15-Day Farmer Settlements & Payouts
"""
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core.models import validate_ten_digit_phone
from apps.inventory.models import _generate_next_inventory_code

ZERO = Decimal('0.00')
CENT = Decimal('0.01')


def _q(value) -> Decimal:
    return (Decimal(str(value)) if value is not None else ZERO).quantize(CENT)


# ---------------------------------------------------------------------------
# Module 4: Farmer Advances
# ---------------------------------------------------------------------------

class FarmerAdvance(models.Model):
    STATUS_ACTIVE = 'ACTIVE'
    STATUS_PARTIAL = 'PARTIALLY_RECOVERED'
    STATUS_RECOVERED = 'FULLY_RECOVERED'
    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Active'),
        (STATUS_PARTIAL, 'Partially Recovered'),
        (STATUS_RECOVERED, 'Fully Recovered'),
    ]

    METHOD_CASH = 'CASH'
    METHOD_MOBILE_MONEY = 'MOBILE_MONEY'
    METHOD_CHOICES = [
        (METHOD_CASH, 'Cash'),
        (METHOD_MOBILE_MONEY, 'Mobile Money'),
    ]

    advance_no = models.CharField(max_length=25, unique=True, editable=False, db_index=True)
    farmer = models.ForeignKey('partners.Farmer', on_delete=models.PROTECT, related_name='advances')
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='farmer_advances',
    )
    issue_date = models.DateField(default=timezone.localdate, db_index=True)
    principal_amount = models.DecimalField(max_digits=12, decimal_places=2)
    amount_recovered = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO, editable=False)
    outstanding_balance = models.DecimalField(max_digits=12, decimal_places=2, editable=False, default=ZERO)
    payment_method = models.CharField(max_length=20, choices=METHOD_CHOICES, default=METHOD_CASH)
    reference_no = models.CharField(max_length=100, blank=True)
    reason_notes = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=25, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True)
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-issue_date', '-advance_no']
        verbose_name = 'Farmer Advance'
        verbose_name_plural = 'Farmer Advances'

    def __str__(self):
        return f"{self.advance_no} — {self.farmer.full_name} (UGX {self.principal_amount:,.0f})"

    def _apply_derived_fields(self):
        self.amount_recovered = _q(self.amount_recovered)
        self.outstanding_balance = _q(_q(self.principal_amount) - self.amount_recovered)
        if self.amount_recovered <= ZERO:
            self.status = self.STATUS_ACTIVE
        elif self.outstanding_balance <= ZERO:
            self.status = self.STATUS_RECOVERED
        else:
            self.status = self.STATUS_PARTIAL

    def clean(self):
        super().clean()
        errors = {}
        if self.principal_amount is None or self.principal_amount <= ZERO:
            errors['principal_amount'] = "Advance principal amount must be strictly greater than 0."
        elif _q(self.amount_recovered) > _q(self.principal_amount):
            errors['principal_amount'] = (
                f"Principal cannot be lower than the UGX {self.amount_recovered:,.0f} already recovered."
            )
        if self.farmer_id and self.pk is None and self.farmer.status != self.farmer.STATUS_ACTIVE:
            errors['farmer'] = (
                f"Cannot issue an advance to {self.farmer.full_name} because the farmer is "
                f"{self.farmer.get_status_display()}."
            )
        if errors:
            raise ValidationError(errors)

    def recalculate_balance(self, save=True):
        """Sums linked repayments and refreshes amount_recovered, outstanding_balance and status."""
        total = self.repayments.aggregate(total=Sum('amount_repaid')).get('total') if self.pk else None
        self.amount_recovered = _q(total)
        if self.amount_recovered > _q(self.principal_amount):
            raise ValidationError(
                f"Recovered amount (UGX {self.amount_recovered:,.2f}) cannot exceed the advance "
                f"principal (UGX {self.principal_amount:,.2f}) on {self.advance_no}."
            )
        self._apply_derived_fields()
        if save and self.pk:
            super().save(update_fields=['amount_recovered', 'outstanding_balance', 'status'])
        return self

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.advance_no:
                self.advance_no = _generate_next_inventory_code(FarmerAdvance, 'advance_no', 'ADV', digits=4)
            if self.farmer_id and self.branch_id is None and self.farmer.branch_id:
                self.branch_id = self.farmer.branch_id
            self._apply_derived_fields()
            self.full_clean()
            super().save(*args, **kwargs)


# ---------------------------------------------------------------------------
# Module 5: 15-Day Farmer Settlements
# ---------------------------------------------------------------------------

class FarmerSettlement(models.Model):
    STATUS_UNPAID = 'UNPAID'
    STATUS_PARTIAL = 'PARTIALLY_PAID'
    STATUS_PAID = 'PAID'
    STATUS_CHOICES = [
        (STATUS_UNPAID, 'Unpaid'),
        (STATUS_PARTIAL, 'Partially Paid'),
        (STATUS_PAID, 'Paid'),
    ]

    settlement_no = models.CharField(max_length=25, unique=True, editable=False, db_index=True)
    settlement_period = models.ForeignKey(
        'core.SettlementPeriod', on_delete=models.PROTECT, related_name='farmer_settlements'
    )
    farmer = models.ForeignKey('partners.Farmer', on_delete=models.PROTECT, related_name='settlements')
    total_litres = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    gross_milk_earnings = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    advance_deducted = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    other_deductions = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    net_payable = models.DecimalField(max_digits=14, decimal_places=2, editable=False, default=ZERO)
    amount_paid = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO, editable=False)
    balance_payable = models.DecimalField(max_digits=14, decimal_places=2, editable=False, default=ZERO)
    payment_status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_UNPAID, db_index=True
    )
    generated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-settlement_period__start_date', 'farmer__farmer_code']
        verbose_name = 'Farmer Settlement'
        verbose_name_plural = 'Farmer Settlements'
        constraints = [
            models.UniqueConstraint(
                fields=['settlement_period', 'farmer'], name='unique_period_farmer_settlement'
            ),
        ]

    def __str__(self):
        return f"{self.settlement_no} — {self.farmer.full_name} ({self.settlement_period.name})"

    def _apply_derived_fields(self):
        self.net_payable = _q(
            _q(self.gross_milk_earnings) - _q(self.advance_deducted) - _q(self.other_deductions)
        )
        self.amount_paid = _q(self.amount_paid)
        self.balance_payable = _q(self.net_payable - self.amount_paid)
        if self.balance_payable <= ZERO:
            self.payment_status = self.STATUS_PAID
        elif self.amount_paid > ZERO:
            self.payment_status = self.STATUS_PARTIAL
        else:
            self.payment_status = self.STATUS_UNPAID

    def clean(self):
        super().clean()
        errors = {}
        gross = _q(self.gross_milk_earnings)
        if _q(self.advance_deducted) < ZERO:
            errors['advance_deducted'] = "Advance deduction cannot be negative."
        elif _q(self.advance_deducted) > gross:
            errors['advance_deducted'] = (
                f"Advance deduction (UGX {self.advance_deducted:,.0f}) cannot exceed gross milk "
                f"earnings (UGX {gross:,.0f})."
            )
        if _q(self.other_deductions) < ZERO:
            errors['other_deductions'] = "Other deductions cannot be negative."
        if not errors and self.net_payable < ZERO:
            errors['other_deductions'] = "Total deductions cannot make net payable negative."
        if not errors and self.amount_paid > self.net_payable:
            errors['advance_deducted'] = (
                f"Net payable cannot drop below the UGX {self.amount_paid:,.0f} already paid out."
            )
        if errors:
            raise ValidationError(errors)

    @property
    def remaining_advance_balance(self) -> Decimal:
        """Farmer's outstanding advance balance carried forward (all open advances)."""
        total = FarmerAdvance.objects.filter(farmer_id=self.farmer_id).aggregate(
            total=Sum('outstanding_balance')
        ).get('total')
        return _q(total)

    def recalculate_payment_status(self, save=True):
        total = self.payments.aggregate(total=Sum('amount_paid')).get('total') if self.pk else None
        self.amount_paid = _q(total)
        self._apply_derived_fields()
        if self.amount_paid > self.net_payable:
            raise ValidationError(
                f"Total payments (UGX {self.amount_paid:,.2f}) exceed net payable "
                f"(UGX {self.net_payable:,.2f}) on {self.settlement_no}."
            )
        if save and self.pk:
            super().save(update_fields=['amount_paid', 'balance_payable', 'payment_status'])
        return self

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.settlement_no:
                self.settlement_no = _generate_next_inventory_code(
                    FarmerSettlement, 'settlement_no', 'STL', digits=4
                )
            self._apply_derived_fields()
            self.full_clean()
            super().save(*args, **kwargs)


# ---------------------------------------------------------------------------
# Module 5: Advance Repayments (Direct Cash/MoMo & Milk Deductions)
# ---------------------------------------------------------------------------

class AdvanceRepayment(models.Model):
    METHOD_CASH = 'CASH'
    METHOD_MOBILE_MONEY = 'MOBILE_MONEY'
    METHOD_MILK_DEDUCTION = 'MILK_DEDUCTION'
    METHOD_CHOICES = [
        (METHOD_CASH, 'Cash'),
        (METHOD_MOBILE_MONEY, 'Mobile Money'),
        (METHOD_MILK_DEDUCTION, 'Milk Settlement Deduction'),
    ]

    repayment_no = models.CharField(max_length=25, unique=True, editable=False)
    advance = models.ForeignKey(FarmerAdvance, on_delete=models.PROTECT, related_name='repayments')
    settlement = models.ForeignKey(
        FarmerSettlement, on_delete=models.CASCADE, null=True, blank=True, related_name='advance_repayments'
    )
    repayment_date = models.DateField(default=timezone.localdate)
    amount_repaid = models.DecimalField(max_digits=12, decimal_places=2)
    repayment_method = models.CharField(max_length=20, choices=METHOD_CHOICES)
    reference_no = models.CharField(max_length=100, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-repayment_date', '-repayment_no']
        verbose_name = 'Advance Repayment'
        verbose_name_plural = 'Advance Repayments'

    def __str__(self):
        return f"{self.repayment_no} — {self.advance.advance_no} (UGX {self.amount_repaid:,.0f})"

    def _available_balance(self) -> Decimal:
        """Outstanding balance on the advance, excluding this repayment's own previous amount."""
        advance = FarmerAdvance.objects.get(pk=self.advance_id)
        available = _q(advance.outstanding_balance)
        if self.pk:
            previous = AdvanceRepayment.objects.filter(pk=self.pk).values_list('amount_repaid', flat=True).first()
            available += _q(previous)
        return available

    def clean(self):
        super().clean()
        errors = {}
        if self.amount_repaid is None or self.amount_repaid <= ZERO:
            errors['amount_repaid'] = "Repayment amount must be strictly greater than 0."
        elif self.advance_id:
            available = self._available_balance()
            if _q(self.amount_repaid) > available:
                errors['amount_repaid'] = (
                    f"Repayment (UGX {self.amount_repaid:,.0f}) exceeds the outstanding balance "
                    f"of UGX {available:,.0f} on {self.advance.advance_no}."
                )
        if self.repayment_method == self.METHOD_MILK_DEDUCTION and not self.settlement_id:
            errors['settlement'] = "Milk deductions must be linked to a farmer settlement."
        if self.settlement_id and self.advance_id and self.settlement.farmer_id != self.advance.farmer_id:
            errors['settlement'] = "Settlement and advance must belong to the same farmer."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            # Lock the advance row so concurrent repayments cannot over-recover it.
            FarmerAdvance.objects.select_for_update().filter(pk=self.advance_id).first()
            if not self.repayment_no:
                self.repayment_no = _generate_next_inventory_code(
                    AdvanceRepayment, 'repayment_no', 'RPY', digits=4
                )
            self.full_clean()
            super().save(*args, **kwargs)
            FarmerAdvance.objects.get(pk=self.advance_id).recalculate_balance()

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            advance_id = self.advance_id
            result = super().delete(*args, **kwargs)
            FarmerAdvance.objects.get(pk=advance_id).recalculate_balance()
            return result


# ---------------------------------------------------------------------------
# Module 5: Farmer Payments (Cash & Mobile Money disbursements)
# ---------------------------------------------------------------------------

class FarmerPayment(models.Model):
    METHOD_CASH = 'CASH'
    METHOD_MOBILE_MONEY = 'MOBILE_MONEY'
    METHOD_CHOICES = [
        (METHOD_CASH, 'Cash'),
        (METHOD_MOBILE_MONEY, 'Mobile Money'),
    ]

    payment_no = models.CharField(max_length=25, unique=True, editable=False)
    settlement = models.ForeignKey(FarmerSettlement, on_delete=models.PROTECT, related_name='payments')
    payment_date = models.DateField(default=timezone.localdate)
    amount_paid = models.DecimalField(max_digits=14, decimal_places=2)
    payment_method = models.CharField(max_length=20, choices=METHOD_CHOICES, default=METHOD_CASH)
    transaction_reference = models.CharField(max_length=100, blank=True)
    paid_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-payment_date', '-payment_no']
        verbose_name = 'Farmer Payment'
        verbose_name_plural = 'Farmer Payments'

    def __str__(self):
        return f"{self.payment_no} — {self.settlement.settlement_no} (UGX {self.amount_paid:,.0f})"

    def clean(self):
        super().clean()
        errors = {}
        if self.amount_paid is None or self.amount_paid <= ZERO:
            errors['amount_paid'] = "Payment amount must be strictly greater than 0."
        elif self.settlement_id:
            settlement = FarmerSettlement.objects.get(pk=self.settlement_id)
            available = _q(settlement.balance_payable)
            if self.pk:
                previous = FarmerPayment.objects.filter(pk=self.pk).values_list('amount_paid', flat=True).first()
                available += _q(previous)
            if _q(self.amount_paid) > available:
                errors['amount_paid'] = (
                    f"Payment (UGX {self.amount_paid:,.0f}) exceeds the balance payable of "
                    f"UGX {available:,.0f} on {settlement.settlement_no}."
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            FarmerSettlement.objects.select_for_update().filter(pk=self.settlement_id).first()
            if not self.payment_no:
                self.payment_no = _generate_next_inventory_code(FarmerPayment, 'payment_no', 'PAY', digits=4)
            self.full_clean()
            super().save(*args, **kwargs)
            settlement = FarmerSettlement.objects.get(pk=self.settlement_id)
            settlement.recalculate_payment_status()
            self._maybe_mark_period_settled(settlement.settlement_period)

    @staticmethod
    def _maybe_mark_period_settled(period):
        """When every settlement in a LOCKED period is fully paid, move the period to SETTLED."""
        if period.status != period.STATUS_LOCKED:
            return
        settlements = period.farmer_settlements.all()
        if settlements.exists() and not settlements.exclude(payment_status=FarmerSettlement.STATUS_PAID).exists():
            period.transition_status(period.STATUS_SETTLED)


# ---------------------------------------------------------------------------
# Module 6: Transporter 15-Day Commission Settlements
# ---------------------------------------------------------------------------

class TransporterSettlement(models.Model):
    STATUS_UNPAID = 'UNPAID'
    STATUS_PARTIAL = 'PARTIALLY_PAID'
    STATUS_PAID = 'PAID'
    STATUS_CHOICES = [
        (STATUS_UNPAID, 'Unpaid'),
        (STATUS_PARTIAL, 'Partially Paid'),
        (STATUS_PAID, 'Paid'),
    ]

    settlement_no = models.CharField(max_length=25, unique=True, editable=False, db_index=True)
    settlement_period = models.ForeignKey(
        'core.SettlementPeriod', on_delete=models.PROTECT, related_name='transporter_settlements'
    )
    transporter = models.ForeignKey(
        'partners.Transporter', on_delete=models.PROTECT, related_name='settlements'
    )
    total_deliveries_count = models.PositiveIntegerField(default=0)
    total_litres_transported = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    commission_per_litre_snapshot = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)
    gross_commission = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    total_excess_litres = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total_shortage_litres = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    shortage_deduction_ugx = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    deductions_or_penalties = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    net_payable = models.DecimalField(max_digits=14, decimal_places=2, editable=False, default=ZERO)
    amount_paid = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    balance_payable = models.DecimalField(max_digits=14, decimal_places=2, editable=False, default=ZERO)
    payment_status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_UNPAID, db_index=True
    )
    payment_date = models.DateField(null=True, blank=True)
    payment_reference = models.CharField(max_length=100, blank=True)
    paid_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='paid_transporter_settlements',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-settlement_period__start_date', 'transporter__transporter_code']
        verbose_name = 'Transporter Settlement'
        verbose_name_plural = 'Transporter Settlements'
        constraints = [
            models.UniqueConstraint(
                fields=['settlement_period', 'transporter'],
                name='unique_period_transporter_settlement',
            ),
        ]

    def __str__(self):
        return f"{self.settlement_no} — {self.transporter.full_name} ({self.settlement_period.name})"

    def _apply_derived_fields(self):
        self.total_litres_transported = _q(self.total_litres_transported)
        self.commission_per_litre_snapshot = _q(self.commission_per_litre_snapshot)
        self.total_excess_litres = _q(self.total_excess_litres)
        self.total_shortage_litres = _q(self.total_shortage_litres)
        self.shortage_deduction_ugx = _q(self.shortage_deduction_ugx)
        if _q(self.gross_commission) <= ZERO and self.total_litres_transported > ZERO:
            self.gross_commission = _q(self.total_litres_transported * self.commission_per_litre_snapshot)
        else:
            self.gross_commission = _q(self.gross_commission)
        self.deductions_or_penalties = _q(self.deductions_or_penalties)
        self.net_payable = _q(max(ZERO, self.gross_commission - self.deductions_or_penalties))
        self.amount_paid = _q(self.amount_paid)
        self.balance_payable = _q(self.net_payable - self.amount_paid)
        if self.balance_payable <= ZERO:
            self.payment_status = self.STATUS_PAID
        elif self.amount_paid > ZERO:
            self.payment_status = self.STATUS_PARTIAL
        else:
            self.payment_status = self.STATUS_UNPAID

    def clean(self):
        super().clean()
        errors = {}
        if _q(self.deductions_or_penalties) < ZERO:
            errors['deductions_or_penalties'] = "Deductions or penalties cannot be negative."
        elif _q(self.deductions_or_penalties) > _q(self.gross_commission):
            errors['deductions_or_penalties'] = (
                f"Deductions/penalties (UGX {self.deductions_or_penalties:,.0f}) cannot exceed "
                f"gross commission (UGX {self.gross_commission:,.0f})."
            )
        if _q(self.amount_paid) < ZERO:
            errors['amount_paid'] = "Amount paid cannot be negative."
        elif _q(self.amount_paid) > _q(self.net_payable):
            errors['amount_paid'] = (
                f"Amount paid (UGX {self.amount_paid:,.0f}) cannot exceed net payable "
                f"(UGX {self.net_payable:,.0f})."
            )
        if errors:
            raise ValidationError(errors)

    def record_payment(self, amount, payment_date=None, reference='', user=None):
        """Records a full or partial commission payout against this transporter settlement."""
        add_amount = _q(amount)
        if add_amount <= ZERO:
            raise ValidationError({'amount_paid': 'Payment amount must be strictly greater than 0.'})
        if add_amount > _q(self.balance_payable):
            raise ValidationError({
                'amount_paid': (
                    f"Payment (UGX {add_amount:,.0f}) exceeds remaining balance payable "
                    f"(UGX {self.balance_payable:,.0f}) on {self.settlement_no}."
                )
            })
        self.amount_paid = _q(self.amount_paid + add_amount)
        self.payment_date = payment_date or timezone.localdate()
        if reference:
            self.payment_reference = reference
        if user and getattr(user, 'is_authenticated', False):
            self.paid_by = user
        self.save()
        return self

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.settlement_no:
                self.settlement_no = _generate_next_inventory_code(
                    TransporterSettlement, 'settlement_no', 'TRN-STL', digits=4
                )
            if self.transporter_id and self.commission_per_litre_snapshot <= ZERO:
                self.commission_per_litre_snapshot = _q(self.transporter.commission_per_litre)
            self._apply_derived_fields()
            self.full_clean()
            super().save(*args, **kwargs)


# ---------------------------------------------------------------------------
# Module 7: Operational Expenses Ledger
# ---------------------------------------------------------------------------

class OperationalExpense(models.Model):
    CATEGORY_GENERATOR_FUEL = 'GENERATOR_FUEL'
    CATEGORY_COOLER_MAINTENANCE = 'COOLER_MAINTENANCE'
    CATEGORY_CLEANING_SANITIZATION = 'CLEANING_SANITIZATION'
    CATEGORY_STAFF_WAGES = 'STAFF_WAGES'
    CATEGORY_TRANSPORT_LOGISTICS = 'TRANSPORT_LOGISTICS'
    CATEGORY_STATIONERY_ADMIN = 'STATIONERY_ADMIN'
    CATEGORY_OTHER = 'OTHER'

    CATEGORY_CHOICES = [
        (CATEGORY_GENERATOR_FUEL, 'Generator Fuel & Power'),
        (CATEGORY_COOLER_MAINTENANCE, 'Cooler & Equipment Maintenance'),
        (CATEGORY_CLEANING_SANITIZATION, 'Testing Reagents & Sanitization'),
        (CATEGORY_STAFF_WAGES, 'Casual & Staff Allowances'),
        (CATEGORY_TRANSPORT_LOGISTICS, 'Local Transport & Logistics'),
        (CATEGORY_STATIONERY_ADMIN, 'Stationery & Admin'),
        (CATEGORY_OTHER, 'Other Operational Cost'),
    ]

    METHOD_CASH = 'CASH'
    METHOD_MOBILE_MONEY = 'MOBILE_MONEY'
    METHOD_BANK_TRANSFER = 'BANK_TRANSFER'
    METHOD_CHOICES = [
        (METHOD_CASH, 'Cash'),
        (METHOD_MOBILE_MONEY, 'Mobile Money'),
        (METHOD_BANK_TRANSFER, 'Bank Transfer'),
    ]

    expense_no = models.CharField(max_length=25, unique=True, editable=False, db_index=True)
    expense_date = models.DateField(default=timezone.localdate, db_index=True)
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='operational_expenses',
    )
    settlement_period = models.ForeignKey(
        'core.SettlementPeriod',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='operational_expenses',
    )
    category = models.CharField(
        max_length=35,
        choices=CATEGORY_CHOICES,
        default=CATEGORY_GENERATOR_FUEL,
        db_index=True,
    )
    description = models.CharField(max_length=255)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    payment_method = models.CharField(max_length=20, choices=METHOD_CHOICES, default=METHOD_CASH)
    reference_no = models.CharField(max_length=100, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='recorded_expenses',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-expense_date', '-expense_no']
        verbose_name = 'Operational Expense'
        verbose_name_plural = 'Operational Expenses'

    def __str__(self):
        return f"{self.expense_no} — {self.get_category_display()} (UGX {self.amount:,.0f})"

    def _auto_resolve_period(self):
        if self.settlement_period_id is None and self.expense_date:
            from apps.core.models import SettlementPeriod
            p_qs = SettlementPeriod.objects.filter(
                start_date__lte=self.expense_date,
                end_date__gte=self.expense_date,
            )
            if self.branch_id:
                matched = (
                    p_qs.filter(branch_id=self.branch_id).order_by('-start_date').first()
                    or p_qs.filter(branch__isnull=True).order_by('-start_date').first()
                    or p_qs.order_by('-start_date').first()
                )
            else:
                matched = p_qs.order_by('-start_date').first()
            if matched:
                self.settlement_period = matched
        if self.settlement_period_id and self.branch_id is None and self.settlement_period.branch_id:
            self.branch_id = self.settlement_period.branch_id

    def clean(self):
        super().clean()
        self._auto_resolve_period()
        errors = {}
        if self.amount is None or _q(self.amount) <= ZERO:
            errors['amount'] = "Expense amount must be strictly greater than 0."
        if not (self.description or '').strip():
            errors['description'] = "Please provide a description for this operational expense."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.expense_no:
                self.expense_no = _generate_next_inventory_code(
                    OperationalExpense, 'expense_no', 'EXP', digits=4
                )
            self._auto_resolve_period()
            self.amount = _q(self.amount)
            self.full_clean()
            super().save(*args, **kwargs)


# ---------------------------------------------------------------------------
# Module 9: Staff Members, Staff Advances & Staff Salary Settlements
# ---------------------------------------------------------------------------

class StaffMember(models.Model):
    PREF_CASH = 'CASH'
    PREF_MOBILE_MONEY = 'MOBILE_MONEY'
    PREF_BANK = 'BANK_TRANSFER'
    PAYMENT_PREF_CHOICES = [
        (PREF_CASH, 'Cash'),
        (PREF_MOBILE_MONEY, 'Mobile Money'),
        (PREF_BANK, 'Bank Transfer'),
    ]

    staff_code = models.CharField(max_length=20, unique=True, editable=False, db_index=True)
    full_name = models.CharField(max_length=150, db_index=True)
    phone_number = models.CharField(max_length=30, unique=True)
    role = models.CharField(max_length=80, default='Collection Clerk')
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='staff_members',
    )
    base_salary = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    payment_preference = models.CharField(
        max_length=20, choices=PAYMENT_PREF_CHOICES, default=PREF_MOBILE_MONEY
    )
    mobile_money_number = models.CharField(max_length=30, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['staff_code']
        verbose_name = 'Staff Member'
        verbose_name_plural = 'Staff Members'

    def __str__(self):
        return f"{self.staff_code} — {self.full_name} ({self.role})"

    def clean(self):
        super().clean()
        errors = {}
        if self.base_salary is None or _q(self.base_salary) < ZERO:
            errors['base_salary'] = 'Base salary cannot be negative.'
        if self.phone_number:
            try:
                self.phone_number = validate_ten_digit_phone(self.phone_number, 'Phone number')
            except ValidationError as exc:
                errors['phone_number'] = exc.messages[0]
        if self.payment_preference == self.PREF_MOBILE_MONEY and not self.mobile_money_number:
            self.mobile_money_number = self.phone_number
        if self.mobile_money_number:
            try:
                self.mobile_money_number = validate_ten_digit_phone(
                    self.mobile_money_number, 'Mobile Money number'
                )
            except ValidationError as exc:
                errors['mobile_money_number'] = exc.messages[0]
        if self.full_name:
            self.full_name = self.full_name.strip()
            if StaffMember.objects.exclude(pk=self.pk).filter(
                full_name__iexact=self.full_name, branch=self.branch
            ).exists():
                errors['full_name'] = f"Staff member '{self.full_name}' is already registered in this branch."
        if self.phone_number and 'phone_number' not in errors:
            if StaffMember.objects.exclude(pk=self.pk).filter(phone_number=self.phone_number).exists():
                errors['phone_number'] = f"Phone number '{self.phone_number}' is already registered to another staff member."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.staff_code:
                self.staff_code = _generate_next_inventory_code(
                    StaffMember, 'staff_code', 'STF', digits=4
                )
            self.base_salary = _q(self.base_salary)
            self.full_clean()
            super().save(*args, **kwargs)


class StaffAdvance(models.Model):
    STATUS_ACTIVE = 'ACTIVE'
    STATUS_PARTIAL = 'PARTIALLY_RECOVERED'
    STATUS_RECOVERED = 'FULLY_RECOVERED'
    STATUS_CHOICES = FarmerAdvance.STATUS_CHOICES
    METHOD_CHOICES = FarmerAdvance.METHOD_CHOICES

    advance_no = models.CharField(max_length=25, unique=True, editable=False, db_index=True)
    staff_member = models.ForeignKey(StaffMember, on_delete=models.PROTECT, related_name='advances')
    issue_date = models.DateField(default=timezone.localdate, db_index=True)
    principal_amount = models.DecimalField(max_digits=12, decimal_places=2)
    amount_recovered = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO, editable=False)
    outstanding_balance = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO, editable=False)
    payment_method = models.CharField(max_length=20, choices=METHOD_CHOICES, default=FarmerAdvance.METHOD_CASH)
    reference_no = models.CharField(max_length=100, blank=True)
    reason_notes = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=25, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True)
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-issue_date', '-advance_no']
        verbose_name = 'Staff Advance'
        verbose_name_plural = 'Staff Advances'

    def __str__(self):
        return f"{self.advance_no} — {self.staff_member.full_name} (UGX {self.principal_amount:,.0f})"

    def _apply_derived_fields(self):
        self.amount_recovered = _q(self.amount_recovered)
        self.outstanding_balance = _q(_q(self.principal_amount) - self.amount_recovered)
        if self.amount_recovered <= ZERO:
            self.status = self.STATUS_ACTIVE
        elif self.outstanding_balance <= ZERO:
            self.status = self.STATUS_RECOVERED
        else:
            self.status = self.STATUS_PARTIAL

    def clean(self):
        super().clean()
        errors = {}
        if self.principal_amount is None or _q(self.principal_amount) <= ZERO:
            errors['principal_amount'] = "Staff advance principal must be strictly greater than 0."
        elif _q(self.amount_recovered) > _q(self.principal_amount):
            errors['principal_amount'] = "Principal cannot be lower than amount already recovered."
        if self.staff_member_id and self.pk is None and not self.staff_member.is_active:
            errors['staff_member'] = f"Cannot issue an advance to inactive staff member {self.staff_member.full_name}."
        if errors:
            raise ValidationError(errors)

    def recalculate_balance(self, save=True):
        total = self.repayments.aggregate(total=Sum('amount_repaid')).get('total') if self.pk else None
        self.amount_recovered = _q(total)
        if self.amount_recovered > _q(self.principal_amount):
            raise ValidationError("Recovered amount cannot exceed advance principal.")
        self._apply_derived_fields()
        if save and self.pk:
            super().save(update_fields=['amount_recovered', 'outstanding_balance', 'status'])
        return self

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.advance_no:
                self.advance_no = _generate_next_inventory_code(
                    StaffAdvance, 'advance_no', 'SADV', digits=4
                )
            self._apply_derived_fields()
            self.full_clean()
            super().save(*args, **kwargs)


class StaffSalarySettlement(models.Model):
    STATUS_UNPAID = 'UNPAID'
    STATUS_PARTIAL = 'PARTIALLY_PAID'
    STATUS_PAID = 'PAID'
    STATUS_CHOICES = FarmerSettlement.STATUS_CHOICES

    settlement_no = models.CharField(max_length=25, unique=True, editable=False, db_index=True)
    settlement_period = models.ForeignKey(
        'core.SettlementPeriod', on_delete=models.PROTECT, related_name='staff_salary_settlements'
    )
    staff_member = models.ForeignKey(StaffMember, on_delete=models.PROTECT, related_name='salary_settlements')
    base_salary = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    allowances = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    advance_deducted = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    other_deductions = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    net_payable = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO, editable=False)
    amount_paid = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    balance_payable = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO, editable=False)
    payment_status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_UNPAID, db_index=True
    )
    payment_date = models.DateField(null=True, blank=True)
    payment_reference = models.CharField(max_length=100, blank=True)
    paid_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-settlement_period__start_date', 'staff_member__staff_code']
        verbose_name = 'Staff Salary Settlement'
        verbose_name_plural = 'Staff Salary Settlements'
        constraints = [
            models.UniqueConstraint(
                fields=['settlement_period', 'staff_member'],
                name='unique_period_staff_salary_settlement',
            )
        ]

    def __str__(self):
        return f"{self.settlement_no} — {self.staff_member.full_name} ({self.settlement_period.name})"

    @property
    def gross_salary(self) -> Decimal:
        return _q(_q(self.base_salary) + _q(self.allowances))

    def _apply_derived_fields(self):
        self.base_salary = _q(self.base_salary)
        self.allowances = _q(self.allowances)
        self.advance_deducted = _q(self.advance_deducted)
        self.other_deductions = _q(self.other_deductions)
        gross = _q(self.base_salary + self.allowances)
        self.net_payable = _q(max(ZERO, gross - self.advance_deducted - self.other_deductions))
        self.amount_paid = _q(self.amount_paid)
        self.balance_payable = _q(self.net_payable - self.amount_paid)
        if self.balance_payable <= ZERO:
            self.payment_status = self.STATUS_PAID
        elif self.amount_paid > ZERO:
            self.payment_status = self.STATUS_PARTIAL
        else:
            self.payment_status = self.STATUS_UNPAID

    def clean(self):
        super().clean()
        errors = {}
        gross = _q(_q(self.base_salary) + _q(self.allowances))
        if _q(self.advance_deducted) < ZERO:
            errors['advance_deducted'] = "Advance deduction cannot be negative."
        elif _q(self.advance_deducted) > gross:
            errors['advance_deducted'] = "Advance deduction cannot exceed gross salary."
        if _q(self.other_deductions) < ZERO:
            errors['other_deductions'] = "Other deductions cannot be negative."
        if _q(self.advance_deducted) + _q(self.other_deductions) > gross:
            errors['other_deductions'] = "Total deductions cannot exceed gross salary."
        if _q(self.amount_paid) < ZERO or _q(self.amount_paid) > _q(self.net_payable):
            errors['amount_paid'] = "Amount paid must be between 0 and net payable."
        if errors:
            raise ValidationError(errors)

    def record_payment(self, amount, payment_date=None, reference='', user=None):
        add_amount = _q(amount)
        if add_amount <= ZERO or add_amount > _q(self.balance_payable):
            raise ValidationError({'amount_paid': 'Payment amount must be > 0 and <= balance payable.'})
        self.amount_paid = _q(self.amount_paid + add_amount)
        self.payment_date = payment_date or timezone.localdate()
        if reference:
            self.payment_reference = reference
        if user and getattr(user, 'is_authenticated', False):
            self.paid_by = user
        self.save()
        return self

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.settlement_no:
                self.settlement_no = _generate_next_inventory_code(
                    StaffSalarySettlement, 'settlement_no', 'SAL', digits=4
                )
            self._apply_derived_fields()
            self.full_clean()
            super().save(*args, **kwargs)


class StaffAdvanceRepayment(models.Model):
    METHOD_CASH = 'CASH'
    METHOD_MOBILE_MONEY = 'MOBILE_MONEY'
    METHOD_SALARY_DEDUCTION = 'SALARY_DEDUCTION'
    METHOD_CHOICES = [
        (METHOD_CASH, 'Cash'),
        (METHOD_MOBILE_MONEY, 'Mobile Money'),
        (METHOD_SALARY_DEDUCTION, 'Salary Settlement Deduction'),
    ]

    repayment_no = models.CharField(max_length=25, unique=True, editable=False)
    advance = models.ForeignKey(StaffAdvance, on_delete=models.PROTECT, related_name='repayments')
    salary_settlement = models.ForeignKey(
        StaffSalarySettlement,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='advance_repayments',
    )
    repayment_date = models.DateField(default=timezone.localdate)
    amount_repaid = models.DecimalField(max_digits=12, decimal_places=2)
    repayment_method = models.CharField(max_length=20, choices=METHOD_CHOICES, default=METHOD_SALARY_DEDUCTION)
    reference_no = models.CharField(max_length=100, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-repayment_date', '-repayment_no']
        verbose_name = 'Staff Advance Repayment'
        verbose_name_plural = 'Staff Advance Repayments'

    def _available_balance(self) -> Decimal:
        adv = StaffAdvance.objects.get(pk=self.advance_id)
        avail = _q(adv.outstanding_balance)
        if self.pk:
            prev = StaffAdvanceRepayment.objects.filter(pk=self.pk).values_list('amount_repaid', flat=True).first()
            avail += _q(prev)
        return avail

    def clean(self):
        super().clean()
        errors = {}
        if self.amount_repaid is None or _q(self.amount_repaid) <= ZERO:
            errors['amount_repaid'] = "Repayment amount must be > 0."
        elif self.advance_id:
            avail = self._available_balance()
            if _q(self.amount_repaid) > avail:
                errors['amount_repaid'] = f"Repayment exceeds outstanding balance of UGX {avail:,.0f}."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            StaffAdvance.objects.select_for_update().filter(pk=self.advance_id).first()
            if not self.repayment_no:
                self.repayment_no = _generate_next_inventory_code(
                    StaffAdvanceRepayment, 'repayment_no', 'SRPY', digits=4
                )
            self.full_clean()
            super().save(*args, **kwargs)
            StaffAdvance.objects.get(pk=self.advance_id).recalculate_balance()

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            adv_id = self.advance_id
            res = super().delete(*args, **kwargs)
            StaffAdvance.objects.get(pk=adv_id).recalculate_balance()
            return res


