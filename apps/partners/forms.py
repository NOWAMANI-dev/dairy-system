from django import forms
from django.db import models
from apps.core.models import Branch
from .models import Farmer, ReceivingCompany, RouteCommissionTier, Transporter


INPUT_CSS = (
    'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm '
    'focus:border-emerald-600 focus:outline-none focus:ring-2 focus:ring-emerald-500/20'
)


class TransporterForm(forms.ModelForm):
    class Meta:
        model = Transporter
        fields = [
            'full_name',
            'phone_number',
            'vehicle_reg_no',
            'route_or_zone',
            'distance_km',
            'commission_per_litre',
            'branch',
            'is_active',
            'registered_on',
        ]
        widgets = {
            'full_name': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'e.g. Mugisha Samuel'}),
            'phone_number': forms.TextInput(attrs={
                'class': INPUT_CSS + ' font-mono',
                'placeholder': '10 digits e.g. 0772100201',
                'maxlength': '10',
                'minlength': '10',
                'pattern': r'\d{10}',
                'title': 'Phone number must be exactly 10 digits without country code (e.g. 0772100201)',
            }),
            'vehicle_reg_no': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'e.g. UBD 412K'}),
            'route_or_zone': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'e.g. Rushere - Rwenkuba Route'}),
            'distance_km': forms.NumberInput(attrs={
                'class': INPUT_CSS,
                'step': '0.1',
                'min': '0.0',
                'placeholder': 'e.g. 15.0',
            }),
            'commission_per_litre': forms.NumberInput(attrs={
                'class': INPUT_CSS,
                'step': '0.01',
                'min': '0.00',
                'placeholder': 'e.g. 50.00',
            }),
            'branch': forms.Select(attrs={'class': INPUT_CSS}),
            'is_active': forms.CheckboxInput(attrs={
                'class': 'h-4 w-4 rounded border-slate-300 text-emerald-600 focus:ring-emerald-500',
            }),
            'registered_on': forms.DateInput(attrs={'type': 'date', 'class': INPUT_CSS}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = Branch.objects.filter(is_active=True)
        self.fields['branch'].empty_label = "All / Main Branch"
        self.fields['distance_km'].required = False


class RouteCommissionTierForm(forms.ModelForm):
    class Meta:
        model = RouteCommissionTier
        fields = [
            'route_name',
            'distance_km',
            'commission_per_litre',
            'transporter',
            'branch',
            'is_active',
        ]
        widgets = {
            'route_name': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'e.g. Far Zone (Rwenkuba > 15km)'}),
            'distance_km': forms.NumberInput(attrs={
                'class': INPUT_CSS,
                'step': '0.1',
                'min': '0.0',
                'placeholder': 'e.g. 18.5',
            }),
            'commission_per_litre': forms.NumberInput(attrs={
                'class': INPUT_CSS,
                'step': '0.01',
                'min': '0.00',
                'placeholder': 'e.g. 80.00',
            }),
            'transporter': forms.Select(attrs={'class': INPUT_CSS}),
            'branch': forms.Select(attrs={'class': INPUT_CSS}),
            'is_active': forms.CheckboxInput(attrs={
                'class': 'h-4 w-4 rounded border-slate-300 text-emerald-600 focus:ring-emerald-500',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['transporter'].queryset = Transporter.objects.filter(is_active=True)
        self.fields['transporter'].empty_label = "Any Transporter on Route"
        self.fields['branch'].queryset = Branch.objects.filter(is_active=True)
        self.fields['branch'].empty_label = "All / Main Branch"


class FarmerForm(forms.ModelForm):
    class Meta:
        model = Farmer
        fields = [
            'full_name',
            'phone_number',
            'alt_contact_info',
            'location_village',
            'branch',
            'route_tier',
            'default_transporter',
            'payment_preference',
            'mobile_money_number',
            'status',
            'registered_on',
        ]
        widgets = {
            'full_name': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'e.g. Tumwine Gonzaga'}),
            'phone_number': forms.TextInput(attrs={
                'class': INPUT_CSS + ' font-mono',
                'placeholder': '10 digits e.g. 0774200101',
                'maxlength': '10',
                'minlength': '10',
                'pattern': r'\d{10}',
                'title': 'Phone number must be exactly 10 digits without country code (e.g. 0774200101)',
            }),
            'alt_contact_info': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'Next of kin / secondary contact'}),
            'location_village': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'e.g. Nyabushozi'}),
            'branch': forms.Select(attrs={'class': INPUT_CSS}),
            'route_tier': forms.Select(attrs={'class': INPUT_CSS}),
            'default_transporter': forms.Select(attrs={'class': INPUT_CSS}),
            'payment_preference': forms.Select(attrs={'class': INPUT_CSS}),
            'mobile_money_number': forms.TextInput(attrs={
                'class': INPUT_CSS + ' font-mono',
                'placeholder': '10 digits (auto-filled from phone if blank)',
                'maxlength': '10',
                'minlength': '10',
                'pattern': r'\d{10}',
            }),
            'status': forms.Select(attrs={'class': INPUT_CSS}),
            'registered_on': forms.DateInput(attrs={'type': 'date', 'class': INPUT_CSS}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Include active transporters (plus current default_transporter if editing)
        qs = Transporter.objects.filter(is_active=True)
        if self.instance and self.instance.pk and self.instance.default_transporter_id:
            qs = Transporter.objects.filter(
                models.Q(is_active=True) | models.Q(pk=self.instance.default_transporter_id)
            )
        self.fields['default_transporter'].queryset = qs
        self.fields['default_transporter'].empty_label = "Self-Delivery (No Transporter)"
        self.fields['branch'].queryset = Branch.objects.filter(is_active=True)
        self.fields['branch'].empty_label = "Main / Default Branch"
        self.fields['route_tier'].queryset = RouteCommissionTier.objects.filter(is_active=True)
        self.fields['route_tier'].empty_label = "Default Transporter Rate (No Distance Tier)"


class ReceivingCompanyForm(forms.ModelForm):
    class Meta:
        model = ReceivingCompany
        fields = [
            'company_name',
            'contact_person',
            'phone_number',
            'default_selling_price_per_litre',
            'is_active',
        ]
        widgets = {
            'company_name': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'e.g. Pearl Dairy Farms (Lato)'}),
            'contact_person': forms.TextInput(attrs={'class': INPUT_CSS, 'placeholder': 'e.g. Procurement Manager'}),
            'phone_number': forms.TextInput(attrs={
                'class': INPUT_CSS + ' font-mono',
                'placeholder': '10 digits e.g. 0752800901',
                'maxlength': '10',
                'minlength': '10',
                'pattern': r'\d{10}',
            }),
            'default_selling_price_per_litre': forms.NumberInput(attrs={
                'class': INPUT_CSS,
                'step': '0.01',
                'min': '0.01',
                'placeholder': 'e.g. 1450.00',
            }),
            'is_active': forms.CheckboxInput(attrs={
                'class': 'h-4 w-4 rounded border-slate-300 text-emerald-600 focus:ring-emerald-500',
            }),
        }
