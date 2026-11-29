import calendar
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView, LogoutView
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Avg, Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .context_processors import get_active_branch
from .forms import PurchasePriceScheduleForm, SettlementPeriodForm
from .models import Branch, PurchasePriceSchedule, SettlementPeriod
from .permissions import (
    ROLE_ACCOUNTANT,
    ROLE_MANAGER,
    get_user_role,
    role_required,
    user_has_role,
)
from apps.partners.models import Farmer, ReceivingCompany, Transporter


class DairyLoginView(LoginView):
    template_name = 'login.html'
    redirect_authenticated_user = True


class DairyLogoutView(LogoutView):
    next_page = 'core:login'


def _compute_suggested_next_period(latest_period, today: date) -> dict:
    """
    Computes the smart next 15-day accounting window (01-15 or 16-End of Month)
    and carries over the latest period's closing (or opening) cooler stock.
    """
    if latest_period and latest_period.end_date:
        next_start = latest_period.end_date + timedelta(days=1)
        if latest_period.closing_cooler_stock_litres is not None:
            carry_stock = latest_period.closing_cooler_stock_litres
            carry_source = f"Closing stock from {latest_period.name}"
        else:
            carry_stock = latest_period.opening_cooler_stock_litres
            carry_source = f"Opening stock from {latest_period.name}"
    else:
        if today.day <= 15:
            next_start = date(today.year, today.month, 1)
        else:
            next_start = date(today.year, today.month, 16)
        carry_stock = Decimal('0.00')
        carry_source = "Initial cooler baseline"

    last_day_of_month = calendar.monthrange(next_start.year, next_start.month)[1]
    if next_start.day <= 15:
        next_end = date(next_start.year, next_start.month, 15)
        period_num = 1
    else:
        next_end = date(next_start.year, next_start.month, last_day_of_month)
        period_num = 2

    day_span = f"{next_start.day:02d}-{next_end.day:02d}"
    suggested_name = f"{next_start.strftime('%b %Y')} - Period {period_num} ({day_span})"

    return {
        'name': suggested_name,
        'start_date': next_start.strftime('%Y-%m-%d'),
        'end_date': next_end.strftime('%Y-%m-%d'),
        'opening_cooler_stock_litres': f"{carry_stock:.2f}",
        'carry_source': carry_source,
    }


def _annotate_schedules_with_delta(schedules_qs):
    """
    Attaches `delta_ugx`, `delta_pct`, and `delta_direction` ('up', 'down', 'flat', 'initial')
    comparing each schedule to its chronologically preceding schedule.
    """
    chronological = list(schedules_qs.order_by('effective_from'))
    prev_price = None
    for sched in chronological:
        if prev_price is None or prev_price == Decimal('0.00'):
            sched.delta_ugx = None
            sched.delta_pct = None
            sched.delta_direction = 'initial'
        else:
            diff = sched.price_per_litre - prev_price
            pct = (diff / prev_price) * Decimal('100.0')
            sched.delta_ugx = diff
            sched.delta_pct = pct
            if diff > Decimal('0.00'):
                sched.delta_direction = 'up'
            elif diff < Decimal('0.00'):
                sched.delta_direction = 'down'
            else:
                sched.delta_direction = 'flat'
        prev_price = sched.price_per_litre

    # Return in reverse chronological order (-effective_from) for display
    return list(reversed(chronological))


def _compute_period_price_coverage(active_period, schedules_list) -> dict:
    """
    Checks whether every calendar day in `active_period` is covered by a PurchasePriceSchedule.
    """
    if not active_period:
        return {
            'has_period': False,
            'is_fully_covered': False,
            'uncovered_dates': [],
            'covered_days_count': 0,
            'total_days_count': 0,
        }

    total_days = active_period.duration_days
    uncovered = []
    current_day = active_period.start_date
    while current_day <= active_period.end_date:
        covered = any(
            s.effective_from <= current_day and (s.effective_to is None or s.effective_to >= current_day)
            for s in schedules_list
        )
        if not covered:
            uncovered.append(current_day)
        current_day += timedelta(days=1)

    covered_count = total_days - len(uncovered)
    return {
        'has_period': True,
        'period_name': active_period.name,
        'is_fully_covered': len(uncovered) == 0,
        'uncovered_dates': uncovered,
        'uncovered_count': len(uncovered),
        'covered_days_count': covered_count,
        'total_days_count': total_days,
    }


def _get_dashboard_context(
    user,
    price_form=None,
    period_form=None,
    editing_price=None,
    lookup_date=None,
    lookup_result=None,
    lookup_error=None,
    sample_litres=Decimal('100.00'),
    is_oob=False,
    active_branch=None,
):
    today = timezone.localdate()

    # Automatically roll forward 15-day settlement periods once the centre has initialized at least one period
    try:
        if SettlementPeriod.objects.exists():
            SettlementPeriod.get_or_create_for_date(today, branch=active_branch)
    except Exception:
        pass

    schedules_qs = PurchasePriceSchedule.objects.select_related('created_by').all()
    schedules = _annotate_schedules_with_delta(schedules_qs)
    periods_qs = SettlementPeriod.objects.select_related('locked_by', 'branch').all()
    if active_branch is not None:
        periods_qs = periods_qs.filter(branch=active_branch)
    periods = list(periods_qs)

    active_price = None
    try:
        active_price = PurchasePriceSchedule.get_price_for_date(today)
    except ValidationError:
        active_price = schedules[0] if schedules else None

    active_period = next(
        (p for p in periods if p.start_date <= today <= p.end_date),
        next(
            (p for p in periods if p.status in [SettlementPeriod.STATUS_OPEN, SettlementPeriod.STATUS_RECONCILING]),
            periods[0] if periods else None,
        ),
    )

    latest_period_by_end = (
        SettlementPeriod.objects.order_by('-end_date').first()
    )
    suggested_next_period = _compute_suggested_next_period(latest_period_by_end, today)
    period_coverage = _compute_period_price_coverage(active_period, schedules)

    # Elapsed day progress within active_period
    elapsed_days = 0
    progress_pct = 0
    if active_period:
        total_d = max(active_period.duration_days, 1)
        if today < active_period.start_date:
            elapsed_days = 0
        elif today > active_period.end_date:
            elapsed_days = total_d
        else:
            elapsed_days = (today - active_period.start_date).days + 1
        progress_pct = min(100, max(0, int((elapsed_days / total_d) * 100)))

    # Live operational partner metrics from apps.partners (strictly filtered by active_branch when selected)
    farmers_base_qs = Farmer.objects.filter(branch=active_branch) if active_branch is not None else Farmer.objects.all()
    transporters_base_qs = Transporter.objects.filter(branch=active_branch) if active_branch is not None else Transporter.objects.all()

    total_farmers_count = farmers_base_qs.count()
    active_farmers_count = farmers_base_qs.filter(status=Farmer.STATUS_ACTIVE).count()
    suspended_farmers_count = farmers_base_qs.filter(status=Farmer.STATUS_SUSPENDED).count()
    inactive_farmers_count = farmers_base_qs.filter(status=Farmer.STATUS_INACTIVE).count()

    direct_farmers_count = farmers_base_qs.filter(
        status=Farmer.STATUS_ACTIVE,
        default_transporter__isnull=True,
    ).count()
    routed_farmers_count = max(0, active_farmers_count - direct_farmers_count)

    momo_farmers_count = farmers_base_qs.filter(
        payment_preference=Farmer.PAYMENT_MOBILE_MONEY
    ).count()
    cash_farmers_count = farmers_base_qs.filter(
        payment_preference=Farmer.PAYMENT_CASH
    ).count()

    total_transporters_count = transporters_base_qs.count()
    active_transporters_count = transporters_base_qs.filter(is_active=True).count()
    active_routes_count = (
        transporters_base_qs.filter(is_active=True)
        .exclude(route_or_zone='')
        .values('route_or_zone')
        .distinct()
        .count()
    )

    total_companies_count = ReceivingCompany.objects.count()
    active_companies_count = ReceivingCompany.objects.filter(is_active=True).count()
    top_company = (
        ReceivingCompany.objects.filter(is_active=True)
        .order_by('-default_selling_price_per_litre')
        .first()
    )
    gross_spread_per_litre = None
    if top_company and active_price:
        gross_spread_per_litre = (
            top_company.default_selling_price_per_litre - active_price.price_per_litre
        )

    # 1. Visual Analytics: Price & Gross Margin Breakdown
    avg_selling_val = (
        ReceivingCompany.objects.filter(is_active=True)
        .aggregate(avg_rate=Avg('default_selling_price_per_litre'))
        .get('avg_rate')
    ) or Decimal('0.00')
    avg_selling_rate = Decimal(str(avg_selling_val)).quantize(Decimal('0.01'))

    avg_comm_val = (
        Transporter.objects.filter(is_active=True)
        .aggregate(avg_comm=Avg('commission_per_litre'))
        .get('avg_comm')
    ) or Decimal('0.00')
    avg_commission_rate = Decimal(str(avg_comm_val)).quantize(Decimal('0.01'))

    buying_rate = active_price.price_per_litre if active_price else Decimal('0.00')
    gross_spread = (
        (avg_selling_rate - buying_rate)
        if (active_price and avg_selling_rate > Decimal('0.00'))
        else Decimal('0.00')
    )
    net_centre_margin = (
        (avg_selling_rate - buying_rate - avg_commission_rate)
        if (active_price and avg_selling_rate > Decimal('0.00'))
        else Decimal('0.00')
    )

    scale_max = max(avg_selling_rate, buying_rate, Decimal('1.00'))
    buying_bar_pct = min(100, max(8, int((buying_rate / scale_max) * 100))) if buying_rate > 0 else 0
    selling_bar_pct = min(100, max(8, int((avg_selling_rate / scale_max) * 100))) if avg_selling_rate > 0 else 0
    comm_bar_pct = min(100, max(5, int((avg_commission_rate / scale_max) * 100))) if avg_commission_rate > 0 else 0
    net_bar_pct = min(100, max(6, int((max(Decimal('0.00'), net_centre_margin) / scale_max) * 100))) if net_centre_margin > 0 else 0

    chrono_schedules = list(reversed(schedules[:6]))
    max_hist_price = max(
        [s.price_per_litre for s in chrono_schedules] + [avg_selling_rate, buying_rate],
        default=Decimal('1500.00'),
    )
    chart_top_ugx = (
        int(((max_hist_price if max_hist_price > 0 else Decimal('1500.00')) + Decimal('199')) // Decimal('200')) * 200
    )
    chart_top_dec = Decimal(str(max(chart_top_ugx, 400)))
    y_axis_ticks = [
        int(chart_top_dec),
        int((chart_top_dec * Decimal('0.75')).quantize(Decimal('1'))),
        int((chart_top_dec * Decimal('0.50')).quantize(Decimal('1'))),
        int((chart_top_dec * Decimal('0.25')).quantize(Decimal('1'))),
        0,
    ]

    price_trend_points = []
    for s in chrono_schedules:
        h_pct = min(100, max(12, int((s.price_per_litre / chart_top_dec) * 100)))
        price_trend_points.append({
            'label': s.effective_from.strftime('%d %b'),
            'price': s.price_per_litre,
            'is_open': s.effective_to is None,
            'height_pct': h_pct,
        })

    margin_analytics = {
        'has_data': bool(active_price or active_companies_count > 0),
        'buying_rate': buying_rate,
        'avg_selling_rate': avg_selling_rate,
        'avg_commission_rate': avg_commission_rate,
        'gross_spread': gross_spread,
        'net_centre_margin': net_centre_margin,
        'buying_bar_pct': buying_bar_pct,
        'selling_bar_pct': selling_bar_pct,
        'comm_bar_pct': comm_bar_pct,
        'net_bar_pct': net_bar_pct,
        'y_axis_ticks': y_axis_ticks,
        'price_trend_points': price_trend_points,
    }

    # 2. Visual Analytics: Farmer Network & Payout Distribution (Mutually Exclusive Donut Math)
    denom_f = max(total_farmers_count, 1)
    denom_act = max(active_farmers_count, 1)
    momo_pct = round((momo_farmers_count / denom_f) * 100) if total_farmers_count else 0
    cash_pct = max(0, 100 - momo_pct) if total_farmers_count else 0
    routed_pct = round((routed_farmers_count / denom_act) * 100) if active_farmers_count else 0
    direct_pct = max(0, 100 - routed_pct) if active_farmers_count else 0
    active_status_pct = round((active_farmers_count / denom_f) * 100) if total_farmers_count else 0

    circumference = 276.46
    if total_farmers_count > 0:
        momo_dash = round((momo_pct / 100.0) * circumference, 2)
        cash_dash = round(max(0.0, circumference - momo_dash), 2)
        cash_offset = round(-momo_dash, 2)
    else:
        momo_dash = 0.0
        cash_dash = 0.0
        cash_offset = 0.0

    farmer_analytics = {
        'has_data': total_farmers_count > 0,
        'total_count': total_farmers_count,
        'active_count': active_farmers_count,
        'suspended_count': suspended_farmers_count,
        'inactive_count': inactive_farmers_count,
        'momo_count': momo_farmers_count,
        'cash_count': cash_farmers_count,
        'momo_pct': momo_pct,
        'cash_pct': cash_pct,
        'routed_count': routed_farmers_count,
        'direct_count': direct_farmers_count,
        'routed_pct': routed_pct,
        'direct_pct': direct_pct,
        'active_status_pct': active_status_pct,
        'circumference': circumference,
        'momo_dash': momo_dash,
        'cash_dash': cash_dash,
        'cash_offset': cash_offset,
    }

    # 3. Visual Analytics: Collection Route Capacity & Commission Bars
    transporters_annotated = list(
        Transporter.objects.annotate(farmer_count=Count('assigned_farmers'))
        .order_by('-farmer_count', 'transporter_code')
    )
    max_route_farmers = max((t.farmer_count for t in transporters_annotated), default=1) or 1
    route_items = []
    for t in transporters_annotated:
        share_pct = round((t.farmer_count / denom_f) * 100) if total_farmers_count else 0
        bar_pct = min(100, max(8 if t.farmer_count > 0 else 0, round((t.farmer_count / max_route_farmers) * 100)))
        route_items.append({
            'code': t.transporter_code,
            'name': t.full_name,
            'route': t.route_or_zone or 'Unassigned Zone',
            'vehicle': t.vehicle_reg_no or '—',
            'commission': t.commission_per_litre,
            'is_active': t.is_active,
            'farmer_count': t.farmer_count,
            'share_pct': share_pct,
            'bar_pct': bar_pct,
        })

    route_analytics = {
        'has_data': len(route_items) > 0,
        'routes': route_items,
    }

    # 4. Live Inventory & Finance Metrics (Active 15-Day Period + Open Balances)
    from apps.finance.models import FarmerAdvance, FarmerSettlement, OperationalExpense
    from apps.inventory.models import MilkCollection, MilkLoading

    def _dec_sum(qs, field):
        val = qs.aggregate(total=Sum(field)).get('total')
        return Decimal(str(val or '0.00')).quantize(Decimal('0.01'))

    if active_period:
        p_col_qs = MilkCollection.objects.filter(settlement_period=active_period)
        p_load_qs = MilkLoading.objects.filter(settlement_period=active_period)
        p_stl_qs = FarmerSettlement.objects.filter(settlement_period=active_period)
        p_exp_qs = OperationalExpense.objects.filter(
            Q(settlement_period=active_period)
            | (
                Q(settlement_period__isnull=True)
                & Q(expense_date__gte=active_period.start_date)
                & Q(expense_date__lte=active_period.end_date)
            )
        )
        period_collected_litres = _dec_sum(p_col_qs, 'litres_collected')
        period_farmer_gross_ugx = _dec_sum(p_col_qs, 'gross_amount')
        period_dispatched_litres = _dec_sum(p_load_qs, 'litres_loaded')
        period_sales_revenue_ugx = _dec_sum(p_load_qs, 'total_sales_revenue')
        live_cooler_balance_litres = (
            active_period.opening_cooler_stock_litres
            + period_collected_litres
            - period_dispatched_litres
        ).quantize(Decimal('0.01'))
        unpaid_settlement_balance_ugx = _dec_sum(p_stl_qs, 'balance_payable')
        period_expenses_ugx = _dec_sum(p_exp_qs, 'amount')
    else:
        period_collected_litres = Decimal('0.00')
        period_farmer_gross_ugx = Decimal('0.00')
        period_dispatched_litres = Decimal('0.00')
        period_sales_revenue_ugx = Decimal('0.00')
        live_cooler_balance_litres = Decimal('0.00')
        unpaid_settlement_balance_ugx = _dec_sum(FarmerSettlement.objects.all(), 'balance_payable')
        period_expenses_ugx = Decimal('0.00')

    outstanding_advances_ugx = _dec_sum(
        FarmerAdvance.objects.exclude(outstanding_balance__lte=Decimal('0.00')),
        'outstanding_balance',
    )

    p_form = price_form or PurchasePriceScheduleForm()
    s_form = period_form or SettlementPeriodForm()

    default_payout = (active_price.price_per_litre * sample_litres) if active_price else None
    settings_drawer_open = bool(editing_price or p_form.errors or s_form.errors)

    return {
        'today': today,
        'user_role': get_user_role(user),
        'is_manager': user_has_role(user, [ROLE_MANAGER]),
        'can_manage_periods': user_has_role(user, [ROLE_MANAGER, ROLE_ACCOUNTANT]),
        'schedules': schedules,
        'periods': periods,
        'active_price': active_price,
        'active_period': active_period,
        'active_period_elapsed_days': elapsed_days,
        'active_period_progress_pct': progress_pct,
        'suggested_next_period': suggested_next_period,
        'period_coverage': period_coverage,
        'total_farmers_count': total_farmers_count,
        'active_farmers_count': active_farmers_count,
        'direct_farmers_count': direct_farmers_count,
        'routed_farmers_count': routed_farmers_count,
        'total_transporters_count': total_transporters_count,
        'active_transporters_count': active_transporters_count,
        'active_routes_count': active_routes_count,
        'total_companies_count': total_companies_count,
        'active_companies_count': active_companies_count,
        'top_company': top_company,
        'gross_spread_per_litre': gross_spread_per_litre,
        'period_collected_litres': period_collected_litres,
        'period_farmer_gross_ugx': period_farmer_gross_ugx,
        'period_dispatched_litres': period_dispatched_litres,
        'period_sales_revenue_ugx': period_sales_revenue_ugx,
        'live_cooler_balance_litres': live_cooler_balance_litres,
        'outstanding_advances_ugx': outstanding_advances_ugx,
        'unpaid_settlement_balance_ugx': unpaid_settlement_balance_ugx,
        'period_expenses_ugx': period_expenses_ugx,
        'margin_analytics': margin_analytics,
        'farmer_analytics': farmer_analytics,
        'route_analytics': route_analytics,
        'price_form': p_form,
        'period_form': s_form,
        'editing_price': editing_price,
        'price_drawer_open': bool(editing_price or p_form.errors),
        'period_drawer_open': bool(s_form.errors),
        'settings_drawer_open': settings_drawer_open,
        'lookup_date': lookup_date or today.strftime('%Y-%m-%d'),
        'sample_litres': sample_litres,
        'default_payout': default_payout,
        'lookup_result': lookup_result,
        'lookup_error': lookup_error,
        'is_oob': is_oob,
    }


@login_required
def dashboard_view(request):
    """
    Main Phase 1 Core Dashboard & Configuration view.
    """
    context = _get_dashboard_context(request.user, active_branch=get_active_branch(request))
    return render(request, 'core/dashboard.html', context)


@login_required
@role_required([ROLE_MANAGER])
@require_http_methods(["POST"])
def create_or_update_price_schedule(request, pk=None):
    """
    HTMX/standard endpoint allowing Manager users to:
    1) Set or update a General PurchasePriceSchedule for a 15-day period or changing date sub-ranges
       (e.g. 1st-7th, 8th-15th) and automatically apply that rate to unpaid collections in that date window, OR
    2) Filter and apply a Specific Negotiated Buying Price to selected individual or small farmers
       who directly negotiated with the buyer (`pricing_scope == 'SPECIFIC'`).
    """
    from apps.finance.services import apply_batch_farmer_pricing
    from apps.inventory.models import MilkCollection

    instance = get_object_or_404(PurchasePriceSchedule, pk=pk) if pk else None
    pricing_scope = (request.POST.get('pricing_scope') or 'GENERAL').strip().upper()
    auto_close_previous = request.POST.get('auto_close_previous') == 'on'
    raw_from = request.POST.get('effective_from', '').strip()
    raw_to = request.POST.get('effective_to', '').strip()

    if pricing_scope == 'SPECIFIC' and not instance:
        raw_price = (request.POST.get('price_per_litre') or '').replace(',', '').strip()
        parsed_from = date.fromisoformat(raw_from) if raw_from else None
        parsed_to = date.fromisoformat(raw_to) if raw_to else None
        code_from = (request.POST.get('farmer_code_from') or '').strip()
        code_to = (request.POST.get('farmer_code_to') or '').strip()
        farmer_ids = request.POST.getlist('farmer_ids')
        village = (request.POST.get('village') or '').strip()
        transporter_id = (request.POST.get('transporter') or '').strip()
        raw_max_l = (request.POST.get('max_period_litres') or '').replace(',', '').strip()
        raw_min_l = (request.POST.get('min_period_litres') or '').replace(',', '').strip()
        try:
            rate = Decimal(raw_price)
            max_l = Decimal(raw_max_l) if raw_max_l else None
            min_l = Decimal(raw_min_l) if raw_min_l else None
            if not (farmer_ids or code_from or code_to or village or transporter_id or max_l is not None or min_l is not None):
                raise ValidationError(
                    "In Specific / Negotiated Farmer Pricing mode, please select at least one farmer checkbox or filter (Code Range, Max Litres, Village, or Route)."
                )
            res = apply_batch_farmer_pricing(
                settlement_period=None,
                price_per_litre=rate,
                date_from=parsed_from,
                date_to=parsed_to,
                farmer_code_from=code_from,
                farmer_code_to=code_to,
                farmer_ids=farmer_ids,
                village=village,
                transporter_id=transporter_id,
                max_period_litres=max_l,
                min_period_litres=min_l,
                user=request.user,
            )
            messages.success(
                request,
                f"Negotiated farmer price applied: updated {res['updated_count']} collection(s) "
                f"({res['total_litres_repriced']:,.2f} L) to UGX {res['applied_rate']:,.0f}/L.",
            )
        except (InvalidOperation, ValidationError, ValueError) as exc:
            err_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)
            messages.error(request, f"Could not apply negotiated farmer price: {err_msg}")

        referer = request.META.get('HTTP_REFERER')
        if referer and not request.headers.get('HX-Request'):
            return redirect(referer)
        return redirect('core:dashboard')

    try:
        with transaction.atomic():
            if not instance and auto_close_previous and raw_from:
                try:
                    parsed_from = date.fromisoformat(raw_from)
                    parsed_to = date.fromisoformat(raw_to) if raw_to else None
                    if parsed_to is None or parsed_to >= parsed_from:
                        # 1. Trim or split any schedule starting strictly before parsed_from that extends into/past parsed_from
                        prior_overlapping = list(
                            PurchasePriceSchedule.objects.filter(
                                effective_from__lt=parsed_from
                            ).filter(
                                Q(effective_to__isnull=True) | Q(effective_to__gte=parsed_from)
                            )
                        )
                        for prior in prior_overlapping:
                            old_to = prior.effective_to
                            prior.effective_to = parsed_from - timedelta(days=1)
                            prior.save()
                            # If prior extended strictly beyond parsed_to, preserve the tail segment after parsed_to
                            if parsed_to is not None and (old_to is None or old_to > parsed_to):
                                PurchasePriceSchedule.objects.create(
                                    effective_from=parsed_to + timedelta(days=1),
                                    effective_to=old_to,
                                    price_per_litre=prior.price_per_litre,
                                    notes=prior.notes,
                                    created_by=request.user,
                                )

                        # 2. Adjust or replace any schedule starting on or after parsed_from that overlaps [parsed_from, parsed_to]
                        later_qs = PurchasePriceSchedule.objects.filter(
                            effective_from__gte=parsed_from
                        )
                        if parsed_to is not None:
                            later_qs = later_qs.filter(effective_from__lte=parsed_to)

                        for s in list(later_qs):
                            if parsed_to is None or (s.effective_to is not None and s.effective_to <= parsed_to):
                                MilkCollection.objects.filter(price_schedule=s).update(price_schedule=None)
                                s.delete()
                            else:
                                s.effective_from = parsed_to + timedelta(days=1)
                                s.save()
                except ValueError:
                    pass

            form = PurchasePriceScheduleForm(request.POST, instance=instance)
            if form.is_valid():
                schedule = form.save(commit=False)
                if not schedule.pk:
                    schedule.created_by = request.user
                schedule.save()
                # Retroactively price unpaid collections in [schedule.effective_from, schedule.effective_to]
                res = apply_batch_farmer_pricing(
                    settlement_period=None,
                    price_per_litre=schedule.price_per_litre,
                    date_from=schedule.effective_from,
                    date_to=schedule.effective_to,
                    user=request.user,
                )
                MilkCollection.objects.filter(
                    collection_date__gte=schedule.effective_from,
                    **(
                        {'collection_date__lte': schedule.effective_to}
                        if schedule.effective_to is not None
                        else {}
                    ),
                ).update(price_schedule=schedule)
                action_word = "updated" if instance else "created"
                messages.success(
                    request,
                    f"General buying price schedule ({schedule}) {action_word} and applied to "
                    f"{res['updated_count']} collection(s) ({res['total_litres_repriced']:,.2f} L)."
                )
                form = PurchasePriceScheduleForm()
                instance = None
            else:
                transaction.set_rollback(True)
                for err in form.non_field_errors():
                    messages.error(request, str(err))
                if not form.non_field_errors():
                    messages.error(request, "Please correct the highlighted errors in the Price Schedule form.")
    except ValidationError as exc:
        form = PurchasePriceScheduleForm(request.POST, instance=instance)
        form.is_valid()
        for err in exc.messages:
            form.add_error(None, err)
        messages.error(request, "Could not save price schedule due to date conflict or validation error.")

    is_htmx = bool(request.headers.get('HX-Request'))
    if not is_htmx and request.POST.get('quick_modal') == '1' and not form.errors:
        referer = request.META.get('HTTP_REFERER')
        if referer:
            return redirect(referer)
        return redirect('core:dashboard')

    context = _get_dashboard_context(
        request.user,
        price_form=form,
        editing_price=instance,
        is_oob=is_htmx,
    )
    if is_htmx:
        return render(request, 'core/partials/price_section.html', context)
    return render(request, 'core/dashboard.html', context)


@login_required
@role_required([ROLE_MANAGER])
@require_http_methods(["GET"])
def edit_price_schedule_form(request, pk):
    """Load an existing PurchasePriceSchedule into the HTMX form for editing (Manager only)."""
    instance = get_object_or_404(PurchasePriceSchedule, pk=pk)
    form = PurchasePriceScheduleForm(instance=instance)
    context = _get_dashboard_context(request.user, price_form=form, editing_price=instance)
    if request.headers.get('HX-Request'):
        return render(request, 'core/partials/price_section.html', context)
    return render(request, 'core/dashboard.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["POST"])
def create_settlement_period(request):
    """
    HTMX/standard endpoint to create a new 15-Day SettlementPeriod
    or auto-initialize today's 15-day window in 1 click.
    """
    active_branch = get_active_branch(request)
    if request.POST.get('auto_init_today') == '1':
        period = SettlementPeriod.get_or_create_for_date(timezone.localdate(), branch=active_branch)
        messages.success(
            request,
            f"Active 15-day settlement window '{period.name}' initialized automatically."
        )
        if not request.headers.get('HX-Request'):
            return redirect('core:dashboard')
        context = _get_dashboard_context(request.user, is_oob=True, active_branch=active_branch)
        return render(request, 'core/partials/period_section.html', context)

    form = SettlementPeriodForm(request.POST)
    if form.is_valid():
        try:
            period = form.save(commit=False)
            if period.branch_id is None and active_branch is not None:
                period.branch = active_branch
            period.save()
            messages.success(
                request,
                f"Settlement period '{period.name}' created successfully."
            )
            form = SettlementPeriodForm()
        except ValidationError as exc:
            if hasattr(exc, 'message_dict'):
                for field, err_list in exc.message_dict.items():
                    for err in err_list:
                        if field == '__all__':
                            form.add_error(None, err)
                        else:
                            form.add_error(field, err)
            else:
                for err in exc.messages:
                    form.add_error(None, err)
            messages.error(request, "Could not save settlement period due to validation error.")
    else:
        for err in form.non_field_errors():
            messages.error(request, str(err))
        if not form.non_field_errors():
            messages.error(request, "Please correct the highlighted errors in the Settlement Period form.")

    is_htmx = bool(request.headers.get('HX-Request'))
    context = _get_dashboard_context(request.user, period_form=form, is_oob=is_htmx)
    if is_htmx:
        return render(request, 'core/partials/period_section.html', context)
    return render(request, 'core/dashboard.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["POST"])
def transition_settlement_period(request, pk):
    """
    HTMX/standard endpoint to transition a SettlementPeriod status:
    Supports forward transitions (OPEN -> RECONCILING -> LOCKED -> SETTLED)
    and audit rollbacks (RECONCILING -> OPEN, LOCKED -> RECONCILING).
    """
    period = get_object_or_404(SettlementPeriod, pk=pk)
    target_status = (
        request.POST.get('target_status')
        or request.POST.get('new_status')
        or ''
    ).strip().upper()
    closing_stock_raw = request.POST.get('closing_cooler_stock_litres', '').strip()

    try:
        if closing_stock_raw != '':
            try:
                period.closing_cooler_stock_litres = Decimal(closing_stock_raw)
            except InvalidOperation:
                raise ValidationError({
                    'closing_cooler_stock_litres': ['Enter a valid decimal number for closing cooler stock.']
                })

        period.transition_status(target_status, user=request.user)
        messages.success(
            request,
            f"Period '{period.name}' transitioned to {period.get_status_display()}."
        )
    except ValidationError as exc:
        err_msg = "; ".join(exc.messages)
        messages.error(request, f"Cannot transition period: {err_msg}")

    is_htmx = bool(request.headers.get('HX-Request'))
    context = _get_dashboard_context(request.user, is_oob=is_htmx)
    if is_htmx:
        return render(request, 'core/partials/period_section.html', context)
    return redirect('core:dashboard')


@login_required
@require_http_methods(["GET"])
def check_price_for_date_view(request):
    """
    HTMX endpoint to test `PurchasePriceSchedule.get_price_for_date(target_date)`
    and calculate estimated payout for `sample_litres` (default 100 L).
    """
    date_str = request.GET.get('target_date', '').strip()
    litres_raw = request.GET.get('sample_litres', '100').strip()
    lookup_result = None
    lookup_error = None
    calculated_payout = None

    try:
        sample_litres = Decimal(litres_raw) if litres_raw else Decimal('100.00')
        if sample_litres <= Decimal('0.00'):
            sample_litres = Decimal('100.00')
    except InvalidOperation:
        sample_litres = Decimal('100.00')

    if not date_str:
        lookup_error = "Please select a target date to check."
    else:
        try:
            parsed_date = date.fromisoformat(date_str)
            lookup_result = PurchasePriceSchedule.get_price_for_date(parsed_date)
            calculated_payout = (lookup_result.price_per_litre * sample_litres).quantize(Decimal('0.01'))
        except ValueError:
            lookup_error = "Invalid date format. Please use YYYY-MM-DD."
        except ValidationError as exc:
            lookup_error = "; ".join(exc.messages)

    context = {
        'lookup_date': date_str,
        'sample_litres': sample_litres,
        'calculated_payout': calculated_payout,
        'lookup_result': lookup_result,
        'lookup_error': lookup_error,
    }
    return render(request, 'core/partials/price_lookup_result.html', context)


@login_required
@require_http_methods(["POST"])
def switch_branch_view(request):
    """Switches the user's active branch in session ('ALL' for consolidated multi-branch view)."""
    branch_raw = (request.POST.get('branch') or 'ALL').strip()
    if branch_raw == 'ALL':
        request.session['active_branch_id'] = 'ALL'
        messages.info(request, "Switched to All Branches (Consolidated Multi-Branch View).")
    elif branch_raw.isdigit():
        branch = Branch.objects.filter(pk=int(branch_raw), is_active=True).first()
        if branch:
            request.session['active_branch_id'] = branch.pk
            messages.success(request, f"Switched active collection branch to {branch.name} ({branch.branch_code}).")
    referer = request.META.get('HTTP_REFERER')
    return redirect(referer or 'core:dashboard')


@login_required
@role_required([ROLE_MANAGER])
@require_http_methods(["POST"])
def create_branch_view(request):
    """Creates a new Collection Branch (e.g. BRN-002) and switches to it."""
    branch_code = (request.POST.get('branch_code') or '').strip().upper()
    name = (request.POST.get('name') or '').strip()
    location = (request.POST.get('location') or '').strip()
    cap_raw = (request.POST.get('cooler_capacity_litres') or '5000').replace(',', '').strip()
    try:
        cap = Decimal(cap_raw)
        create_kwargs = {
            'name': name,
            'location': location,
            'cooler_capacity_litres': cap,
            'is_active': True,
        }
        if branch_code:
            create_kwargs['branch_code'] = branch_code
        branch = Branch.objects.create(**create_kwargs)
        request.session['active_branch_id'] = branch.pk
        messages.success(
            request,
            f"Created branch {branch.branch_code} ({branch.name}) with {branch.cooler_capacity_litres:,.0f} L cooler capacity.",
        )
    except (ValidationError, InvalidOperation, Exception) as exc:
        err_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        messages.error(request, f"Could not create branch: {err_msg}")
    if request.headers.get('HX-Request'):
        return render(request, 'core/partials/branch_section.html', _get_branch_context(request))
    referer = request.META.get('HTTP_REFERER')
    return redirect(referer or 'core:branch_list')


def _get_branch_context(request):
    from apps.finance.models import OperationalExpense, StaffMember
    from apps.inventory.models import MilkCollection, MilkLoading

    branches = list(
        Branch.objects.annotate(
            farmer_count=Count('farmers', distinct=True),
            transporter_count=Count('transporters', distinct=True),
            period_count=Count('settlement_periods', distinct=True),
            staff_count=Count('staff_members', distinct=True),
        ).order_by('branch_code')
    )
    for b in branches:
        b.collected_litres = (
            MilkCollection.objects.filter(branch=b).aggregate(t=Sum('litres_collected')).get('t')
            or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        b.loaded_litres = (
            MilkLoading.objects.filter(branch=b).aggregate(t=Sum('litres_loaded')).get('t')
            or Decimal('0.00')
        ).quantize(Decimal('0.01'))
        b.expenses_ugx = (
            OperationalExpense.objects.filter(branch=b).aggregate(t=Sum('amount')).get('t')
            or Decimal('0.00')
        ).quantize(Decimal('0.01'))

    return {
        'branches': branches,
        'active_branch': get_active_branch(request),
        'is_manager': user_has_role(request.user, [ROLE_MANAGER]),
    }


@login_required
def branch_list_view(request):
    """Dedicated Multi-Branch Management & Comparison Page (/branches/)."""
    ctx = _get_branch_context(request)
    if request.headers.get('HX-Request'):
        return render(request, 'core/partials/branch_section.html', ctx)
    return render(request, 'core/branch_list.html', ctx)


@login_required
@role_required([ROLE_MANAGER])
@require_http_methods(["POST"])
def branch_save_view(request, pk):
    branch = get_object_or_404(Branch, pk=pk)
    name = (request.POST.get('name') or '').strip()
    location = (request.POST.get('location') or '').strip()
    cap_raw = (request.POST.get('cooler_capacity_litres') or '5000').replace(',', '').strip()
    try:
        if name:
            branch.name = name
        branch.location = location
        branch.cooler_capacity_litres = Decimal(cap_raw)
        branch.save()
        messages.success(request, f"Updated branch {branch.branch_code} ({branch.name}).")
    except (ValidationError, InvalidOperation, Exception) as exc:
        err_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        messages.error(request, f"Could not update branch: {err_msg}")
    ctx = _get_branch_context(request)
    if request.headers.get('HX-Request'):
        return render(request, 'core/partials/branch_section.html', ctx)
    return redirect('core:branch_list')


@login_required
@role_required([ROLE_MANAGER])
@require_http_methods(["POST"])
def branch_toggle_view(request, pk):
    branch = get_object_or_404(Branch, pk=pk)
    branch.is_active = not branch.is_active
    branch.save()
    state_label = "Activated" if branch.is_active else "Deactivated"
    messages.success(request, f"{state_label} branch {branch.branch_code} ({branch.name}).")
    ctx = _get_branch_context(request)
    if request.headers.get('HX-Request'):
        return render(request, 'core/partials/branch_section.html', ctx)
    return redirect('core:branch_list')


@login_required
@role_required([ROLE_MANAGER])
@require_http_methods(["POST"])
def clear_all_data_view(request):
    """Clears all business/demo records across all modules while preserving RBAC roles and login users."""
    from django.core.management import call_command

    call_command('init_dairy_roles', purge_demo=True, verbosity=0)
    request.session['active_branch_id'] = 'ALL'
    messages.success(
        request,
        "All business data has been cleared. The system is now completely fresh (staff login accounts preserved).",
    )
    return redirect('core:dashboard')


