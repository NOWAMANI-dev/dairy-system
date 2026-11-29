from django import forms
from .models import PurchasePriceSchedule, SettlementPeriod


class PurchasePriceScheduleForm(forms.ModelForm):
    class Meta:
        model = PurchasePriceSchedule
        fields = ['effective_from', 'effective_to', 'price_per_litre', 'notes']
        widgets = {
            'effective_from': forms.DateInput(attrs={
                'type': 'date',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20',
            }),
            'effective_to': forms.DateInput(attrs={
                'type': 'date',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20',
            }),
            'price_per_litre': forms.NumberInput(attrs={
                'step': '0.01',
                'min': '0.01',
                'placeholder': 'e.g. 1200.00',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20',
            }),
            'notes': forms.TextInput(attrs={
                'placeholder': 'e.g. Dry season farm-gate rate adjustment',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20',
            }),
        }


class SettlementPeriodForm(forms.ModelForm):
    class Meta:
        model = SettlementPeriod
        fields = [
            'name',
            'start_date',
            'end_date',
            'opening_cooler_stock_litres',
            'closing_cooler_stock_litres',
            'status',
        ]
        widgets = {
            'name': forms.TextInput(attrs={
                'placeholder': 'e.g. Nov 2026 - Period 2 (16-30)',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20',
            }),
            'start_date': forms.DateInput(attrs={
                'type': 'date',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20',
            }),
            'end_date': forms.DateInput(attrs={
                'type': 'date',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20',
            }),
            'opening_cooler_stock_litres': forms.NumberInput(attrs={
                'step': '0.01',
                'min': '0.00',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20',
            }),
            'closing_cooler_stock_litres': forms.NumberInput(attrs={
                'step': '0.01',
                'min': '0.00',
                'placeholder': 'Optional (entered during reconciliation)',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20',
            }),
            'status': forms.Select(attrs={
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20',
            }),
        }

