from django import forms

from apps.partners.models import Farmer
from .models import AdvanceRepayment, FarmerAdvance, FarmerPayment, OperationalExpense

INPUT_CSS = (
    "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 "
    "focus:border-[#ff6b2b] focus:outline-none focus:ring-2 focus:ring-[#ff6b2b]/20"
)
MONO_CSS = INPUT_CSS + " font-mono"


class FarmerAdvanceForm(forms.ModelForm):
    class Meta:
        model = FarmerAdvance
        fields = ['farmer', 'issue_date', 'principal_amount', 'payment_method', 'reference_no', 'reason_notes']
        widgets = {
            'farmer': forms.Select(attrs={
                'class': INPUT_CSS,
                'id': 'id_advance_farmer',
                'hx-get': '/finance/advances/farmer-coverage/',
                'hx-target': '#farmer-advance-coverage-banner',
                'hx-swap': 'outerHTML',
                'hx-trigger': 'change',
            }),
            'issue_date': forms.DateInput(attrs={'type': 'date', 'class': MONO_CSS}, format='%Y-%m-%d'),
            'principal_amount': forms.NumberInput(attrs={'class': MONO_CSS, 'step': '0.01', 'min': '1',
                                                         'placeholder': 'e.g. 50000'}),
            'payment_method': forms.Select(attrs={'class': INPUT_CSS}),
            'reference_no': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'MoMo TXN ID / Voucher No.'}),
            'reason_notes': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'e.g. School fees, vet drugs'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['farmer'].queryset = Farmer.objects.filter(status=Farmer.STATUS_ACTIVE).order_by('farmer_code')
        self.fields['farmer'].empty_label = 'Select active farmer...'


class AdvanceRepaymentForm(forms.ModelForm):
    """Direct Cash / Mobile Money repayment (milk deductions are created by the settlement engine)."""

    class Meta:
        model = AdvanceRepayment
        fields = ['repayment_date', 'amount_repaid', 'repayment_method', 'reference_no']
        widgets = {
            'repayment_date': forms.DateInput(attrs={'type': 'date', 'class': MONO_CSS}, format='%Y-%m-%d'),
            'amount_repaid': forms.NumberInput(attrs={'class': MONO_CSS, 'step': '0.01', 'min': '1'}),
            'repayment_method': forms.Select(attrs={'class': INPUT_CSS}),
            'reference_no': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'Receipt / MoMo TXN ID'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['repayment_method'].choices = [
            (AdvanceRepayment.METHOD_CASH, 'Cash'),
            (AdvanceRepayment.METHOD_MOBILE_MONEY, 'Mobile Money'),
        ]


class FarmerPaymentForm(forms.ModelForm):
    class Meta:
        model = FarmerPayment
        fields = ['payment_date', 'amount_paid', 'payment_method', 'transaction_reference']
        widgets = {
            'payment_date': forms.DateInput(attrs={'type': 'date', 'class': MONO_CSS}, format='%Y-%m-%d'),
            'amount_paid': forms.NumberInput(attrs={'class': MONO_CSS, 'step': '0.01', 'min': '1'}),
            'payment_method': forms.Select(attrs={'class': INPUT_CSS}),
            'transaction_reference': forms.TextInput(attrs={'class': INPUT_CSS,
                                                            'placeholder': 'MoMo TXN ID / Cash Receipt No.'}),
        }


class OperationalExpenseForm(forms.ModelForm):
    class Meta:
        model = OperationalExpense
        fields = [
            'expense_date',
            'settlement_period',
            'category',
            'description',
            'amount',
            'payment_method',
            'reference_no',
        ]
        widgets = {
            'expense_date': forms.DateInput(attrs={'type': 'date', 'class': MONO_CSS}, format='%Y-%m-%d'),
            'settlement_period': forms.Select(attrs={'class': INPUT_CSS}),
            'category': forms.Select(attrs={'class': INPUT_CSS}),
            'description': forms.TextInput(attrs={
                'class': INPUT_CSS,
                'placeholder': 'e.g. 40L diesel for standby generator',
            }),
            'amount': forms.NumberInput(attrs={
                'class': MONO_CSS,
                'step': '0.01',
                'min': '1',
                'placeholder': 'e.g. 180000',
            }),
            'payment_method': forms.Select(attrs={'class': INPUT_CSS}),
            'reference_no': forms.TextInput(attrs={
                'class': INPUT_CSS,
                'placeholder': 'Receipt / Voucher / MoMo Ref',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['settlement_period'].required = False
        self.fields['settlement_period'].empty_label = 'Auto-resolve from expense date...'


