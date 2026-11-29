import calendar
from datetime import date
from django.core.exceptions import ValidationError
from django.utils import timezone

from .models import Branch, PurchasePriceSchedule, SettlementPeriod
from .permissions import (
    ROLE_ACCOUNTANT,
    ROLE_CLERK,
    ROLE_MANAGER,
    get_user_role,
    user_has_role,
)


def get_active_branch(request):
    """
    Returns the active Branch selected in the user's session, or None when 'ALL'
    (Consolidated Multi-Branch mode) is selected or no branches exist yet.
    """
    if request is None or not hasattr(request, 'session'):
        return None
    raw = str(request.session.get('active_branch_id', 'ALL')).strip()
    if raw == 'ALL' or not raw.isdigit():
        return None
    return Branch.objects.filter(pk=int(raw), is_active=True).first()



def dairy_role_context(request):
    """
    Injects role flags, role badge labels, and live global operational status
    (today's effective milk buying price, active 15-day settlement period,
    and quick date-range presets for 1st-10th, 11th-15th, or whole period)
    into all templates across all apps.
    """
    user = getattr(request, 'user', None)
    today = timezone.localdate()

    global_active_price = None
    global_active_period = None
    global_recent_schedules = []

    last_day = calendar.monthrange(today.year, today.month)[1]
    if today.day <= 15:
        default_period_start = date(today.year, today.month, 1)
        default_period_end = date(today.year, today.month, 15)
    else:
        default_period_start = date(today.year, today.month, 16)
        default_period_end = date(today.year, today.month, last_day)

    if user and user.is_authenticated:
        try:
            global_active_price = PurchasePriceSchedule.get_price_for_date(today)
        except ValidationError:
            global_active_price = (
                PurchasePriceSchedule.objects.filter(effective_to__isnull=True).first()
                or PurchasePriceSchedule.objects.first()
            )

        try:
            if SettlementPeriod.objects.exists():
                global_active_period = SettlementPeriod.get_or_create_for_date(today)
            else:
                global_active_period = None
        except Exception:
            global_active_period = (
                SettlementPeriod.objects.filter(
                    status__in=[SettlementPeriod.STATUS_OPEN, SettlementPeriod.STATUS_RECONCILING]
                )
                .order_by('-start_date')
                .first()
            ) or SettlementPeriod.objects.first()

        global_recent_schedules = list(
            PurchasePriceSchedule.objects.order_by('-effective_from')[:5]
        )

    ref_date = global_active_period.start_date if global_active_period else today
    ref_last_day = calendar.monthrange(ref_date.year, ref_date.month)[1]
    whole_start = global_active_period.start_date if global_active_period else default_period_start
    whole_end = global_active_period.end_date if global_active_period else default_period_end

    global_price_presets = {
        'whole_period_from': whole_start.strftime('%Y-%m-%d'),
        'whole_period_to': whole_end.strftime('%Y-%m-%d'),
        'whole_period_label': f"Whole Period ({whole_start.strftime('%d %b')} – {whole_end.strftime('%d %b')})",
        'r1_10_from': date(ref_date.year, ref_date.month, 1).strftime('%Y-%m-%d'),
        'r1_10_to': date(ref_date.year, ref_date.month, 10).strftime('%Y-%m-%d'),
        'r11_15_from': date(ref_date.year, ref_date.month, 11).strftime('%Y-%m-%d'),
        'r11_15_to': date(ref_date.year, ref_date.month, 15).strftime('%Y-%m-%d'),
        'r1_5_from': date(ref_date.year, ref_date.month, 1).strftime('%Y-%m-%d'),
        'r1_5_to': date(ref_date.year, ref_date.month, 5).strftime('%Y-%m-%d'),
        'r6_10_from': date(ref_date.year, ref_date.month, 6).strftime('%Y-%m-%d'),
        'r6_10_to': date(ref_date.year, ref_date.month, 10).strftime('%Y-%m-%d'),
        'r16_25_from': date(ref_date.year, ref_date.month, 16).strftime('%Y-%m-%d'),
        'r16_25_to': date(ref_date.year, ref_date.month, 25).strftime('%Y-%m-%d'),
        'r26_end_from': date(ref_date.year, ref_date.month, 26).strftime('%Y-%m-%d'),
        'r26_end_to': date(ref_date.year, ref_date.month, ref_last_day).strftime('%Y-%m-%d'),
    }

    global_alert_count = 0
    global_branches = []
    global_active_branch = None
    global_branch_mode = 'ALL'
    global_farmers_for_pricing = []
    global_villages_for_pricing = []
    global_transporters_for_pricing = []

    if user and user.is_authenticated:
        if not global_active_price:
            global_alert_count += 1
        if not global_active_period:
            global_alert_count += 1
        try:
            from decimal import Decimal
            from django.db.models import Sum
            from apps.partners.models import Farmer, Transporter
            from apps.inventory.models import MilkCollection

            global_branches = list(Branch.objects.filter(is_active=True).order_by('branch_code'))
            global_active_branch = get_active_branch(request)
            global_branch_mode = str(global_active_branch.pk) if global_active_branch else 'ALL'

            f_qs = Farmer.objects.filter(status=Farmer.STATUS_ACTIVE).select_related('default_transporter').order_by('farmer_code')
            t_qs = Transporter.objects.filter(is_active=True).order_by('transporter_code')
            if global_active_branch:
                f_qs = f_qs.filter(branch=global_active_branch)
                t_qs = t_qs.filter(branch=global_active_branch)

            litres_by_farmer = {}
            if global_active_period:
                rows = (
                    MilkCollection.objects.filter(settlement_period=global_active_period)
                    .values('farmer_id')
                    .annotate(tl=Sum('litres_collected'))
                )
                litres_by_farmer = {r['farmer_id']: (r['tl'] or Decimal('0.00')) for r in rows}

            for f in f_qs:
                f.active_period_litres = litres_by_farmer.get(f.pk, Decimal('0.00'))
                global_farmers_for_pricing.append(f)

            global_farmers_for_pricing.sort(
                key=lambda x: (0 if x.active_period_litres > Decimal('0.00') else 1, x.farmer_code)
            )
            global_villages_for_pricing = list(
                f_qs.exclude(location_village='').values_list('location_village', flat=True).distinct().order_by('location_village')
            )
            global_transporters_for_pricing = list(t_qs)
        except Exception:
            pass

    return {
        'user_role': get_user_role(user),
        'is_manager': user_has_role(user, [ROLE_MANAGER]),
        'can_manage_periods': user_has_role(user, [ROLE_MANAGER, ROLE_ACCOUNTANT]),
        'can_manage_farmers': user_has_role(user, [ROLE_MANAGER, ROLE_CLERK]),
        'can_manage_transporters': user_has_role(user, [ROLE_MANAGER, ROLE_ACCOUNTANT]),
        'global_today': today,
        'global_active_price': global_active_price,
        'global_active_period': global_active_period,
        'global_recent_schedules': global_recent_schedules,
        'global_price_presets': global_price_presets,
        'global_alert_count': global_alert_count,
        'global_branches': global_branches,
        'global_active_branch': global_active_branch,
        'global_branch_mode': global_branch_mode,
        'global_farmers_for_pricing': global_farmers_for_pricing,
        'global_villages_for_pricing': global_villages_for_pricing,
        'global_transporters_for_pricing': global_transporters_for_pricing,
    }
