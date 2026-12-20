from django.db import models
from django.db.models import Q

from webhooks.models import BaseModel, WebhookEndpoint, WebhookEvent


class VoucherRule(BaseModel):
    """When a purchase webhook matches this rule, the buyer gets an Uber voucher.

    Each rule maps to one Uber voucher program (MULTI_CODE_SINGLE_REDEEM). Codes
    are pre-generated into a local pool (VoucherCode) by the sync job so the
    webhook path never has to call Uber.
    """

    VOUCHER_TYPES = [
        ('PERSONAL_TRANSPORT', 'Rides'),
        ('EATS', 'Uber Eats'),
        ('GENERIC_VOUCHER', 'Rides or Eats'),
    ]
    TRIP_RESTRICTIONS = [
        ('PICKUP_OR_DROPOFF', 'Pickup OR drop-off near venue'),
        ('PICKUP_AND_DROPOFF', 'Pickup AND drop-off near venue'),
        ('PICKUP_ONLY', 'Pickup near venue only'),
        ('DROPOFF_ONLY', 'Drop-off near venue only'),
    ]
    VEHICLE_CATEGORIES = [
        ('ECONOMY', 'Economy (UberX, UberXL)'),
        ('PREMIUM', 'Premium (Black, Black SUV)'),
        ('SHARED_RIDES', 'Shared rides'),
    ]

    # --- Matching -----------------------------------------------------------
    name = models.CharField(
        max_length=200,
        help_text='Shown to riders in the Uber app as the voucher name.',
    )
    is_active = models.BooleanField(
        default=True,
        help_text='Inactive rules issue no new vouchers. Vouchers already sent keep working.',
    )
    endpoint = models.ForeignKey(
        WebhookEndpoint, on_delete=models.CASCADE, null=True, blank=True,
        related_name='voucher_rules',
        help_text='Only match webhooks received on this endpoint. Blank = any endpoint.',
    )
    ticket_field = models.CharField(
        max_length=200, default='ticket_type',
        help_text='Dot path to the ticket type in the webhook JSON, e.g. "ticket_type" '
                  'or "tickets.name" (lists are searched).',
    )
    ticket_value = models.CharField(
        max_length=200,
        help_text='Ticket type that earns a voucher (case-insensitive exact match).',
    )
    event_name_contains = models.CharField(
        max_length=200, blank=True, default='',
        help_text='Optional: only match when event_name contains this text, e.g. "Oakland".',
    )

    # --- Voucher value --------------------------------------------------------
    voucher_type = models.CharField(max_length=32, choices=VOUCHER_TYPES, default='PERSONAL_TRANSPORT')
    currency_code = models.CharField(max_length=3, default='USD')
    amount_per_trip = models.DecimalField(
        max_digits=8, decimal_places=2,
        help_text='Maximum Uber covers per trip.',
    )
    trips_per_voucher = models.PositiveSmallIntegerField(
        default=1, help_text='How many trips each voucher can be used for (1–999).',
    )
    vehicle_categories = models.JSONField(
        default=list, blank=True,
        help_text='Allowed vehicle categories. Empty = no restriction.',
    )

    # --- Validity window -------------------------------------------------------
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    timezone = models.CharField(max_length=64, default='America/Los_Angeles')

    # --- Venue geofence (optional) ----------------------------------------------
    venue_address = models.CharField(max_length=300, blank=True, default='')
    venue_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    venue_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    venue_radius_m = models.PositiveIntegerField(default=200)
    trip_restriction_type = models.CharField(
        max_length=32, choices=TRIP_RESTRICTIONS, default='PICKUP_OR_DROPOFF',
    )

    # --- Limits -------------------------------------------------------------------
    max_vouchers = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Stop issuing after this many vouchers. Blank = no cap.',
    )
    expense_memo = models.CharField(
        max_length=200, blank=True, default='',
        help_text='Attached to each trip in Uber reports, e.g. "FF Oakland Dec 2026".',
    )

    # --- Delivery (Mailchimp) ----------------------------------------------------
    mailchimp_merge_field = models.CharField(
        max_length=10, default='UBERLINK',
        help_text='Audience merge field the voucher link is written to (must exist in Mailchimp).',
    )
    mailchimp_tag = models.CharField(
        max_length=100, default='Uber Voucher Sent',
        help_text='Tag added after the link is written. Trigger your Mailchimp email on it.',
    )

    # --- Uber sync state ---------------------------------------------------------
    uber_program_id = models.CharField(max_length=100, blank=True, default='')
    uber_dirty = models.BooleanField(
        default=False, editable=False,
        help_text='Settings changed since the program was last pushed to Uber.',
    )
    codes_requested = models.PositiveIntegerField(default=0, editable=False)
    last_synced_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_error = models.TextField(blank=True, default='', editable=False)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    @property
    def has_geofence(self):
        return self.venue_lat is not None and self.venue_lng is not None


class VoucherCode(BaseModel):
    """A single-use Uber voucher code fetched from the rule's program."""
    rule = models.ForeignKey(VoucherRule, on_delete=models.CASCADE, related_name='codes')
    code_id = models.CharField(max_length=100, unique=True)
    code_text = models.CharField(max_length=100, blank=True, default='')
    code_link = models.URLField(max_length=500, blank=True, default='')
    claimed = models.BooleanField(default=False)

    class Meta:
        ordering = ['created_at']
        indexes = [models.Index(fields=['rule', 'claimed'])]

    def __str__(self):
        return self.code_text or self.code_id


class VoucherGrant(BaseModel):
    """One buyer's voucher for one rule. Unique per (rule, email) so replays and
    duplicate webhooks never issue a second voucher."""

    PENDING = 'pending'
    SENT = 'sent'
    FAILED = 'failed'
    CAPPED = 'capped'
    STATUSES = [
        (PENDING, 'Pending'),
        (SENT, 'Sent'),
        (FAILED, 'Failed'),
        (CAPPED, 'Cap reached'),
    ]
    MAX_ATTEMPTS = 5

    rule = models.ForeignKey(VoucherRule, on_delete=models.CASCADE, related_name='grants')
    email = models.CharField(max_length=254)
    webhook_event = models.ForeignKey(
        WebhookEvent, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='voucher_grants',
    )
    code = models.OneToOneField(
        VoucherCode, on_delete=models.SET_NULL, null=True, blank=True, related_name='grant',
    )
    status = models.CharField(max_length=16, choices=STATUSES, default=PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    error = models.TextField(blank=True, default='')
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['rule', 'email'], name='uniq_voucher_grant_rule_email'),
        ]
        indexes = [models.Index(fields=['rule', 'status'])]

    def __str__(self):
        return f'{self.email} → {self.rule} ({self.status})'


# Grants that count toward a rule's cap: everything except ones refused by it.
COUNTED_GRANTS = ~Q(status=VoucherGrant.CAPPED)
