from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from apps.core.context_processors import get_active_branch
from apps.core.models import PurchasePriceSchedule, SettlementPeriod
from apps.core.permissions import (
    ROLE_ACCOUNTANT,
    ROLE_CLERK,
    ROLE_MANAGER,
    role_required,
    user_has_role,
)
from apps.finance.models import FarmerSettlement, TransporterSettlement
from apps.finance.services import generate_period_settlements, generate_transporter_settlements
from apps.partners.models import Farmer, Transporter
from .forms import MilkCollectionForm, MilkLoadingForm, PeriodReconciliationForm
from .models import MilkCollection, MilkLoading, PeriodReconciliation, TransporterCoolerDelivery


def _resolve_active_period(target_date=None, branch=None):
    today = target_date or timezone.localdate()
    qs = SettlementPeriod.objects.all()
    if branch is not None:
        qs = qs.filter(branch=branch)
    period = (
        qs.filter(start_date__lte=today, end_date__gte=today)
        .order_by('-start_date')
        .first()
    )
    if not period:
        period = (
            qs.filter(
                status__in=[SettlementPeriod.STATUS_OPEN, SettlementPeriod.STATUS_RECONCILING]
            )
            .order_by('-start_date')
            .first()
        ) or qs.first()
    return period


def _can_modify_collection(collection):
    """
    Returns (allowed: bool, reason: str).
    A MilkCollection can only be edited or deleted when:
      1) collection.settlement_period.is_editable is True (OPEN or RECONCILING), AND
      2) No paid FarmerSettlement (amount_paid > 0) exists for that farmer in that period.
    """
    period = collection.settlement_period
    if not period.is_editable:
        return (
            False,
            f"Cannot modify collection {collection.collection_no}: period '{period.name}' is "
            f"{period.get_status_display()}.",
        )
    paid_stl = FarmerSettlement.objects.filter(
        settlement_period=period,
        farmer_id=collection.farmer_id,
        amount_paid__gt=Decimal('0.00'),
    ).first()
    if paid_stl:
        return (
            False,
            f"Cannot modify collection {collection.collection_no}: settlement {paid_stl.settlement_no} "
            f"for {collection.farmer.full_name} already has UGX {paid_stl.amount_paid:,.0f} paid out.",
        )
    return True, ""


def _sync_period_after_collection_change(period, farmer_id, user=None):
    """
    Recalculates PeriodReconciliation (if any) and refreshes any unpaid draft FarmerSettlement
    in `period` for `farmer_id`.
    """
    recon = PeriodReconciliation.objects.filter(settlement_period=period).first()
    if recon:
        recon.recalculate_from_period()

    draft_stl = FarmerSettlement.objects.filter(
        settlement_period=period,
        farmer_id=farmer_id,
        amount_paid=Decimal('0.00'),
    ).first()
    if draft_stl:
        has_remaining = MilkCollection.objects.filter(
            settlement_period=period, farmer_id=farmer_id
        ).exists()
        if has_remaining:
            generate_period_settlements(period, user=user)
        else:
            for rp in list(draft_stl.advance_repayments.all()):
                rp.delete()
            draft_stl.delete()

    if TransporterSettlement.objects.filter(
        settlement_period=period, amount_paid=Decimal('0.00')
    ).exists():
        generate_transporter_settlements(period, user=user)


# ---------------------------------------------------------------------------
# Module 2: Daily Milk Collections (/inventory/collections/)
# ---------------------------------------------------------------------------

def _get_collection_context(request, form=None, default_date=None, default_shift=None):
    today = timezone.localdate()
    selected_date_str = request.GET.get('date', '').strip()
    shift_filter = request.GET.get('shift', '').strip().upper()
    farmer_q = request.GET.get('q', '').strip()
    transporter_filter = request.GET.get('transporter', '').strip()

    target_date = default_date or today
    if selected_date_str:
        try:
            target_date = date.fromisoformat(selected_date_str)
        except ValueError:
            pass

    active_branch = get_active_branch(request)
    active_period = _resolve_active_period(target_date, branch=active_branch)

    qs = MilkCollection.objects.select_related(
        'farmer', 'transporter', 'settlement_period', 'price_schedule', 'branch'
    ).all()
    if active_branch is not None:
        qs = qs.filter(branch=active_branch)

    if selected_date_str:
        qs = qs.filter(collection_date=target_date)
    elif active_period:
        qs = qs.filter(settlement_period=active_period)

    if shift_filter in (MilkCollection.SHIFT_MORNING, MilkCollection.SHIFT_EVENING):
        qs = qs.filter(shift=shift_filter)

    if farmer_q:
        qs = qs.filter(
            Q(collection_no__icontains=farmer_q)
            | Q(farmer__farmer_code__icontains=farmer_q)
            | Q(farmer__full_name__icontains=farmer_q)
        )

    if transporter_filter == 'DIRECT':
        qs = qs.filter(transporter__isnull=True)
    elif transporter_filter.isdigit():
        qs = qs.filter(transporter_id=int(transporter_filter))

    filtered_litres = (
        qs.aggregate(total=Sum('litres_collected')).get('total') or Decimal('0.00')
    ).quantize(Decimal('0.01'))
    morning_litres = (
        qs.filter(shift=MilkCollection.SHIFT_MORNING)
        .aggregate(total=Sum('litres_collected'))
        .get('total') or Decimal('0.00')
    ).quantize(Decimal('0.01'))
    evening_litres = (
        qs.filter(shift=MilkCollection.SHIFT_EVENING)
        .aggregate(total=Sum('litres_collected'))
        .get('total') or Decimal('0.00')
    ).quantize(Decimal('0.01'))
    filtered_gross_ugx = (
        qs.aggregate(total=Sum('gross_amount')).get('total') or Decimal('0.00')
    ).quantize(Decimal('0.01'))
    filtered_commission_ugx = (
        qs.aggregate(total=Sum('transporter_commission_amount')).get('total') or Decimal('0.00')
    ).quantize(Decimal('0.01'))

    period_total_litres = Decimal('0.00')
    paid_farmer_ids = set()
    if active_period:
        period_total_litres = (
            MilkCollection.objects.filter(settlement_period=active_period)
            .aggregate(total=Sum('litres_collected'))
            .get('total') or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        paid_farmer_ids = set(
            FarmerSettlement.objects.filter(
                settlement_period=active_period,
                amount_paid__gt=Decimal('0.00'),
            ).values_list('farmer_id', flat=True)
        )

    # "Missing Farmers Today" route check for target_date (and shift_filter if selected)
    delivered_today_qs = MilkCollection.objects.filter(collection_date=target_date)
    if active_branch is not None:
        delivered_today_qs = delivered_today_qs.filter(branch=active_branch)
    if shift_filter in (MilkCollection.SHIFT_MORNING, MilkCollection.SHIFT_EVENING):
        delivered_today_qs = delivered_today_qs.filter(shift=shift_filter)
    delivered_farmer_ids = delivered_today_qs.values_list('farmer_id', flat=True)
    missing_farmers_qs = (
        Farmer.objects.filter(status=Farmer.STATUS_ACTIVE)
        .exclude(id__in=delivered_farmer_ids)
        .select_related('default_transporter')
        .order_by('farmer_code')
    )
    if active_branch is not None:
        missing_farmers_qs = missing_farmers_qs.filter(branch=active_branch)
    missing_farmers = list(missing_farmers_qs)

    searchable_farmers_qs = (
        Farmer.objects.filter(status=Farmer.STATUS_ACTIVE)
        .select_related('default_transporter', 'route_tier')
        .order_by('farmer_code')
    )
    if active_branch is not None:
        searchable_farmers_qs = searchable_farmers_qs.filter(branch=active_branch)

    resolved_rate = None
    resolved_rate_error = None
    try:
        resolved_rate = PurchasePriceSchedule.get_price_for_date(target_date)
    except ValidationError as exc:
        resolved_rate_error = "; ".join(exc.messages)

    if form is None:
        form = MilkCollectionForm(initial={
            'collection_date': target_date.strftime('%Y-%m-%d'),
            'shift': default_shift or MilkCollection.SHIFT_MORNING,
            'rejected_litres': Decimal('0.00'),
        })
    if active_branch is not None:
        form.fields['farmer'].queryset = searchable_farmers_qs
        form.fields['transporter'].queryset = Transporter.objects.filter(is_active=True, branch=active_branch).order_by('transporter_code')

    return {
        'collections': qs[:100],
        'collection_count': qs.count(),
        'collection_form': form,
        'active_period': active_period,
        'active_branch': active_branch,
        'searchable_farmers': searchable_farmers_qs,
        'target_date': target_date,
        'selected_date_str': selected_date_str,
        'shift_filter': shift_filter,
        'farmer_q': farmer_q,
        'transporter_filter': transporter_filter,
        'filtered_litres': filtered_litres,
        'morning_litres': morning_litres,
        'evening_litres': evening_litres,
        'filtered_gross_ugx': filtered_gross_ugx,
        'filtered_commission_ugx': filtered_commission_ugx,
        'period_total_litres': period_total_litres,
        'paid_farmer_ids': paid_farmer_ids,
        'missing_farmers': missing_farmers,
        'missing_farmers_count': len(missing_farmers),
        'resolved_rate': resolved_rate,
        'resolved_rate_error': resolved_rate_error,
        'transporters': Transporter.objects.filter(is_active=True, branch=active_branch) if active_branch is not None else Transporter.objects.filter(is_active=True),
        'can_record_collection': user_has_role(
            request.user, [ROLE_MANAGER, ROLE_ACCOUNTANT, ROLE_CLERK]
        ),
    }


@login_required
def collection_list_view(request):
    context = _get_collection_context(request)
    if request.headers.get('HX-Request') and request.headers.get('HX-Target') == 'collection-section':
        return render(request, 'inventory/partials/collection_section.html', context)
    return render(request, 'inventory/collection_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT, ROLE_CLERK])
@require_http_methods(["POST"])
def collection_create_view(request):
    form = MilkCollectionForm(request.POST)
    sticky_date = None
    sticky_shift = request.POST.get('shift', MilkCollection.SHIFT_MORNING)
    raw_date = request.POST.get('collection_date', '').strip()
    if raw_date:
        try:
            sticky_date = date.fromisoformat(raw_date)
        except ValueError:
            pass

    if form.is_valid():
        try:
            with transaction.atomic():
                collection = form.save(commit=False)
                active_branch = get_active_branch(request)
                if collection.branch_id is None and active_branch is not None:
                    collection.branch = active_branch
                collection.recorded_by = request.user
                collection.save()
                _sync_period_after_collection_change(
                    collection.settlement_period, collection.farmer_id, user=request.user
                )
            comm_note = (
                f" · Transporter Comm: UGX {collection.transporter_commission_rate:,.0f}/L "
                f"(UGX {collection.transporter_commission_amount:,.0f})"
                if collection.transporter_id
                else " · Direct Delivery"
            )
            messages.success(
                request,
                f"Recorded {collection.collection_no}: {collection.litres_collected} L from "
                f"{collection.farmer.farmer_code} ({collection.farmer.full_name}) @ "
                f"UGX {collection.unit_price_snapshot:,.0f}/L = UGX {collection.gross_amount:,.0f}{comm_note}."
            )
            form = None
        except ValidationError as exc:
            if hasattr(exc, 'message_dict'):
                for field, err_list in exc.message_dict.items():
                    for err in err_list:
                        form.add_error(None if field == '__all__' else field, err)
            else:
                for err in exc.messages:
                    form.add_error(None, err)
            messages.error(request, "Could not record milk collection due to validation error.")
    else:
        for err in form.non_field_errors():
            messages.error(request, str(err))
        if not form.non_field_errors():
            messages.error(request, "Please correct the highlighted errors in the Milk Collection entry bar.")

    context = _get_collection_context(
        request, form=form, default_date=sticky_date, default_shift=sticky_shift
    )
    if request.headers.get('HX-Request'):
        return render(request, 'inventory/partials/collection_section.html', context)
    return render(request, 'inventory/collection_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT, ROLE_CLERK])
@require_http_methods(["POST"])
def collection_update_view(request, pk):
    collection = get_object_or_404(
        MilkCollection.objects.select_related('farmer', 'settlement_period'), pk=pk
    )
    allowed, reason = _can_modify_collection(collection)
    if not allowed:
        messages.error(request, reason)
        context = _get_collection_context(request, default_date=collection.collection_date)
        if request.headers.get('HX-Request'):
            return render(request, 'inventory/partials/collection_section.html', context)
        return render(request, 'inventory/collection_list.html', context)

    try:
        with transaction.atomic():
            if 'litres_collected' in request.POST:
                collection.litres_collected = Decimal(
                    request.POST.get('litres_collected', '').strip() or '0'
                )
            if 'shift' in request.POST and request.POST['shift'].strip():
                collection.shift = request.POST['shift'].strip()
            if 'collection_date' in request.POST and request.POST['collection_date'].strip():
                collection.collection_date = date.fromisoformat(
                    request.POST['collection_date'].strip()
                )
            if 'lactometer_reading' in request.POST:
                raw_lacto = request.POST.get('lactometer_reading', '').strip()
                collection.lactometer_reading = Decimal(raw_lacto) if raw_lacto else None
            if 'rejected_litres' in request.POST:
                raw_rej = request.POST.get('rejected_litres', '').strip()
                collection.rejected_litres = Decimal(raw_rej) if raw_rej else Decimal('0.00')
            if 'rejection_reason' in request.POST:
                collection.rejection_reason = request.POST.get('rejection_reason', '').strip()
            if 'transporter' in request.POST:
                raw_trn = request.POST.get('transporter', '').strip()
                if raw_trn.isdigit():
                    collection.transporter_id = int(raw_trn)
                else:
                    collection.transporter = None
            if 'transporter_commission_rate' in request.POST:
                raw_comm = request.POST.get('transporter_commission_rate', '').strip()
                collection.transporter_commission_rate = Decimal(raw_comm) if raw_comm else Decimal('0.00')

            collection.save()
            _sync_period_after_collection_change(
                collection.settlement_period, collection.farmer_id, user=request.user
            )
            messages.success(
                request,
                f"Updated {collection.collection_no}: {collection.litres_collected} L @ "
                f"UGX {collection.unit_price_snapshot:,.0f}/L = UGX {collection.gross_amount:,.0f}.",
            )
    except (ValidationError, InvalidOperation, ValueError) as exc:
        err_msg = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        messages.error(request, f"Could not update {collection.collection_no}: {err_msg}")

    context = _get_collection_context(request, default_date=collection.collection_date)
    if request.headers.get('HX-Request'):
        return render(request, 'inventory/partials/collection_section.html', context)
    return render(request, 'inventory/collection_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT, ROLE_CLERK])
@require_http_methods(["POST"])
def collection_delete_view(request, pk):
    collection = get_object_or_404(
        MilkCollection.objects.select_related('farmer', 'settlement_period'), pk=pk
    )
    allowed, reason = _can_modify_collection(collection)
    target_date = collection.collection_date
    if not allowed:
        messages.error(request, reason)
        context = _get_collection_context(request, default_date=target_date)
        if request.headers.get('HX-Request'):
            return render(request, 'inventory/partials/collection_section.html', context)
        return render(request, 'inventory/collection_list.html', context)

    with transaction.atomic():
        col_no = collection.collection_no
        farmer_name = collection.farmer.full_name
        period = collection.settlement_period
        farmer_id = collection.farmer_id
        collection.delete()
        _sync_period_after_collection_change(period, farmer_id, user=request.user)
        messages.success(request, f"Voided and deleted milk collection {col_no} ({farmer_name}).")

    context = _get_collection_context(request, default_date=target_date)
    if request.headers.get('HX-Request'):
        return render(request, 'inventory/partials/collection_section.html', context)
    return render(request, 'inventory/collection_list.html', context)


@login_required
@require_http_methods(["GET"])
def collection_receipt_view(request, pk):
    collection = get_object_or_404(
        MilkCollection.objects.select_related(
            'farmer', 'transporter', 'settlement_period', 'recorded_by'
        ),
        pk=pk,
    )
    return render(
        request,
        'inventory/collection_receipt.html',
        {
            'collection': collection,
            'farmer': collection.farmer,
            'transporter': collection.transporter,
            'period': collection.settlement_period,
            'printed_at': timezone.localtime(),
        },
    )


@login_required
@require_http_methods(["GET"])
def collection_rate_banner_view(request):
    raw_date = request.GET.get('collection_date', '').strip()
    target_date = timezone.localdate()
    if raw_date:
        try:
            target_date = date.fromisoformat(raw_date)
        except ValueError:
            pass

    resolved_rate = None
    resolved_rate_error = None
    try:
        resolved_rate = PurchasePriceSchedule.get_price_for_date(target_date)
    except ValidationError as exc:
        resolved_rate_error = "; ".join(exc.messages)

    return render(
        request,
        'inventory/partials/collection_rate_banner.html',
        {
            'target_date': target_date,
            'resolved_rate': resolved_rate,
            'resolved_rate_error': resolved_rate_error,
        },
    )


# ---------------------------------------------------------------------------
# Module 3: Milk Loading & Dispatch (/inventory/loadings/)
# ---------------------------------------------------------------------------

def _get_loading_context(request, form=None, period=None):
    from apps.finance.models import OperationalExpense, StaffSalarySettlement
    from apps.partners.models import ReceivingCompany

    today = timezone.localdate()
    active_branch = get_active_branch(request)
    all_periods_qs = SettlementPeriod.objects.order_by('-start_date')
    if active_branch is not None:
        all_periods_qs = all_periods_qs.filter(branch=active_branch)

    active_period = period
    if active_period is None:
        raw_p = (request.GET.get('period') or request.POST.get('period') or '').strip()
        if raw_p.isdigit():
            active_period = all_periods_qs.filter(pk=int(raw_p)).first() or SettlementPeriod.objects.filter(pk=int(raw_p)).first()
        if active_period is None:
            active_period = _resolve_active_period(today, branch=active_branch)

    loadings_qs = MilkLoading.objects.select_related(
        'receiving_company', 'settlement_period', 'recorded_by', 'branch'
    ).all()
    if active_branch is not None:
        loadings_qs = loadings_qs.filter(branch=active_branch)
    if active_period is not None:
        period_loadings_qs = loadings_qs.filter(settlement_period=active_period)
    else:
        period_loadings_qs = loadings_qs

    if active_period:
        col_qs = MilkCollection.objects.filter(settlement_period=active_period)
        if active_branch is not None:
            col_qs = col_qs.filter(branch=active_branch)
        col_agg = col_qs.aggregate(
            total_l=Sum('litres_collected'),
            total_cost=Sum('gross_amount'),
            total_comm=Sum('transporter_commission_amount'),
        )
        period_collections_litres = (
            col_agg.get('total_l') or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        period_farmer_milk_cost = (
            col_agg.get('total_cost') or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        period_transporter_commission = (
            col_agg.get('total_comm') or Decimal('0.00')
        ).quantize(Decimal('0.01'))

        ldg_agg = period_loadings_qs.aggregate(
            total_loaded=Sum('litres_loaded'),
            total_accepted=Sum('litres_accepted'),
            total_rev=Sum('total_sales_revenue'),
        )
        period_loaded_litres = (
            ldg_agg.get('total_loaded') or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        period_accepted_litres = (
            ldg_agg.get('total_accepted') or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        period_sales_revenue = (
            ldg_agg.get('total_rev') or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        unpriced_loadings_count = period_loadings_qs.filter(
            selling_price_per_litre__lte=Decimal('0.00')
        ).count()

        exp_qs = OperationalExpense.objects.filter(settlement_period=active_period)
        if active_branch is not None:
            exp_qs = exp_qs.filter(branch=active_branch)
        period_operational_expenses = (
            exp_qs.aggregate(total=Sum('amount')).get('total') or Decimal('0.00')
        ).quantize(Decimal('0.01'))

        sal_qs = StaffSalarySettlement.objects.filter(settlement_period=active_period)
        if active_branch is not None:
            sal_qs = sal_qs.filter(staff_member__branch=active_branch)
        sal_agg = sal_qs.aggregate(b=Sum('base_salary'), a=Sum('allowances'))
        period_staff_salaries = (
            (sal_agg.get('b') or Decimal('0.00')) + (sal_agg.get('a') or Decimal('0.00'))
        ).quantize(Decimal('0.01'))

        opening_stock = active_period.opening_cooler_stock_litres or Decimal('0.00')
        estimated_cooler_balance = (
            opening_stock + period_collections_litres - period_loaded_litres
        ).quantize(Decimal('0.01'))
    else:
        period_collections_litres = Decimal('0.00')
        period_farmer_milk_cost = Decimal('0.00')
        period_transporter_commission = Decimal('0.00')
        period_operational_expenses = Decimal('0.00')
        period_staff_salaries = Decimal('0.00')
        period_loaded_litres = (
            loadings_qs.aggregate(total=Sum('litres_loaded')).get('total') or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        period_accepted_litres = (
            loadings_qs.aggregate(total=Sum('litres_accepted')).get('total') or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        period_sales_revenue = (
            loadings_qs.aggregate(total=Sum('total_sales_revenue')).get('total') or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        unpriced_loadings_count = loadings_qs.filter(selling_price_per_litre__lte=Decimal('0.00')).count()
        estimated_cooler_balance = Decimal('0.00')

    avg_selling_price = (
        (period_sales_revenue / period_accepted_litres).quantize(Decimal('0.01'))
        if period_accepted_litres > Decimal('0.00')
        else Decimal('0.00')
    )
    avg_buying_price = (
        (period_farmer_milk_cost / period_collections_litres).quantize(Decimal('0.01'))
        if period_collections_litres > Decimal('0.00')
        else Decimal('0.00')
    )
    margin_per_litre = (
        (avg_selling_price - avg_buying_price).quantize(Decimal('0.01'))
        if (avg_selling_price > Decimal('0.00') and avg_buying_price > Decimal('0.00'))
        else Decimal('0.00')
    )
    period_gross_trading_spread = (period_sales_revenue - period_farmer_milk_cost).quantize(Decimal('0.01'))
    period_owner_net_profit = (
        period_sales_revenue
        - period_farmer_milk_cost
        - period_transporter_commission
        - period_operational_expenses
        - period_staff_salaries
    ).quantize(Decimal('0.01'))

    collection_vs_loading_variance = (period_collections_litres - period_loaded_litres).quantize(Decimal('0.01'))
    transit_variance_litres = (period_loaded_litres - period_accepted_litres).quantize(Decimal('0.01'))
    daily_trend_rows = compute_period_daily_cooler_trend(active_period) if active_period else []

    if form is None:
        default_load_date = today
        if active_period and not (active_period.start_date <= today <= active_period.end_date):
            default_load_date = active_period.end_date
        form = MilkLoadingForm(initial={
            'loading_date': default_load_date.strftime('%Y-%m-%d'),
        })

    return {
        'loadings': period_loadings_qs[:100],
        'all_periods': all_periods_qs,
        'loading_form': form,
        'active_period': active_period,
        'active_branch': active_branch,
        'searchable_companies': ReceivingCompany.objects.filter(is_active=True).order_by('company_code'),
        'period_collections_litres': period_collections_litres,
        'period_loaded_litres': period_loaded_litres,
        'period_accepted_litres': period_accepted_litres,
        'period_sales_revenue': period_sales_revenue,
        'unpriced_loadings_count': unpriced_loadings_count,
        'period_farmer_milk_cost': period_farmer_milk_cost,
        'period_transporter_commission': period_transporter_commission,
        'period_operational_expenses': period_operational_expenses,
        'period_staff_salaries': period_staff_salaries,
        'period_gross_trading_spread': period_gross_trading_spread,
        'period_owner_net_profit': period_owner_net_profit,
        'avg_selling_price': avg_selling_price,
        'avg_buying_price': avg_buying_price,
        'margin_per_litre': margin_per_litre,
        'collection_vs_loading_variance': collection_vs_loading_variance,
        'transit_variance_litres': transit_variance_litres,
        'estimated_cooler_balance': estimated_cooler_balance,
        'daily_trend_rows': daily_trend_rows,
        'can_record_loading': user_has_role(
            request.user, [ROLE_MANAGER, ROLE_ACCOUNTANT, ROLE_CLERK]
        ),
        'can_update_weighbridge': user_has_role(
            request.user, [ROLE_MANAGER, ROLE_ACCOUNTANT]
        ),
    }


@login_required
def loading_list_view(request):
    context = _get_loading_context(request)
    if request.headers.get('HX-Request'):
        return render(request, 'inventory/partials/loading_section.html', context)
    return render(request, 'inventory/loading_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT, ROLE_CLERK])
@require_http_methods(["POST"])
def loading_create_view(request):
    form = MilkLoadingForm(request.POST, request.FILES)
    if form.is_valid():
        try:
            loading = form.save(commit=False)
            active_branch = get_active_branch(request)
            if loading.branch_id is None and active_branch is not None:
                loading.branch = active_branch
            loading.recorded_by = request.user
            loading.save()
            messages.success(
                request,
                f"Recorded {loading.loading_no}: {loading.litres_loaded} L dispatched to "
                f"{loading.receiving_company.company_name} (Accepted: {loading.litres_accepted} L, "
                f"Revenue: UGX {loading.total_sales_revenue:,.0f})."
            )
            form = None
        except ValidationError as exc:
            if hasattr(exc, 'message_dict'):
                for field, err_list in exc.message_dict.items():
                    for err in err_list:
                        form.add_error(None if field == '__all__' else field, err)
            else:
                for err in exc.messages:
                    form.add_error(None, err)
            messages.error(request, "Could not save milk loading record due to validation error.")
    else:
        for err in form.non_field_errors():
            messages.error(request, str(err))
        if not form.non_field_errors():
            messages.error(request, "Please correct the highlighted errors in the Milk Loading form.")

    context = _get_loading_context(request, form=form)
    if request.headers.get('HX-Request'):
        return render(request, 'inventory/partials/loading_section.html', context)
    return render(request, 'inventory/loading_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["POST"])
def loading_update_acceptance_view(request, pk):
    loading = get_object_or_404(
        MilkLoading.objects.select_related('receiving_company', 'settlement_period'), pk=pk
    )
    try:
        with transaction.atomic():
            if 'litres_accepted' in request.POST and request.POST['litres_accepted'].strip():
                loading.litres_accepted = Decimal(request.POST['litres_accepted'].strip())
            if 'selling_price_per_litre' in request.POST and request.POST['selling_price_per_litre'].strip():
                loading.selling_price_per_litre = Decimal(
                    request.POST['selling_price_per_litre'].strip()
                )
            if 'payment_reference' in request.POST:
                loading.payment_reference = request.POST.get('payment_reference', '').strip()
            if request.FILES.get('payment_proof'):
                loading.payment_proof = request.FILES['payment_proof']
            if 'notes' in request.POST:
                loading.notes = request.POST.get('notes', '').strip()
            loading.save()
            messages.success(
                request,
                f"Updated selling price & weighbridge return for {loading.loading_no}: Accepted "
                f"{loading.litres_accepted} L @ UGX {loading.selling_price_per_litre:,.0f}/L = "
                f"UGX {loading.total_sales_revenue:,.0f} (Transit loss: {loading.transit_loss_litres} L).",
            )
    except (ValidationError, InvalidOperation, ValueError) as exc:
        err_msg = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        messages.error(request, f"Could not update weighbridge return: {err_msg}")

    context = _get_loading_context(request, period=loading.settlement_period)
    if request.headers.get('HX-Request'):
        return render(request, 'inventory/partials/loading_section.html', context)
    return render(request, 'inventory/loading_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["POST"])
def loading_apply_period_selling_price_view(request, period_pk):
    """
    Applies a processor selling price per litre after/at the end of a settlement period
    to matching MilkLoading dispatches so the owner can balance revenue against farmer milk
    costs, transporter commissions, and expenses to know the exact profits made.
    """
    period = get_object_or_404(SettlementPeriod, pk=period_pk)
    raw_price = (request.POST.get('selling_price_per_litre') or '').replace(',', '').strip()
    raw_company = (request.POST.get('receiving_company') or '').strip()
    raw_from = (request.POST.get('date_from') or '').strip()
    raw_to = (request.POST.get('date_to') or '').strip()
    loading_ids = request.POST.getlist('loading_ids')

    try:
        rate = Decimal(raw_price)
        if rate <= Decimal('0.00'):
            raise ValidationError("Selling price per litre must be strictly greater than 0.")

        with transaction.atomic():
            qs = MilkLoading.objects.select_for_update().filter(settlement_period=period)
            active_branch = get_active_branch(request)
            if active_branch is not None:
                qs = qs.filter(branch=active_branch)
            if raw_company.isdigit():
                qs = qs.filter(receiving_company_id=int(raw_company))
            if raw_from:
                qs = qs.filter(loading_date__gte=date.fromisoformat(raw_from))
            if raw_to:
                qs = qs.filter(loading_date__lte=date.fromisoformat(raw_to))
            clean_ids = [int(x) for x in loading_ids if str(x).isdigit()]
            if clean_ids:
                qs = qs.filter(pk__in=clean_ids)

            updated_count = 0
            total_accepted_l = Decimal('0.00')
            total_rev = Decimal('0.00')
            for ldg in list(qs):
                accepted = ldg.litres_accepted if ldg.litres_accepted is not None else ldg.litres_loaded
                rev = (Decimal(str(accepted)) * rate).quantize(Decimal('0.01'))
                MilkLoading.objects.filter(pk=ldg.pk).update(
                    selling_price_per_litre=rate,
                    total_sales_revenue=rev,
                )
                updated_count += 1
                total_accepted_l += Decimal(str(accepted))
                total_rev += rev

        messages.success(
            request,
            f"Period selling price applied: updated {updated_count} dispatch(es) "
            f"({total_accepted_l:,.2f} L accepted) @ UGX {rate:,.0f}/L = UGX {total_rev:,.0f} sales revenue.",
        )
    except (InvalidOperation, ValidationError, ValueError) as exc:
        err_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        messages.error(request, f"Could not apply selling price: {err_msg}")

    context = _get_loading_context(request, period=period)
    if request.headers.get('HX-Request'):
        return render(request, 'inventory/partials/loading_section.html', context)
    return render(request, 'inventory/loading_list.html', context)


# ---------------------------------------------------------------------------
# Module 3: Cooler Reconciliation & Variance Investigation (/inventory/reconciliation/)
# ---------------------------------------------------------------------------

def compute_period_daily_cooler_trend(period: SettlementPeriod):
    """
    Computes a day-by-day mass-balance breakdown and trend across every calendar date
    in `period`:
      - date
      - daily_collected_litres
      - daily_loaded_litres
      - daily_difference_litres (collected - loaded: + build-up, - drawdown)
      - running_expected_stock_litres
      - daily_transit_loss_litres (loaded - accepted)
      - collected_bar_pct, loaded_bar_pct
    """
    if not period:
        return []

    col_by_date = {
        r['collection_date']: Decimal(str(r['litres'] or '0.00')).quantize(Decimal('0.01'))
        for r in MilkCollection.objects.filter(settlement_period=period)
        .values('collection_date')
        .annotate(litres=Sum('litres_collected'))
    }
    load_by_date = {}
    for r in (
        MilkLoading.objects.filter(settlement_period=period)
        .values('loading_date')
        .annotate(loaded=Sum('litres_loaded'), accepted=Sum('litres_accepted'))
    ):
        l_val = Decimal(str(r['loaded'] or '0.00')).quantize(Decimal('0.01'))
        a_val = Decimal(str(r['accepted'] or '0.00')).quantize(Decimal('0.01'))
        load_by_date[r['loading_date']] = {
            'loaded': l_val,
            'accepted': a_val,
            'transit_loss': (l_val - a_val).quantize(Decimal('0.01')),
        }

    running_stock = (
        period.opening_cooler_stock_litres
        if period.opening_cooler_stock_litres is not None
        else Decimal('0.00')
    ).quantize(Decimal('0.01'))

    rows = []
    cur = period.start_date
    max_vol = Decimal('1.00')
    while cur <= period.end_date:
        c_litres = col_by_date.get(cur, Decimal('0.00'))
        l_info = load_by_date.get(cur, {
            'loaded': Decimal('0.00'),
            'accepted': Decimal('0.00'),
            'transit_loss': Decimal('0.00'),
        })
        l_litres = l_info['loaded']
        diff_litres = (c_litres - l_litres).quantize(Decimal('0.01'))
        running_stock = (running_stock + diff_litres).quantize(Decimal('0.01'))
        if c_litres > max_vol:
            max_vol = c_litres
        if l_litres > max_vol:
            max_vol = l_litres
        rows.append({
            'date': cur,
            'daily_collected_litres': c_litres,
            'daily_loaded_litres': l_litres,
            'daily_accepted_litres': l_info['accepted'],
            'daily_difference_litres': diff_litres,
            'running_expected_stock_litres': running_stock,
            'daily_transit_loss_litres': l_info['transit_loss'],
            'has_activity': (c_litres > Decimal('0.00') or l_litres > Decimal('0.00')),
        })
        cur += timedelta(days=1)

    for r in rows:
        r['collected_bar_pct'] = (
            min(100, max(6, int((r['daily_collected_litres'] / max_vol) * 100)))
            if r['daily_collected_litres'] > Decimal('0.00')
            else 0
        )
        r['loaded_bar_pct'] = (
            min(100, max(6, int((r['daily_loaded_litres'] / max_vol) * 100)))
            if r['daily_loaded_litres'] > Decimal('0.00')
            else 0
        )
    return rows


def _get_reconciliation_context(request, period=None, form=None):
    active_branch = get_active_branch(request)
    periods_qs = SettlementPeriod.objects.order_by('-start_date')
    if active_branch is not None:
        periods_qs = periods_qs.filter(branch=active_branch)
    all_periods = list(periods_qs)
    if period is None:
        period_id = request.GET.get('period', '').strip()
        if period_id.isdigit():
            period = periods_qs.filter(pk=int(period_id)).first()
        if not period:
            period = _resolve_active_period(branch=active_branch)

    reconciliation = None
    daily_trend_rows = []
    transporter_deliveries = []
    total_trn_excess = Decimal('0.00')
    total_trn_shortage = Decimal('0.00')
    total_trn_shortage_ugx = Decimal('0.00')

    if period:
        reconciliation, _ = PeriodReconciliation.objects.get_or_create(
            settlement_period=period
        )
        reconciliation.recalculate_from_period()
        daily_trend_rows = compute_period_daily_cooler_trend(period)
        transporter_deliveries = list(
            TransporterCoolerDelivery.objects.filter(settlement_period=period)
            .select_related('transporter', 'recorded_by')
            .order_by('-delivery_date', '-id')
        )
        for td in transporter_deliveries:
            if td.variance_litres > Decimal('0.00'):
                total_trn_excess += td.variance_litres
            elif td.variance_litres < Decimal('0.00'):
                total_trn_shortage += abs(td.variance_litres)
                total_trn_shortage_ugx += td.shortage_value_ugx

    if form is None and reconciliation:
        form = PeriodReconciliationForm(instance=reconciliation)

    return {
        'all_periods': all_periods,
        'selected_period': period,
        'reconciliation': reconciliation,
        'daily_trend_rows': daily_trend_rows,
        'transporter_deliveries': transporter_deliveries,
        'total_trn_excess': total_trn_excess.quantize(Decimal('0.01')),
        'total_trn_shortage': total_trn_shortage.quantize(Decimal('0.01')),
        'total_trn_shortage_ugx': total_trn_shortage_ugx.quantize(Decimal('0.01')),
        'transporters': Transporter.objects.filter(is_active=True),
        'today_iso': timezone.localdate().isoformat(),
        'recon_form': form,
        'can_reconcile': user_has_role(request.user, [ROLE_MANAGER, ROLE_ACCOUNTANT]),
        'can_record_manifest': user_has_role(
            request.user, [ROLE_MANAGER, ROLE_ACCOUNTANT, ROLE_CLERK]
        ),
    }


@login_required
def reconciliation_detail_view(request):
    context = _get_reconciliation_context(request)
    if request.headers.get('HX-Request'):
        return render(request, 'inventory/partials/reconciliation_section.html', context)
    return render(request, 'inventory/reconciliation_detail.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["POST"])
def reconciliation_save_view(request, period_pk):
    period = get_object_or_404(SettlementPeriod, pk=period_pk)
    reconciliation, _ = PeriodReconciliation.objects.get_or_create(settlement_period=period)
    form = PeriodReconciliationForm(request.POST, instance=reconciliation)
    wants_lock = request.POST.get('lock_period') == '1'

    if form.is_valid():
        try:
            with transaction.atomic():
                recon = form.save(commit=False)
                recon.reconciled_by = request.user
                # Sync physical closing dipstick reading back to SettlementPeriod
                period.closing_cooler_stock_litres = recon.physical_closing_stock_litres
                period.save()
                recon.recalculate_from_period(
                    physical_dip_override=recon.physical_closing_stock_litres,
                    save=True,
                )

                if wants_lock:
                    if recon.status == PeriodReconciliation.STATUS_FLAGGED:
                        messages.error(
                            request,
                            "Cannot lock settlement period while cooler variance is Flagged for Investigation. "
                            "Select a Variance Root Cause and enter Investigation Findings first.",
                        )
                    else:
                        if period.status == SettlementPeriod.STATUS_OPEN:
                            period.transition_status(SettlementPeriod.STATUS_RECONCILING, user=request.user)
                        if period.status == SettlementPeriod.STATUS_RECONCILING:
                            period.transition_status(SettlementPeriod.STATUS_LOCKED, user=request.user)
                        messages.success(
                            request,
                            f"Reconciliation verified and '{period.name}' is now LOCKED. "
                            f"Proceed to 15-Day Farmer Settlements to run payroll.",
                        )
                else:
                    messages.success(
                        request,
                        f"Updated Cooler Reconciliation for '{period.name}' — "
                        f"Status: {recon.get_status_display()} (Variance: {recon.variance_litres:+.2f} L).",
                    )
                form = PeriodReconciliationForm(instance=recon)
        except ValidationError as exc:
            for err in exc.messages:
                form.add_error(None, err)
            messages.error(request, "Could not save reconciliation due to validation error.")
    else:
        messages.error(request, "Please correct the highlighted errors in the Reconciliation form.")

    period.refresh_from_db()
    context = _get_reconciliation_context(request, period=period, form=form)
    if request.headers.get('HX-Request'):
        return render(request, 'inventory/partials/reconciliation_section.html', context)
    return render(request, 'inventory/reconciliation_detail.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT, ROLE_CLERK])
@require_http_methods(["POST"])
def transporter_delivery_create_view(request):
    """
    Records a TransporterCoolerDelivery manifest check-in comparing farmer-weighed
    litres on a route/shift against physical litres received into the branch cooler tank.
    """
    raw_trn = (request.POST.get('transporter') or '').strip()
    raw_date = (request.POST.get('delivery_date') or '').strip()
    shift = (request.POST.get('shift') or MilkCollection.SHIFT_MORNING).strip().upper()
    raw_received = (request.POST.get('cooler_received_litres') or '').replace(',', '').strip()
    raw_farmer_l = (request.POST.get('farmer_collected_litres') or '').replace(',', '').strip()
    raw_penalty_rate = (request.POST.get('shortage_penalty_per_litre') or '').replace(',', '').strip()
    notes = (request.POST.get('notes') or '').strip()

    period = None
    try:
        d_date = date.fromisoformat(raw_date) if raw_date else timezone.localdate()
        period = _resolve_active_period(d_date)
        transporter = get_object_or_404(Transporter, pk=int(raw_trn))
        cooler_received = Decimal(raw_received)
        farmer_collected = Decimal(raw_farmer_l) if raw_farmer_l else Decimal('0.00')
        penalty_rate = Decimal(raw_penalty_rate) if raw_penalty_rate else Decimal('0.00')

        manifest, created = TransporterCoolerDelivery.objects.update_or_create(
            transporter=transporter,
            delivery_date=d_date,
            shift=shift,
            defaults={
                'settlement_period': period,
                'farmer_collected_litres': farmer_collected,
                'cooler_received_litres': cooler_received,
                'shortage_penalty_per_litre': penalty_rate,
                'notes': notes,
                'recorded_by': request.user,
            },
        )
        var_label = (
            f"+{manifest.variance_litres} L Excess"
            if manifest.variance_litres > Decimal('0.00')
            else (
                f"{manifest.variance_litres} L Shortage (UGX {manifest.shortage_value_ugx:,.0f} penalty)"
                if manifest.variance_litres < Decimal('0.00')
                else "0.00 L Exact Match"
            )
        )
        messages.success(
            request,
            f"Recorded route manifest {manifest.manifest_no} for {transporter.full_name}: "
            f"Farmer Weighed {manifest.farmer_collected_litres} L vs Cooler Received {manifest.cooler_received_litres} L "
            f"({var_label}).",
        )
    except (ValidationError, InvalidOperation, ValueError) as exc:
        err_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        messages.error(request, f"Could not record transporter cooler check-in: {err_msg}")

    context = _get_reconciliation_context(request, period=period)
    if request.headers.get('HX-Request'):
        return render(request, 'inventory/partials/reconciliation_section.html', context)
    return render(request, 'inventory/reconciliation_detail.html', context)

