from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.utils import timezone

from .models import VoucherRule

TIMEZONE_CHOICES = [
    ('America/Los_Angeles', 'Pacific (LA, Bay Area, Seattle, Portland, San Diego, Las Vegas)'),
    ('America/Vancouver', 'Pacific — Vancouver'),
    ('America/Phoenix', 'Arizona (Phoenix)'),
    ('America/Denver', 'Mountain'),
    ('America/Chicago', 'Central (Austin, Dallas)'),
    ('America/New_York', 'Eastern (NYC, DC)'),
    ('UTC', 'UTC'),
]

# Fields whose change must be pushed to the existing Uber program.
UBER_FIELDS = {
    'name', 'currency_code', 'amount_per_trip', 'trips_per_voucher', 'vehicle_categories',
    'starts_at', 'ends_at', 'timezone', 'venue_address', 'venue_lat', 'venue_lng',
    'venue_radius_m', 'trip_restriction_type', 'expense_memo', 'voucher_type',
}

DT_FORMAT = '%Y-%m-%dT%H:%M'


def _text(placeholder='', **attrs):
    return forms.TextInput(attrs={'class': 'form-control', 'placeholder': placeholder, **attrs})


def _number(step='1', **attrs):
    return forms.NumberInput(attrs={'class': 'form-control', 'step': step, **attrs})


class VoucherRuleForm(forms.ModelForm):
    """Rule editor. Start/end times are entered as wall-clock time in the
    rule's timezone (the venue's), not the server's UTC."""

    vehicle_categories = forms.MultipleChoiceField(
        choices=VoucherRule.VEHICLE_CATEGORIES, required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text='Leave all unchecked for no restriction.',
    )
    timezone = forms.ChoiceField(
        choices=TIMEZONE_CHOICES, widget=forms.Select(attrs={'class': 'form-select'}),
        help_text='Start and end times below are in this timezone.',
    )
    starts_at = forms.DateTimeField(
        input_formats=[DT_FORMAT],
        widget=forms.DateTimeInput(attrs={'class': 'form-control', 'type': 'datetime-local'},
                                   format=DT_FORMAT),
    )
    ends_at = forms.DateTimeField(
        input_formats=[DT_FORMAT],
        widget=forms.DateTimeInput(attrs={'class': 'form-control', 'type': 'datetime-local'},
                                   format=DT_FORMAT),
    )

    class Meta:
        model = VoucherRule
        fields = [
            'name', 'is_active', 'endpoint', 'ticket_field', 'ticket_value', 'event_name_contains',
            'voucher_type', 'currency_code', 'amount_per_trip', 'trips_per_voucher',
            'vehicle_categories', 'timezone', 'starts_at', 'ends_at',
            'venue_address', 'venue_lat', 'venue_lng', 'venue_radius_m', 'trip_restriction_type',
            'max_vouchers', 'expense_memo', 'mailchimp_merge_field', 'mailchimp_tag',
        ]
        labels = {
            'venue_lat': 'Latitude',
            'venue_lng': 'Longitude',
            'venue_radius_m': 'Radius (metres)',
            'trip_restriction_type': 'Rides must',
            'max_vouchers': 'Max vouchers (cap)',
            'endpoint': 'Webhook endpoint',
        }
        widgets = {
            'name': _text('e.g. Familiar Faces Oakland — ride home', autofocus=True),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'endpoint': forms.Select(attrs={'class': 'form-select'}),
            'ticket_field': _text('ticket_type', style="font-family:var(--font-mono)"),
            'ticket_value': _text('e.g. VIP + Ride Home'),
            'event_name_contains': _text('e.g. Oakland'),
            'voucher_type': forms.Select(attrs={'class': 'form-select'}),
            'currency_code': _text('USD', maxlength=3, style='text-transform:uppercase'),
            'amount_per_trip': _number('0.01', min='1'),
            'trips_per_voucher': _number(min='1', max='999'),
            'venue_address': _text('e.g. 1234 Broadway, Oakland, CA 94612'),
            'venue_lat': _number('0.000001', placeholder='37.804363'),
            'venue_lng': _number('0.000001', placeholder='-122.271111'),
            'venue_radius_m': _number(min='20'),
            'trip_restriction_type': forms.Select(attrs={'class': 'form-select'}),
            'max_vouchers': _number(min='1', placeholder='No cap'),
            'expense_memo': _text('e.g. FF Oakland Dec 2026'),
            'mailchimp_merge_field': _text('UBERLINK', maxlength=10,
                                           style="font-family:var(--font-mono); text-transform:uppercase"),
            'mailchimp_tag': _text('Uber Voucher Sent'),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['endpoint'].empty_label = 'Any endpoint'
        inst = self.instance
        if inst and not inst._state.adding:
            tz = _zone(inst.timezone)
            for name in ('starts_at', 'ends_at'):
                value = getattr(inst, name)
                if value:
                    self.initial[name] = timezone.localtime(value, tz).replace(tzinfo=None)

    def clean_currency_code(self):
        code = (self.cleaned_data.get('currency_code') or '').strip().upper()
        if len(code) != 3 or not code.isalpha():
            raise forms.ValidationError('Use a 3-letter ISO currency code, e.g. USD.')
        return code

    def clean_mailchimp_merge_field(self):
        value = (self.cleaned_data.get('mailchimp_merge_field') or '').strip().upper()
        if not value.replace('_', '').isalnum():
            raise forms.ValidationError('Merge field tags are letters, numbers and underscores.')
        return value

    def clean_ticket_field(self):
        return (self.cleaned_data.get('ticket_field') or '').strip().strip('.')

    def clean_trips_per_voucher(self):
        value = self.cleaned_data.get('trips_per_voucher')
        if value is not None and not 1 <= value <= 999:
            raise forms.ValidationError('Between 1 and 999.')
        return value

    def clean_venue_radius_m(self):
        value = self.cleaned_data.get('venue_radius_m')
        if value is not None and value < 20:
            raise forms.ValidationError('Uber requires at least 20 metres.')
        return value

    def clean_max_vouchers(self):
        value = self.cleaned_data.get('max_vouchers')
        if value is not None and value < 1:
            raise forms.ValidationError('Must be at least 1, or blank for no cap.')
        return value

    def clean(self):
        data = super().clean()
        tz = _zone(data.get('timezone') or 'UTC')
        # The form field made these aware in the server timezone (UTC); reinterpret
        # the same wall-clock time in the rule's timezone.
        for name in ('starts_at', 'ends_at'):
            value = data.get(name)
            if value:
                data[name] = timezone.make_naive(value).replace(tzinfo=tz)

        starts, ends = data.get('starts_at'), data.get('ends_at')
        now = timezone.now()
        if starts and ends:
            if ends <= starts:
                self.add_error('ends_at', 'End must be after start.')
            if ends > now + timedelta(days=365):
                self.add_error('ends_at', 'Uber allows at most 1 year ahead.')
            if starts > now + timedelta(days=365):
                self.add_error('starts_at', 'Uber allows at most 1 year ahead.')
            if 'starts_at' in self.changed_data and starts < now - timedelta(hours=24):
                self.add_error('starts_at', 'Uber does not allow a start more than 24 hours in the past.')

        lat, lng = data.get('venue_lat'), data.get('venue_lng')
        if (lat is None) != (lng is None):
            self.add_error('venue_lng' if lng is None else 'venue_lat',
                           'Enter both latitude and longitude, or neither.')
        if lat is not None and not -90 <= lat <= 90:
            self.add_error('venue_lat', 'Latitude must be between -90 and 90.')
        if lng is not None and not -180 <= lng <= 180:
            self.add_error('venue_lng', 'Longitude must be between -180 and 180.')
        return data

    def save(self, commit=True):
        rule = super().save(commit=False)
        if rule.uber_program_id and UBER_FIELDS & set(self.changed_data):
            rule.uber_dirty = True
        if commit:
            rule.save()
        return rule


def _zone(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo('UTC')


class VoucherRuleDeleteForm(forms.Form):
    cancel_uber_program = forms.BooleanField(
        required=False,
        label='Also cancel the Uber program (vouchers already sent stop working)',
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
