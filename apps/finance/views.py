import csv
from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_http_methods

from apps.core.context_processors import get_active_branch
from apps.core.models import Branch, SettlementPeriod
from apps.core.permissions import ROLE_ACCOUNTANT, ROLE_MANAGER, role_required, user_has_role
from apps.inventory.models import MilkCollection, PeriodReconciliation
from apps.partners.models import Farmer, Transporter
from .forms import AdvanceRepaymentForm, FarmerAdvanceForm, FarmerPaymentForm, OperationalExpenseForm
from .models import (
    AdvanceRepayment,
    FarmerAdvance,
    FarmerPayment,
    FarmerSettlement,
    OperationalExpense,
    StaffAdvance,
    StaffAdvanceRepayment,
    StaffMember,
    StaffSalarySettlement,
    TransporterSettlement,
    ZERO,
    _q,
)
from .services import (
    apply_batch_farmer_pricing,
    apply_settlement_advance_chop,
    generate_period_settlements,
    generate_staff_salary_settlements,
    generate_transporter_settlements,
    preview_period_settlements,
    preview_staff_salary_settlements,
    preview_transporter_settlements,
)

FINANCE_ROLES = [ROLE_MANAGER, ROLE_ACCOUNTANT]


def _sum(qs, field):
    return _q(qs.aggregate(total=Sum(field)).get('total'))


def _parse_date(raw):
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _push_validation_errors(form, exc):
    if hasattr(exc, 'message_dict'):
        for field, errs in exc.message_dict.items():
            for err in errs:
                form.add_error(field if field in form.fields else None, err)
    else:
        for err in exc.messages:
            form.add_error(None, err)


def _first_error(form):
    for errs in form.errors.values():
        if errs:
            return errs[0]
    return "Please correct the highlighted errors."


# ---------------------------------------------------------------------------
# Module 4: Farmer Advances & Repayments (/finance/advances/)
# ---------------------------------------------------------------------------

def _get_advance_context(request, advance_form=None, params=None):
    params = params if params is not None else request.GET
    active_branch = get_active_branch(request)
    farmer_q = params.get('q', '').strip()
    status_filter = params.get('status', '').strip().upper()
    date_from_str = params.get('date_from', '').strip()
    date_to_str = params.get('date_to', '').strip()

    qs = FarmerAdvance.objects.select_related('farmer', 'issued_by', 'branch').all()
    if active_branch is not None:
        qs = qs.filter(Q(branch=active_branch) | Q(farmer__branch=active_branch))
    if farmer_q:
        qs = qs.filter(
            Q(advance_no__icontains=farmer_q)
            | Q(farmer__farmer_code__icontains=farmer_q)
            | Q(farmer__full_name__icontains=farmer_q)
        )
    if status_filter in dict(FarmerAdvance.STATUS_CHOICES):
        qs = qs.filter(status=status_filter)
    date_from, date_to = _parse_date(date_from_str), _parse_date(date_to_str)
    if date_from:
        qs = qs.filter(issue_date__gte=date_from)
    if date_to:
        qs = qs.filter(issue_date__lte=date_to)

    all_advances = FarmerAdvance.objects.all()
    repayments = AdvanceRepayment.objects.all()
    if active_branch is not None:
        all_advances = all_advances.filter(Q(branch=active_branch) | Q(farmer__branch=active_branch))
        repayments = repayments.filter(
            Q(advance__branch=active_branch) | Q(advance__farmer__branch=active_branch)
        )
    recovered_milk = _sum(repayments.filter(repayment_method=AdvanceRepayment.METHOD_MILK_DEDUCTION), 'amount_repaid')
    recovered_direct = _sum(repayments.exclude(repayment_method=AdvanceRepayment.METHOD_MILK_DEDUCTION), 'amount_repaid')

    adv_form = advance_form or FarmerAdvanceForm(initial={'issue_date': timezone.localdate()})
    if active_branch is not None:
        adv_form.fields['farmer'].queryset = Farmer.objects.filter(
            status=Farmer.STATUS_ACTIVE, branch=active_branch
        ).order_by('farmer_code')

    return {
        'advances': qs[:200],
        'advance_count': qs.count(),
        'filtered_principal': _sum(qs, 'principal_amount'),
        'filtered_outstanding': _sum(qs, 'outstanding_balance'),
        'kpi_total_issued': _sum(all_advances, 'principal_amount'),
        'kpi_issued_count': all_advances.count(),
        'kpi_recovered_total': _q(recovered_milk + recovered_direct),
        'kpi_recovered_milk': recovered_milk,
        'kpi_recovered_direct': recovered_direct,
        'kpi_outstanding': _sum(all_advances, 'outstanding_balance'),
        'kpi_open_count': all_advances.exclude(status=FarmerAdvance.STATUS_RECOVERED).count(),
        'recent_repayments': repayments.select_related('advance__farmer', 'settlement')[:10],
        'advance_form': adv_form,
        'repay_form': AdvanceRepaymentForm(initial={'repayment_date': timezone.localdate()}),
        'status_choices': FarmerAdvance.STATUS_CHOICES,
        'farmer_q': farmer_q,
        'status_filter': status_filter,
        'date_from': date_from_str,
        'date_to': date_to_str,
        'active_branch': active_branch,
        'can_manage_finance': user_has_role(request.user, FINANCE_ROLES),
        'open_issue_modal': advance_form is not None and bool(advance_form.errors),
    }


def _render_advances(request, context):
    if request.headers.get('HX-Request'):
        return render(request, 'finance/partials/advance_section.html', context)
    return render(request, 'finance/advance_list.html', context)


@login_required
def advance_list_view(request):
    return _render_advances(request, _get_advance_context(request))


@login_required
@require_http_methods(["GET"])
def advance_farmer_coverage_view(request):
    """
    HTMX endpoint returning a compact credit & accrued milk coverage summary card
    for the farmer selected in the 'Issue New Farmer Advance' modal.
    """
    raw_farmer_id = (request.GET.get('farmer') or '').strip()
    active_period = _resolve_period(request)
    farmer = None
    period_litres = ZERO
    period_gross = ZERO
    open_advance_balance = ZERO
    open_advance_count = 0
    net_unencumbered_earnings = ZERO

    if raw_farmer_id.isdigit():
        farmer = Farmer.objects.filter(pk=int(raw_farmer_id)).first()
        if farmer:
            if active_period:
                collections_qs = MilkCollection.objects.filter(
                    farmer=farmer, settlement_period=active_period
                )
                period_litres = _sum(collections_qs, 'litres_collected')
                period_gross = _sum(collections_qs, 'gross_amount')

            open_advances_qs = FarmerAdvance.objects.filter(farmer=farmer).exclude(
                outstanding_balance__lte=ZERO
            )
            open_advance_balance = _sum(open_advances_qs, 'outstanding_balance')
            open_advance_count = open_advances_qs.count()
            net_unencumbered_earnings = max(ZERO, _q(period_gross - open_advance_balance))

    return render(request, 'finance/partials/advance_coverage_banner.html', {
        'selected_farmer': farmer,
        'active_period': active_period,
        'period_litres': period_litres,
        'period_gross': period_gross,
        'open_advance_balance': open_advance_balance,
        'open_advance_count': open_advance_count,
        'net_unencumbered_earnings': net_unencumbered_earnings,
        'has_open_advance': open_advance_balance > ZERO,
        'zero_milk_delivered': period_litres <= ZERO,
    })


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def advance_create_view(request):
    form = FarmerAdvanceForm(request.POST)
    if form.is_valid():
        try:
            advance = form.save(commit=False)
            active_branch = get_active_branch(request)
            if advance.branch_id is None and active_branch is not None:
                advance.branch = active_branch
            advance.issued_by = request.user
            advance.save()
            messages.success(
                request,
                f"Issued {advance.advance_no}: UGX {advance.principal_amount:,.0f} to "
                f"{advance.farmer.farmer_code} ({advance.farmer.full_name}) via {advance.get_payment_method_display()}."
            )
            form = None
        except ValidationError as exc:
            _push_validation_errors(form, exc)
            messages.error(request, f"Advance not issued: {_first_error(form)}")
    else:
        messages.error(request, f"Advance not issued: {_first_error(form)}")
    return _render_advances(request, _get_advance_context(request, advance_form=form, params={}))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def advance_repay_view(request, pk):
    advance = get_object_or_404(FarmerAdvance.objects.select_related('farmer'), pk=pk)
    form = AdvanceRepaymentForm(request.POST)
    if form.is_valid():
        try:
            repayment = form.save(commit=False)
            repayment.advance = advance
            repayment.recorded_by = request.user
            repayment.save()
            advance.refresh_from_db()
            messages.success(
                request,
                f"Recorded {repayment.repayment_no}: UGX {repayment.amount_repaid:,.0f} "
                f"({repayment.get_repayment_method_display()}) against {advance.advance_no}. "
                f"Remaining balance: UGX {advance.outstanding_balance:,.0f} [{advance.get_status_display()}]."
            )
        except ValidationError as exc:
            _push_validation_errors(form, exc)
            messages.error(request, f"Repayment not recorded: {_first_error(form)}")
    else:
        messages.error(request, f"Repayment not recorded: {_first_error(form)}")
    return _render_advances(request, _get_advance_context(request, params={}))


# ---------------------------------------------------------------------------
# Module 5: 15-Day Settlement Wizard & Payroll Register (/finance/settlements/)
# ---------------------------------------------------------------------------

def _resolve_period(request, period=None):
    if period is not None:
        return period
    active_branch = get_active_branch(request)
    qs = SettlementPeriod.objects.all()
    if active_branch is not None:
        qs = qs.filter(branch=active_branch)
    raw = (request.GET.get('period') or request.POST.get('period') or '').strip()
    if raw.isdigit():
        found = qs.filter(pk=int(raw)).first() or SettlementPeriod.objects.filter(pk=int(raw)).first()
        if found:
            return found
    today = timezone.localdate()
    return (
        qs.filter(start_date__lte=today, end_date__gte=today).first()
        or qs.order_by('-start_date').first()
        or SettlementPeriod.objects.order_by('-start_date').first()
    )


def _get_settlement_context(request, period=None):
    period = _resolve_period(request, period)
    preview, settlements = [], FarmerSettlement.objects.none()
    transporter_preview, transporter_settlements = [], TransporterSettlement.objects.none()
    reconciliation = None
    reconciliation_is_ready = False

    if period:
        preview = preview_period_settlements(period)
        settlements = (
            FarmerSettlement.objects.filter(settlement_period=period)
            .select_related('farmer', 'settlement_period')
            .prefetch_related('payments')
        )
        transporter_preview = preview_transporter_settlements(period)
        transporter_settlements = (
            TransporterSettlement.objects.filter(settlement_period=period)
            .select_related('transporter', 'settlement_period', 'paid_by')
        )
        reconciliation = PeriodReconciliation.objects.filter(settlement_period=period).first()
        reconciliation_is_ready = bool(
            reconciliation
            and reconciliation.status in (
                PeriodReconciliation.STATUS_MATCHED,
                PeriodReconciliation.STATUS_RESOLVED,
            )
            and period.status in (SettlementPeriod.STATUS_LOCKED, SettlementPeriod.STATUS_SETTLED)
        )

    unpaid_qs = settlements.filter(balance_payable__gt=ZERO) if period else FarmerSettlement.objects.none()

    active_branch = get_active_branch(request)
    farmers_qs = Farmer.objects.filter(status=Farmer.STATUS_ACTIVE).select_related('default_transporter').order_by('farmer_code')
    if active_branch is not None:
        farmers_qs = farmers_qs.filter(branch=active_branch)

    preview_by_farmer = {r['farmer'].pk: r for r in preview}
    period_farmers = []
    for f in farmers_qs:
        p_row = preview_by_farmer.get(f.pk)
        f.period_litres = p_row['total_litres'] if p_row else ZERO
        f.period_gross = p_row['gross_milk_earnings'] if p_row else ZERO
        f.period_avg_rate = (
            _q(f.period_gross / f.period_litres)
            if f.period_litres > ZERO
            else ZERO
        )
        period_farmers.append(f)

    # Sort so farmers with deliveries in this period appear first
    period_farmers.sort(key=lambda x: (0 if x.period_litres > ZERO else 1, x.farmer_code))

    return {
        'all_periods': SettlementPeriod.objects.filter(branch=active_branch).order_by('-start_date') if active_branch is not None else SettlementPeriod.objects.order_by('-start_date'),
        'selected_period': period,
        'reconciliation': reconciliation,
        'reconciliation_is_ready': reconciliation_is_ready,
        'preview_rows': preview,
        'preview_total_litres': _q(sum((r['total_litres'] for r in preview), ZERO)),
        'preview_total_gross': _q(sum((r['gross_milk_earnings'] for r in preview), ZERO)),
        'preview_total_deduction': _q(sum((r['approved_advance_deduction'] for r in preview), ZERO)),
        'preview_total_other_deduction': _q(sum((r['other_deductions'] for r in preview), ZERO)),
        'preview_total_net': _q(sum((r['estimated_net_payable'] for r in preview), ZERO)),
        'settlements': settlements,
        'reg_total_net': _sum(settlements, 'net_payable') if period else ZERO,
        'reg_total_other_ded': _sum(settlements, 'other_deductions') if period else ZERO,
        'reg_total_paid': _sum(settlements, 'amount_paid') if period else ZERO,
        'reg_total_balance': _sum(settlements, 'balance_payable') if period else ZERO,
        'reg_paid_count': settlements.filter(payment_status=FarmerSettlement.STATUS_PAID).count() if period else 0,
        'unpaid_settlements_count': unpaid_qs.count() if period else 0,
        'momo_unpaid_balance': _sum(unpaid_qs.filter(farmer__payment_preference=Farmer.PAYMENT_MOBILE_MONEY), 'balance_payable') if period else ZERO,
        'cash_unpaid_balance': _sum(unpaid_qs.filter(farmer__payment_preference=Farmer.PAYMENT_CASH), 'balance_payable') if period else ZERO,
        'transporter_preview_rows': transporter_preview,
        'transporter_settlements': transporter_settlements,
        'trn_total_litres': _q(sum((r['total_litres_transported'] for r in transporter_preview), ZERO)),
        'trn_total_gross': _q(sum((r['gross_commission'] for r in transporter_preview), ZERO)),
        'trn_total_net': _sum(transporter_settlements, 'net_payable') if period else ZERO,
        'trn_total_paid': _sum(transporter_settlements, 'amount_paid') if period else ZERO,
        'trn_total_balance': _sum(transporter_settlements, 'balance_payable') if period else ZERO,
        'unpriced_collections_count': (
            MilkCollection.objects.filter(settlement_period=period, unit_price_snapshot__lte=ZERO).count()
            if period
            else 0
        ),
        'all_farmers': farmers_qs,
        'period_farmers': period_farmers,
        'distinct_villages': list(
            Farmer.objects.exclude(location_village='')
            .values_list('location_village', flat=True)
            .distinct()
            .order_by('location_village')
        ),
        'all_transporters': Transporter.objects.filter(is_active=True).order_by('transporter_code'),
        'all_branches': Branch.objects.filter(is_active=True).order_by('branch_code'),
        'pay_form': FarmerPaymentForm(initial={'payment_date': timezone.localdate()}),
        'today_iso': timezone.localdate().isoformat(),
        'can_manage_finance': user_has_role(request.user, FINANCE_ROLES),
        'period_is_settled': bool(period and period.status == SettlementPeriod.STATUS_SETTLED),
    }


def _render_settlements(request, context):
    if request.headers.get('HX-Request'):
        return render(request, 'finance/partials/settlement_section.html', context)
    return render(request, 'finance/settlement_list.html', context)


@login_required
def settlement_list_view(request):
    return _render_settlements(request, _get_settlement_context(request))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def settlement_generate_view(request, period_pk):
    period = get_object_or_404(SettlementPeriod, pk=period_pk)
    custom = {}
    custom_other = {}
    for key, raw in request.POST.items():
        if key.startswith('deduction_'):
            farmer_id = key.split('_', 1)[1]
            if farmer_id.isdigit():
                try:
                    custom[int(farmer_id)] = Decimal(raw.replace(',', '').strip() or '0')
                except (InvalidOperation, AttributeError):
                    pass
        elif key.startswith('other_deduction_'):
            farmer_id = key.split('other_deduction_', 1)[1]
            if farmer_id.isdigit():
                try:
                    custom_other[int(farmer_id)] = Decimal(raw.replace(',', '').strip() or '0')
                except (InvalidOperation, AttributeError):
                    pass
    try:
        result = generate_period_settlements(
            period,
            custom_deductions_dict=custom,
            other_deductions_dict=custom_other,
            user=request.user,
        )
        messages.success(
            request,
            f"Settlement batch for '{period.name}' complete — {result['created']} created, "
            f"{result['updated']} refreshed, {result['skipped_paid']} skipped (already being paid). "
            f"Advance deductions were allocated oldest-advance-first."
        )
    except ValidationError as exc:
        messages.error(request, "Settlement batch failed: " + "; ".join(exc.messages))
    return _render_settlements(request, _get_settlement_context(request, period=period))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def settlement_batch_pricing_view(request, period_pk):
    """
    Applies a buying price per litre in bulk to matching MilkCollection rows in `period_pk`,
    supporting filtering by Farmer Code Range (e.g. FRM-0001..FRM-0050), Specific Farmers,
    Village, Transporter/Route, Branch, and Date Range within the period.
    """
    period = get_object_or_404(SettlementPeriod, pk=period_pk)
    raw_price = (request.POST.get('price_per_litre') or '').replace(',', '').strip()
    date_from = _parse_date((request.POST.get('date_from') or '').strip())
    date_to = _parse_date((request.POST.get('date_to') or '').strip())
    code_from = (request.POST.get('farmer_code_from') or '').strip()
    code_to = (request.POST.get('farmer_code_to') or '').strip()
    farmer_ids = request.POST.getlist('farmer_ids')
    village = (request.POST.get('village') or '').strip()
    transporter_id = (request.POST.get('transporter') or '').strip()
    branch_id = (request.POST.get('branch') or '').strip()
    raw_max_l = (request.POST.get('max_period_litres') or '').replace(',', '').strip()
    raw_min_l = (request.POST.get('min_period_litres') or '').replace(',', '').strip()
    pricing_scope = (request.POST.get('pricing_scope') or 'GENERAL').strip().upper()

    try:
        rate = Decimal(raw_price)
        max_l = Decimal(raw_max_l) if raw_max_l else None
        min_l = Decimal(raw_min_l) if raw_min_l else None
        if pricing_scope == 'GENERAL':
            code_from = ''
            code_to = ''
            farmer_ids = []
            village = ''
            transporter_id = ''
            max_l = None
            min_l = None
        res = apply_batch_farmer_pricing(
            period,
            price_per_litre=rate,
            date_from=date_from,
            date_to=date_to,
            farmer_code_from=code_from,
            farmer_code_to=code_to,
            farmer_ids=farmer_ids,
            village=village,
            transporter_id=transporter_id,
            branch_id=branch_id,
            max_period_litres=max_l,
            min_period_litres=min_l,
            user=request.user,
        )
        scope_label = (
            "Specific / Negotiated farmer pricing"
            if pricing_scope == 'SPECIFIC' or farmer_ids or code_from or code_to or village or transporter_id or max_l or min_l
            else "General period / date-range pricing"
        )
        messages.success(
            request,
            f"{scope_label} applied: updated {res['updated_count']} milk collection(s) "
            f"({res['total_litres_repriced']:,.2f} L) to UGX {res['applied_rate']:,.0f}/L.",
        )
    except (InvalidOperation, ValidationError) as exc:
        err_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else "Enter a valid buying price per litre."
        messages.error(request, f"Batch pricing not applied: {err_msg}")

    return _render_settlements(request, _get_settlement_context(request, period=period))



@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def settlement_pay_view(request, pk):
    settlement = get_object_or_404(FarmerSettlement.objects.select_related('farmer', 'settlement_period'), pk=pk)
    raw_chop = (request.POST.get('advance_chop_amount') or '0').replace(',', '').strip() or '0'

    try:
        chop_amount = Decimal(raw_chop)
    except InvalidOperation:
        chop_amount = ZERO

    form = FarmerPaymentForm(request.POST)
    if form.is_valid():
        try:
            with transaction.atomic():
                chopped = ZERO
                if chop_amount > ZERO:
                    chopped = apply_settlement_advance_chop(settlement, chop_amount, user=request.user)
                    settlement.refresh_from_db()

                payment = form.save(commit=False)
                payment.settlement = settlement
                if chopped > ZERO and payment.amount_paid > settlement.balance_payable:
                    payment.amount_paid = settlement.balance_payable
                payment.paid_by = request.user
                if payment.amount_paid > ZERO:
                    payment.save()
                settlement.refresh_from_db()

                chop_note = f" (Chopped UGX {chopped:,.0f} from open advances)" if chopped > ZERO else ""
                messages.success(
                    request,
                    f"Recorded payout for {settlement.farmer.full_name}{chop_note} — "
                    f"{settlement.settlement_no} is now {settlement.get_payment_status_display()} "
                    f"(balance UGX {settlement.balance_payable:,.0f}, remaining advance UGX {settlement.remaining_advance_balance:,.0f})."
                )
        except ValidationError as exc:
            _push_validation_errors(form, exc)
            messages.error(request, f"Payment not recorded: {_first_error(form)}")
    else:
        messages.error(request, f"Payment not recorded: {_first_error(form)}")
    return _render_settlements(request, _get_settlement_context(request, period=settlement.settlement_period))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def settlement_bulk_pay_view(request, period_pk):
    """
    Pays all unpaid/partially-paid settlements in `period_pk` (or filtered by `payment_mode`
    in ['ALL', 'MOBILE_MONEY', 'CASH'], or selected `settlement_ids` checkboxes) in a single
    atomic transaction, then auto-transitions the period to SETTLED if all settlements are PAID.
    """
    period = get_object_or_404(SettlementPeriod, pk=period_pk)
    payment_mode = (request.POST.get('payment_mode') or 'ALL').strip().upper()
    if payment_mode not in ('ALL', 'MOBILE_MONEY', 'CASH'):
        payment_mode = 'ALL'

    payment_date = _parse_date(request.POST.get('payment_date', '')) or timezone.localdate()
    ref_prefix = (request.POST.get('transaction_reference') or 'BULK-PAY').strip() or 'BULK-PAY'
    selected_ids = [int(x) for x in request.POST.getlist('settlement_ids') if str(x).isdigit()]

    try:
        with transaction.atomic():
            qs = (
                FarmerSettlement.objects.select_for_update()
                .select_related('farmer', 'settlement_period')
                .filter(settlement_period=period, balance_payable__gt=ZERO)
            )
            if selected_ids:
                qs = qs.filter(pk__in=selected_ids)
            if payment_mode in ('MOBILE_MONEY', 'CASH'):
                qs = qs.filter(farmer__payment_preference=payment_mode)

            eligible = list(qs)
            if not eligible:
                messages.warning(
                    request,
                    "No unpaid settlements matched the selected bulk payout criteria.",
                )
                return _render_settlements(request, _get_settlement_context(request, period=period))

            paid_count = 0
            total_disbursed = ZERO
            for stl in eligible:
                pay_amount = _q(stl.balance_payable)
                if pay_amount <= ZERO:
                    continue
                method = (
                    payment_mode
                    if payment_mode in ('MOBILE_MONEY', 'CASH')
                    else (stl.farmer.payment_preference or FarmerPayment.METHOD_CASH)
                )
                payment = FarmerPayment(
                    settlement=stl,
                    payment_date=payment_date,
                    amount_paid=pay_amount,
                    payment_method=method,
                    transaction_reference=f"{ref_prefix}-{stl.settlement_no}",
                    paid_by=request.user,
                )
                payment.save()
                paid_count += 1
                total_disbursed += pay_amount

            # Auto-transition period to SETTLED if every settlement in the period is now PAID
            period.refresh_from_db()
            all_settlements = period.farmer_settlements.all()
            if (
                all_settlements.exists()
                and not all_settlements.exclude(payment_status=FarmerSettlement.STATUS_PAID).exists()
                and period.status != SettlementPeriod.STATUS_SETTLED
            ):
                if period.closing_cooler_stock_litres is None:
                    recon = PeriodReconciliation.objects.filter(settlement_period=period).first()
                    period.closing_cooler_stock_litres = (
                        recon.physical_closing_stock_litres
                        if recon is not None
                        else period.opening_cooler_stock_litres
                    )
                    period.save()
                if period.status == SettlementPeriod.STATUS_OPEN:
                    period.transition_status(SettlementPeriod.STATUS_RECONCILING, user=request.user)
                if period.status == SettlementPeriod.STATUS_RECONCILING:
                    period.transition_status(SettlementPeriod.STATUS_LOCKED, user=request.user)
                if period.status == SettlementPeriod.STATUS_LOCKED:
                    period.transition_status(SettlementPeriod.STATUS_SETTLED, user=request.user)

            messages.success(
                request,
                f"Bulk payout complete: paid {paid_count} farmer settlement(s) totalling "
                f"UGX {total_disbursed:,.0f} ({payment_mode}). Period status: {period.get_status_display()}."
            )
    except ValidationError as exc:
        messages.error(request, "Bulk payout failed: " + "; ".join(exc.messages))

    return _render_settlements(request, _get_settlement_context(request, period=period))


@login_required
@require_http_methods(["GET"])
def settlement_export_csv_view(request, period_pk):
    """
    Streams a Mobile Money / Cash payroll CSV export for `period_pk`.
    Supports optional `?method=MOBILE_MONEY` or `?method=CASH` filter.
    """
    period = get_object_or_404(SettlementPeriod, pk=period_pk)
    method_filter = (request.GET.get('method') or '').strip().upper()

    qs = (
        FarmerSettlement.objects.filter(settlement_period=period)
        .select_related('farmer')
        .order_by('farmer__farmer_code')
    )
    if method_filter in (Farmer.PAYMENT_MOBILE_MONEY, Farmer.PAYMENT_CASH):
        qs = qs.filter(farmer__payment_preference=method_filter)

    period_slug = slugify(period.name) or f"period-{period.pk}"
    suffix = f"_{method_filter.lower()}" if method_filter in ('MOBILE_MONEY', 'CASH') else ""
    filename = f"payroll_{period_slug}{suffix}.csv"

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'

    writer = csv.writer(response)
    writer.writerow([
        'Settlement No',
        'Farmer Code',
        'Farmer Name',
        'Phone Number',
        'Payment Preference',
        'Mobile Money Number',
        'Total Litres',
        'Gross Earnings (UGX)',
        'Advance Deducted (UGX)',
        'Other Deductions (UGX)',
        'Net Payable (UGX)',
        'Amount Paid (UGX)',
        'Balance Due (UGX)',
        'Status',
    ])

    for s in qs:
        writer.writerow([
            s.settlement_no,
            s.farmer.farmer_code,
            s.farmer.full_name,
            s.farmer.phone_number,
            s.farmer.get_payment_preference_display(),
            s.farmer.mobile_money_number or '',
            f"{s.total_litres:.2f}",
            f"{s.gross_milk_earnings:.2f}",
            f"{s.advance_deducted:.2f}",
            f"{s.other_deductions:.2f}",
            f"{s.net_payable:.2f}",
            f"{s.amount_paid:.2f}",
            f"{s.balance_payable:.2f}",
            s.get_payment_status_display(),
        ])

    return response


def _build_payslip_bundle(settlement):
    collections = (
        MilkCollection.objects.filter(
            settlement_period=settlement.settlement_period,
            farmer=settlement.farmer,
        )
        .order_by('collection_date', 'shift')
    )
    rows, previous_price = [], None
    for c in collections:
        rows.append({
            'c': c,
            'price_changed': previous_price is not None and c.unit_price_snapshot != previous_price,
        })
        previous_price = c.unit_price_snapshot

    return {
        'settlement': settlement,
        'farmer': settlement.farmer,
        'period': settlement.settlement_period,
        'collection_rows': rows,
        'deductions': settlement.advance_repayments.select_related('advance'),
        'payments': settlement.payments.all(),
        'remaining_advance_balance': settlement.remaining_advance_balance,
    }


@login_required
def settlement_payslip_view(request, pk):
    settlement = get_object_or_404(
        FarmerSettlement.objects.select_related('farmer', 'farmer__default_transporter', 'settlement_period'),
        pk=pk,
    )
    ctx = _build_payslip_bundle(settlement)
    ctx['printed_at'] = timezone.localtime()
    return render(request, 'finance/payslip.html', ctx)


@login_required
@require_http_methods(["GET"])
def settlement_print_all_payslips_view(request, period_pk):
    """
    Renders all generated settlements for `period_pk` in a print-paginated layout
    (`page-break-after: always`) for 1-click batch printing.
    """
    period = get_object_or_404(SettlementPeriod, pk=period_pk)
    settlements = (
        FarmerSettlement.objects.filter(settlement_period=period)
        .select_related('farmer', 'farmer__default_transporter', 'settlement_period', 'generated_by')
        .prefetch_related('advance_repayments__advance', 'payments')
        .order_by('farmer__farmer_code')
    )
    payslip_bundles = [_build_payslip_bundle(s) for s in settlements]
    return render(request, 'finance/payslip_batch_print.html', {
        'period': period,
        'payslip_bundles': payslip_bundles,
        'printed_at': timezone.localtime(),
    })


# ---------------------------------------------------------------------------
# Module 6: Transporter 15-Day Commission Settlements (/finance/transporter-settlements/)
# ---------------------------------------------------------------------------

@login_required
def transporter_settlement_list_view(request):
    return _render_settlements(request, _get_settlement_context(request))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def transporter_settlement_generate_view(request, period_pk):
    period = get_object_or_404(SettlementPeriod, pk=period_pk)
    penalties = {}
    for key, raw in request.POST.items():
        if key.startswith('trn_penalty_'):
            trn_id = key.split('trn_penalty_', 1)[1]
            if trn_id.isdigit():
                try:
                    penalties[int(trn_id)] = Decimal(raw.replace(',', '').strip() or '0')
                except (InvalidOperation, AttributeError):
                    pass
    try:
        result = generate_transporter_settlements(
            period, penalties_dict=penalties, user=request.user
        )
        messages.success(
            request,
            f"Transporter commission batch for '{period.name}' complete — {result['created']} created, "
            f"{result['updated']} refreshed, {result['skipped_paid']} skipped (already being paid)."
        )
    except ValidationError as exc:
        messages.error(request, "Transporter commission batch failed: " + "; ".join(exc.messages))
    return _render_settlements(request, _get_settlement_context(request, period=period))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def transporter_settlement_pay_view(request, pk):
    stl = get_object_or_404(
        TransporterSettlement.objects.select_related('transporter', 'settlement_period'),
        pk=pk,
    )
    raw_amount = (request.POST.get('amount_paid') or '').replace(',', '').strip()
    pay_date = _parse_date(request.POST.get('payment_date', '')) or timezone.localdate()
    ref = (request.POST.get('payment_reference') or request.POST.get('transaction_reference') or '').strip()

    try:
        amount = Decimal(raw_amount) if raw_amount else stl.balance_payable
        stl.record_payment(amount=amount, payment_date=pay_date, reference=ref, user=request.user)
        messages.success(
            request,
            f"Recorded UGX {amount:,.0f} commission payout to {stl.transporter.full_name} "
            f"({stl.settlement_no}) — status is now {stl.get_payment_status_display()} "
            f"(balance UGX {stl.balance_payable:,.0f})."
        )
    except (InvalidOperation, ValidationError) as exc:
        err_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else "Enter a valid payment amount."
        messages.error(request, f"Transporter payment not recorded: {err_msg}")

    return _render_settlements(request, _get_settlement_context(request, period=stl.settlement_period))


# ---------------------------------------------------------------------------
# Module 7: Operational Expenses Ledger (/finance/expenses/)
# ---------------------------------------------------------------------------

def _get_expense_context(request, expense_form=None, params=None):
    params = params if params is not None else request.GET
    search_q = params.get('q', '').strip()
    category_filter = params.get('category', '').strip().upper()
    period_raw = params.get('period', '').strip()
    date_from_str = params.get('date_from', '').strip()
    date_to_str = params.get('date_to', '').strip()

    selected_period = None
    if period_raw.isdigit():
        selected_period = SettlementPeriod.objects.filter(pk=int(period_raw)).first()
    elif period_raw == '':
        selected_period = _resolve_period(request)

    qs = OperationalExpense.objects.select_related('settlement_period', 'recorded_by').all()
    if selected_period and period_raw != 'ALL':
        qs = qs.filter(
            Q(settlement_period=selected_period)
            | (
                Q(settlement_period__isnull=True)
                & Q(expense_date__gte=selected_period.start_date)
                & Q(expense_date__lte=selected_period.end_date)
            )
        )
    if search_q:
        qs = qs.filter(
            Q(expense_no__icontains=search_q)
            | Q(description__icontains=search_q)
            | Q(reference_no__icontains=search_q)
        )
    if category_filter in dict(OperationalExpense.CATEGORY_CHOICES):
        qs = qs.filter(category=category_filter)
    date_from, date_to = _parse_date(date_from_str), _parse_date(date_to_str)
    if date_from:
        qs = qs.filter(expense_date__gte=date_from)
    if date_to:
        qs = qs.filter(expense_date__lte=date_to)

    all_expenses = OperationalExpense.objects.all()
    active_period = selected_period or _resolve_period(request)
    period_expenses_qs = (
        all_expenses.filter(
            Q(settlement_period=active_period)
            | (
                Q(settlement_period__isnull=True)
                & Q(expense_date__gte=active_period.start_date)
                & Q(expense_date__lte=active_period.end_date)
            )
        )
        if active_period
        else OperationalExpense.objects.none()
    )

    cat_map = dict(OperationalExpense.CATEGORY_CHOICES)
    top_cat_row = (
        period_expenses_qs.values('category')
        .annotate(total=Sum('amount'))
        .order_by('-total')
        .first()
        or all_expenses.values('category')
        .annotate(total=Sum('amount'))
        .order_by('-total')
        .first()
    )
    top_category_label = cat_map.get(top_cat_row['category'], 'None') if top_cat_row else 'No Expenses Yet'
    top_category_amount = _q(top_cat_row['total']) if top_cat_row else ZERO

    return {
        'expenses': qs[:200],
        'expense_count': qs.count(),
        'filtered_total': _sum(qs, 'amount'),
        'kpi_period_expenses': _sum(period_expenses_qs, 'amount'),
        'kpi_period_count': period_expenses_qs.count(),
        'kpi_all_time_expenses': _sum(all_expenses, 'amount'),
        'kpi_all_time_count': all_expenses.count(),
        'kpi_top_category_label': top_category_label,
        'kpi_top_category_amount': top_category_amount,
        'active_period': active_period,
        'selected_period': selected_period if period_raw != 'ALL' else None,
        'period_filter_raw': period_raw or (str(active_period.pk) if active_period else 'ALL'),
        'all_periods': SettlementPeriod.objects.order_by('-start_date'),
        'category_choices': OperationalExpense.CATEGORY_CHOICES,
        'search_q': search_q,
        'category_filter': category_filter,
        'date_from': date_from_str,
        'date_to': date_to_str,
        'expense_form': expense_form or OperationalExpenseForm(
            initial={'expense_date': timezone.localdate(), 'settlement_period': active_period}
        ),
        'can_manage_finance': user_has_role(request.user, FINANCE_ROLES),
        'open_expense_modal': expense_form is not None and bool(expense_form.errors),
    }


def _render_expenses(request, context):
    if request.headers.get('HX-Request'):
        return render(request, 'finance/partials/expense_section.html', context)
    return render(request, 'finance/expense_list.html', context)


@login_required
def expense_list_view(request):
    return _render_expenses(request, _get_expense_context(request))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def expense_create_view(request):
    form = OperationalExpenseForm(request.POST)
    if form.is_valid():
        try:
            expense = form.save(commit=False)
            expense.recorded_by = request.user
            expense.save()
            messages.success(
                request,
                f"Recorded {expense.expense_no}: UGX {expense.amount:,.0f} "
                f"({expense.get_category_display()}) — {expense.description}."
            )
            form = None
        except ValidationError as exc:
            _push_validation_errors(form, exc)
            messages.error(request, f"Expense not recorded: {_first_error(form)}")
    else:
        messages.error(request, f"Expense not recorded: {_first_error(form)}")
    return _render_expenses(request, _get_expense_context(request, expense_form=form, params={}))


# ---------------------------------------------------------------------------
# Module 9: Staff Salaries & Staff Advances (/finance/staff-payroll/)
# ---------------------------------------------------------------------------

def _get_staff_payroll_context(request, period=None):
    period = _resolve_period(request, period)
    preview_rows, salary_settlements = [], StaffSalarySettlement.objects.none()
    if period:
        preview_rows = preview_staff_salary_settlements(period)
        salary_settlements = (
            StaffSalarySettlement.objects.filter(settlement_period=period)
            .select_related('staff_member', 'staff_member__branch', 'settlement_period')
        )

    staff_members = StaffMember.objects.select_related('branch').order_by('staff_code')
    staff_advances = StaffAdvance.objects.select_related('staff_member', 'issued_by').all()[:100]

    return {
        'all_periods': SettlementPeriod.objects.order_by('-start_date'),
        'selected_period': period,
        'staff_members': staff_members,
        'active_staff_members': staff_members.filter(is_active=True),
        'all_branches': Branch.objects.filter(is_active=True).order_by('branch_code'),
        'staff_advances': staff_advances,
        'kpi_staff_count': staff_members.filter(is_active=True).count(),
        'kpi_base_payroll': _sum(staff_members.filter(is_active=True), 'base_salary'),
        'kpi_open_staff_advances': _sum(
            StaffAdvance.objects.exclude(outstanding_balance__lte=ZERO), 'outstanding_balance'
        ),
        'kpi_period_net_salaries': _sum(salary_settlements, 'net_payable') if period else ZERO,
        'kpi_period_paid_salaries': _sum(salary_settlements, 'amount_paid') if period else ZERO,
        'kpi_period_balance_salaries': _sum(salary_settlements, 'balance_payable') if period else ZERO,
        'preview_rows': preview_rows,
        'salary_settlements': salary_settlements,
        'today_iso': timezone.localdate().isoformat(),
        'can_manage_finance': user_has_role(request.user, FINANCE_ROLES),
        'period_is_settled': bool(period and period.status == SettlementPeriod.STATUS_SETTLED),
    }


def _render_staff_payroll(request, context):
    if request.headers.get('HX-Request'):
        return render(request, 'finance/partials/staff_payroll_section.html', context)
    return render(request, 'finance/staff_payroll.html', context)


@login_required
def staff_payroll_view(request):
    return _render_staff_payroll(request, _get_staff_payroll_context(request))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def staff_member_create_view(request):
    full_name = (request.POST.get('full_name') or '').strip()
    phone_number = (request.POST.get('phone_number') or '').strip()
    role = (request.POST.get('role') or 'Collection Clerk').strip()
    raw_salary = (request.POST.get('base_salary') or '0').replace(',', '').strip()
    pref = (request.POST.get('payment_preference') or StaffMember.PREF_MOBILE_MONEY).strip()
    branch_id = (request.POST.get('branch') or '').strip()

    try:
        branch = Branch.objects.filter(pk=int(branch_id)).first() if branch_id.isdigit() else None
        member = StaffMember.objects.create(
            full_name=full_name,
            phone_number=phone_number,
            role=role,
            branch=branch,
            base_salary=Decimal(raw_salary),
            payment_preference=pref,
            mobile_money_number=phone_number if pref == StaffMember.PREF_MOBILE_MONEY else '',
            is_active=True,
        )
        messages.success(
            request,
            f"Registered staff member {member.staff_code} ({member.full_name} — {member.role}) "
            f"with base salary UGX {member.base_salary:,.0f}.",
        )
    except (InvalidOperation, ValidationError, Exception) as exc:
        err_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        messages.error(request, f"Could not register staff member: {err_msg}")

    return _render_staff_payroll(request, _get_staff_payroll_context(request))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def staff_advance_create_view(request):
    staff_id = (request.POST.get('staff_member') or '').strip()
    raw_amount = (request.POST.get('principal_amount') or '0').replace(',', '').strip()
    issue_date = _parse_date(request.POST.get('issue_date', '')) or timezone.localdate()
    method = (request.POST.get('payment_method') or FarmerAdvance.METHOD_CASH).strip()
    ref = (request.POST.get('reference_no') or '').strip()
    notes = (request.POST.get('reason_notes') or '').strip()

    try:
        member = get_object_or_404(StaffMember, pk=int(staff_id))
        adv = StaffAdvance.objects.create(
            staff_member=member,
            issue_date=issue_date,
            principal_amount=Decimal(raw_amount),
            payment_method=method,
            reference_no=ref,
            reason_notes=notes,
            issued_by=request.user,
        )
        messages.success(
            request,
            f"Issued staff advance {adv.advance_no}: UGX {adv.principal_amount:,.0f} to {member.full_name}.",
        )
    except (InvalidOperation, ValidationError, ValueError) as exc:
        err_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        messages.error(request, f"Could not issue staff advance: {err_msg}")

    return _render_staff_payroll(request, _get_staff_payroll_context(request))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def staff_salary_generate_view(request, period_pk):
    period = get_object_or_404(SettlementPeriod, pk=period_pk)
    allowances, adv_deds, other_deds = {}, {}, {}
    for key, raw in request.POST.items():
        val_str = raw.replace(',', '').strip() or '0'
        try:
            if key.startswith('staff_allow_'):
                sid = key.split('staff_allow_', 1)[1]
                if sid.isdigit():
                    allowances[int(sid)] = Decimal(val_str)
            elif key.startswith('staff_adv_'):
                sid = key.split('staff_adv_', 1)[1]
                if sid.isdigit():
                    adv_deds[int(sid)] = Decimal(val_str)
            elif key.startswith('staff_other_'):
                sid = key.split('staff_other_', 1)[1]
                if sid.isdigit():
                    other_deds[int(sid)] = Decimal(val_str)
        except InvalidOperation:
            pass

    try:
        res = generate_staff_salary_settlements(
            period,
            allowances_dict=allowances,
            advance_deductions_dict=adv_deds,
            other_deductions_dict=other_deds,
            user=request.user,
        )
        messages.success(
            request,
            f"Staff salary batch for '{period.name}' complete — {res['created']} created, "
            f"{res['updated']} refreshed, {res['skipped_paid']} skipped. Staff advances deducted FIFO.",
        )
    except ValidationError as exc:
        messages.error(request, "Staff salary batch failed: " + "; ".join(exc.messages))

    return _render_staff_payroll(request, _get_staff_payroll_context(request, period=period))


@login_required
@role_required(FINANCE_ROLES)
@require_http_methods(["POST"])
def staff_salary_pay_view(request, pk):
    stl = get_object_or_404(
        StaffSalarySettlement.objects.select_related('staff_member', 'settlement_period'),
        pk=pk,
    )
    raw_amount = (request.POST.get('amount_paid') or '').replace(',', '').strip()
    pay_date = _parse_date(request.POST.get('payment_date', '')) or timezone.localdate()
    ref = (request.POST.get('payment_reference') or '').strip()

    try:
        amount = Decimal(raw_amount) if raw_amount else stl.balance_payable
        stl.record_payment(amount=amount, payment_date=pay_date, reference=ref, user=request.user)
        messages.success(
            request,
            f"Paid UGX {amount:,.0f} salary to {stl.staff_member.full_name} ({stl.settlement_no}) — "
            f"status: {stl.get_payment_status_display()}.",
        )
    except (InvalidOperation, ValidationError) as exc:
        err_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        messages.error(request, f"Salary payout not recorded: {err_msg}")

    return _render_staff_payroll(request, _get_staff_payroll_context(request, period=stl.settlement_period))


# ---------------------------------------------------------------------------
# Dedicated Advances & Period Payments Explorer (/finance/advances-payments-tracker/)
# ---------------------------------------------------------------------------

def _build_advances_payments_tracker_rows(request):
    params = request.GET
    period = _resolve_period(request)
    branch_raw = (params.get('branch') or '').strip()
    if branch_raw.isdigit():
        selected_branch = Branch.objects.filter(pk=int(branch_raw)).first()
    elif branch_raw == 'ALL':
        selected_branch = None
    else:
        selected_branch = get_active_branch(request)

    advance_filter = (params.get('advance_filter') or 'ALL').strip().upper()
    payment_status = (params.get('payment_status') or 'ALL').strip().upper()
    payment_method = (params.get('payment_method') or 'ALL').strip().upper()
    village = (params.get('village') or '').strip()
    transporter_raw = (params.get('transporter') or '').strip()
    search_q = (params.get('q') or '').strip()

    farmers_qs = Farmer.objects.select_related('branch', 'default_transporter').order_by('farmer_code')
    if selected_branch is not None:
        farmers_qs = farmers_qs.filter(branch=selected_branch)
    if village:
        farmers_qs = farmers_qs.filter(location_village__icontains=village)
    if transporter_raw.upper() == 'DIRECT':
        farmers_qs = farmers_qs.filter(default_transporter__isnull=True)
    elif transporter_raw.isdigit():
        farmers_qs = farmers_qs.filter(default_transporter_id=int(transporter_raw))
    if payment_method in (Farmer.PAYMENT_CASH, Farmer.PAYMENT_MOBILE_MONEY):
        farmers_qs = farmers_qs.filter(payment_preference=payment_method)
    if search_q:
        farmers_qs = farmers_qs.filter(
            Q(farmer_code__icontains=search_q)
            | Q(full_name__icontains=search_q)
            | Q(phone_number__icontains=search_q)
        )

    farmers_list = list(farmers_qs)
    farmer_ids = [f.pk for f in farmers_list]

    # Period milk collections per farmer
    col_map = {}
    if period:
        for r in (
            MilkCollection.objects.filter(settlement_period=period, farmer_id__in=farmer_ids)
            .values('farmer_id')
            .annotate(litres=Sum('litres_collected'), gross=Sum('gross_amount'))
        ):
            col_map[r['farmer_id']] = {
                'litres': _q(r['litres']),
                'gross': _q(r['gross']),
            }

    # Total advances taken & remaining balance per farmer
    adv_map = {}
    for r in (
        FarmerAdvance.objects.filter(farmer_id__in=farmer_ids)
        .values('farmer_id')
        .annotate(
            total_taken=Sum('principal_amount'),
            total_recovered=Sum('amount_recovered'),
            remaining=Sum('outstanding_balance'),
        )
    ):
        adv_map[r['farmer_id']] = {
            'total_taken': _q(r['total_taken']),
            'total_recovered': _q(r['total_recovered']),
            'remaining': _q(r['remaining']),
        }

    # Period settlement & payments per farmer
    stl_map = {}
    if period:
        for s in (
            FarmerSettlement.objects.filter(settlement_period=period, farmer_id__in=farmer_ids)
            .prefetch_related('payments')
        ):
            stl_map[s.farmer_id] = s

    rows = []
    tot_litres = ZERO
    tot_gross = ZERO
    tot_adv_taken = ZERO
    tot_chopped = ZERO
    tot_adv_rem = ZERO
    tot_net = ZERO
    tot_paid = ZERO
    tot_balance = ZERO

    for f in farmers_list:
        c_info = col_map.get(f.pk, {'litres': ZERO, 'gross': ZERO})
        a_info = adv_map.get(f.pk, {'total_taken': ZERO, 'total_recovered': ZERO, 'remaining': ZERO})
        stl = stl_map.get(f.pk)

        litres = _q(stl.total_litres) if stl else c_info['litres']
        gross = _q(stl.gross_milk_earnings) if stl else c_info['gross']
        adv_taken = a_info['total_taken']
        adv_rem = a_info['remaining']
        chopped = _q(stl.advance_deducted) if stl else min(gross, adv_rem)
        other_ded = _q(stl.other_deductions) if stl else ZERO
        net_payable = _q(stl.net_payable) if stl else _q(max(ZERO, gross - chopped - other_ded))
        amount_paid = _q(stl.amount_paid) if stl else ZERO
        balance_due = _q(stl.balance_payable) if stl else net_payable
        status_code = stl.payment_status if stl else FarmerSettlement.STATUS_UNPAID
        status_label = stl.get_payment_status_display() if stl else 'Unpaid (Draft)'

        last_pay = list(stl.payments.all())[0] if (stl and stl.payments.all()) else None
        pay_date = last_pay.payment_date if last_pay else None
        pay_ref = last_pay.transaction_reference if last_pay else ''

        # Apply Advance Filter
        if advance_filter == 'WITH_ADVANCE' and adv_taken <= ZERO:
            continue
        if advance_filter == 'CHOPPED_IN_PERIOD' and chopped <= ZERO:
            continue
        if advance_filter == 'REMAINING_ADVANCE' and adv_rem <= ZERO:
            continue

        # Apply Payment Status Filter
        if payment_status in ('PAID', 'PARTIALLY_PAID', 'UNPAID') and status_code != payment_status:
            continue

        rows.append({
            'farmer': f,
            'settlement': stl,
            'litres': litres,
            'gross_earnings': gross,
            'total_advance_taken': adv_taken,
            'chopped_in_period': chopped,
            'remaining_advance_balance': adv_rem,
            'net_payable': net_payable,
            'amount_paid': amount_paid,
            'balance_due': balance_due,
            'payment_status': status_code,
            'payment_status_label': status_label,
            'payment_date': pay_date,
            'payment_ref': pay_ref,
        })

        tot_litres += litres
        tot_gross += gross
        tot_adv_taken += adv_taken
        tot_chopped += chopped
        tot_adv_rem += adv_rem
        tot_net += net_payable
        tot_paid += amount_paid
        tot_balance += balance_due

    return {
        'all_periods': SettlementPeriod.objects.order_by('-start_date'),
        'all_branches': Branch.objects.filter(is_active=True).order_by('branch_code'),
        'all_transporters': Transporter.objects.filter(is_active=True).order_by('transporter_code'),
        'distinct_villages': list(
            Farmer.objects.exclude(location_village='')
            .values_list('location_village', flat=True)
            .distinct()
            .order_by('location_village')
        ),
        'selected_period': period,
        'selected_branch': selected_branch,
        'advance_filter': advance_filter,
        'payment_status': payment_status,
        'payment_method': payment_method,
        'village': village,
        'transporter_raw': transporter_raw,
        'search_q': search_q,
        'tracker_rows': rows,
        'tot_litres': _q(tot_litres),
        'tot_gross': _q(tot_gross),
        'tot_adv_taken': _q(tot_adv_taken),
        'tot_chopped': _q(tot_chopped),
        'tot_adv_rem': _q(tot_adv_rem),
        'tot_net': _q(tot_net),
        'tot_paid': _q(tot_paid),
        'tot_balance': _q(tot_balance),
    }


@login_required
@require_http_methods(["GET"])
def advances_payments_tracker_view(request):
    ctx = _build_advances_payments_tracker_rows(request)
    if request.headers.get('HX-Request'):
        return render(request, 'finance/partials/advances_payments_tracker_section.html', ctx)
    return render(request, 'finance/advances_payments_tracker.html', ctx)


@login_required
@require_http_methods(["GET"])
def advances_payments_tracker_csv_view(request):
    ctx = _build_advances_payments_tracker_rows(request)
    period = ctx['selected_period']
    slug = slugify(period.name) if period else 'all-periods'

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="advances_payments_tracker_{slug}.csv"'
    writer = csv.writer(response)
    writer.writerow([
        'Farmer Code',
        'Farmer Name',
        'Branch',
        'Village',
        'Phone (10 Digits)',
        'Payment Method',
        'Litres Supplied',
        'Gross Milk Earnings (UGX)',
        'Total Advance Taken (UGX)',
        'Amount Chopped in Period (UGX)',
        'Remaining Advance Balance (UGX)',
        'Net Payable (UGX)',
        'Amount Paid (UGX)',
        'Balance Due (UGX)',
        'Payment Status',
        'Payment Date',
        'Payment Reference',
    ])
    for r in ctx['tracker_rows']:
        f = r['farmer']
        writer.writerow([
            f.farmer_code,
            f.full_name,
            f.branch.branch_code if f.branch else 'Main',
            f.location_village,
            f.phone_number,
            f.get_payment_preference_display(),
            f"{r['litres']:.2f}",
            f"{r['gross_earnings']:.2f}",
            f"{r['total_advance_taken']:.2f}",
            f"{r['chopped_in_period']:.2f}",
            f"{r['remaining_advance_balance']:.2f}",
            f"{r['net_payable']:.2f}",
            f"{r['amount_paid']:.2f}",
            f"{r['balance_due']:.2f}",
            r['payment_status_label'],
            r['payment_date'].isoformat() if r['payment_date'] else '',
            r['payment_ref'],
        ])
    return response




