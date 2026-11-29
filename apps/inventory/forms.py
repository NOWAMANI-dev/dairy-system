from django import forms
from apps.partners.models import Farmer, ReceivingCompany, Transporter
from .models import MilkCollection, MilkLoading, PeriodReconciliation


class MilkCollectionForm(forms.ModelForm):
    class Meta:
        model = MilkCollection
        fields = [
            'collection_date',
            'shift',
            'farmer',
            'transporter',
            'transporter_commission_rate',
            'litres_collected',
            'lactometer_reading',
            'rejected_litres',
            'rejection_reason',
        ]
        widgets = {
            'collection_date': forms.DateInput(attrs={
                'type': 'date',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'shift': forms.Select(attrs={
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-xs font-semibold text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'farmer': forms.Select(attrs={
                'id': 'id_farmer_select',
                'onchange': 'onFarmerChange(this.value)',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-xs font-semibold text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
                'autofocus': 'autofocus',
            }),
            'transporter': forms.Select(attrs={
                'id': 'id_transporter_select',
                'onchange': 'onTransporterChange(this.value, true)',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'transporter_commission_rate': forms.NumberInput(attrs={
                'id': 'id_transporter_commission_rate',
                'step': '0.01',
                'min': '0',
                'placeholder': 'Comm. UGX/L (e.g. 50)',
                'oninput': 'updateLiveCommissionPreview()',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs font-bold text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'litres_collected': forms.NumberInput(attrs={
                'id': 'id_litres_collected',
                'step': '0.01',
                'min': '0.1',
                'placeholder': 'Litres (e.g. 45.5)',
                'oninput': 'updateLiveGrossPreview(); updateLiveCommissionPreview();',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs font-bold text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'lactometer_reading': forms.NumberInput(attrs={
                'step': '0.1',
                'min': '0',
                'placeholder': 'e.g. 28.5',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'rejected_litres': forms.NumberInput(attrs={
                'step': '0.01',
                'min': '0',
                'placeholder': '0.00',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'rejection_reason': forms.TextInput(attrs={
                'placeholder': 'Optional rejection notes',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['farmer'].queryset = Farmer.objects.filter(status=Farmer.STATUS_ACTIVE).order_by('farmer_code')
        self.fields['transporter'].queryset = Transporter.objects.filter(is_active=True).order_by('transporter_code')
        self.fields['transporter'].empty_label = "Direct Delivery (No Transporter)"
        self.fields['transporter_commission_rate'].required = False
        self.fields['rejected_litres'].required = False


class MilkLoadingForm(forms.ModelForm):
    class Meta:
        model = MilkLoading
        fields = [
            'loading_date',
            'receiving_company',
            'vehicle_reg_no',
            'company_attendant',
            'litres_loaded',
            'litres_accepted',
            'selling_price_per_litre',
            'payment_reference',
            'payment_proof',
            'notes',
        ]
        widgets = {
            'loading_date': forms.DateInput(attrs={
                'type': 'date',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'receiving_company': forms.Select(attrs={
                'id': 'id_receiving_company',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-xs font-semibold text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'vehicle_reg_no': forms.TextInput(attrs={
                'placeholder': 'e.g. UBD 780Q (Tanker)',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'company_attendant': forms.TextInput(attrs={
                'placeholder': 'Processor Quality / Weighbridge Officer',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'litres_loaded': forms.NumberInput(attrs={
                'step': '0.01',
                'min': '0.1',
                'placeholder': 'Dispatched Litres',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs font-bold text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'litres_accepted': forms.NumberInput(attrs={
                'step': '0.01',
                'min': '0.1',
                'placeholder': 'Defaults to Loaded L',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'selling_price_per_litre': forms.NumberInput(attrs={
                'id': 'id_selling_price_per_litre',
                'step': '0.01',
                'min': '0',
                'placeholder': 'Optional (Set after period)',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'payment_reference': forms.TextInput(attrs={
                'placeholder': 'Bank slip / MoMo / Receipt ref',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'payment_proof': forms.ClearableFileInput(attrs={
                'accept': 'image/*,.pdf',
                'class': 'w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-700',
            }),
            'notes': forms.TextInput(attrs={
                'placeholder': 'Dispatch ticket no., seal no., or transit notes',
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-xs text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['receiving_company'].queryset = ReceivingCompany.objects.filter(is_active=True).order_by('company_code')
        self.fields['litres_accepted'].required = False
        self.fields['selling_price_per_litre'].required = False
        self.fields['payment_reference'].required = False
        self.fields['payment_proof'].required = False

    def clean_selling_price_per_litre(self):
        from decimal import Decimal
        val = self.cleaned_data.get('selling_price_per_litre')
        if val is None:
            return Decimal('0.00')
        return val


class PeriodReconciliationForm(forms.ModelForm):
    class Meta:
        model = PeriodReconciliation
        fields = [
            'physical_closing_stock_litres',
            'approved_adjustment_litres',
            'variance_cause',
            'investigation_notes',
        ]
        widgets = {
            'physical_closing_stock_litres': forms.NumberInput(attrs={
                'step': '0.01',
                'min': '0',
                'placeholder': 'Physical dipstick reading (L)',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3.5 py-2 text-sm font-bold text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'approved_adjustment_litres': forms.NumberInput(attrs={
                'step': '0.01',
                'placeholder': '0.00',
                'class': 'w-full font-mono rounded-lg border border-slate-300 px-3.5 py-2 text-sm text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'variance_cause': forms.Select(attrs={
                'class': 'w-full rounded-lg border border-slate-300 px-3.5 py-2 text-sm font-semibold text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
            'investigation_notes': forms.Textarea(attrs={
                'rows': 3,
                'placeholder': 'Document cooler dipstick verification, calibration check, or root cause of variance...',
                'class': 'w-full rounded-lg border border-slate-300 px-3.5 py-2 text-sm text-slate-900 focus:border-[#ff6b2b] focus:outline-none',
            }),
        }

