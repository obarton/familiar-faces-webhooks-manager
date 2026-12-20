"""Voucher issuing and Uber sync.

Webhook path (handle_webhook_event) only touches the local DB and Mailchimp:
it claims a pre-fetched code from the rule's pool. If the pool is empty the
grant waits as `pending` and sync_rule fulfils it once Uber has generated more.
"""
import logging
from dataclasses import dataclass, field

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from webhooks import mailchimp_client

from . import uber_client
from .models import COUNTED_GRANTS, VoucherCode, VoucherGrant, VoucherRule

logger = logging.getLogger(__name__)


def _pool_size():
    return max(1, int(getattr(settings, 'UBER_VOUCHER_POOL_SIZE', 10)))


# --- Matching -------------------------------------------------------------------

def resolve_path(data, path):
    """All scalar values at a dot path, descending into lists at any level.

    resolve_path({'tickets': [{'name': 'VIP'}, {'name': 'GA'}]}, 'tickets.name')
    -> ['VIP', 'GA']
    """
    parts = [p for p in (path or '').strip().split('.') if p]
    out = []

    def walk(node, rest):
        if isinstance(node, list):
            for item in node:
                walk(item, rest)
        elif not rest:
            if node is not None and not isinstance(node, dict):
                out.append(str(node))
        elif isinstance(node, dict) and rest[0] in node:
            walk(node[rest[0]], rest[1:])

    if parts:
        walk(data, parts)
    return out


def rule_matches(rule, event, payload):
    if rule.endpoint_id and rule.endpoint_id != event.endpoint_id:
        return False
    if rule.event_name_contains:
        event_name = str(payload.get('event_name') or '')
        if rule.event_name_contains.strip().lower() not in event_name.lower():
            return False
    wanted = rule.ticket_value.strip().lower()
    return any(v.strip().lower() == wanted for v in resolve_path(payload, rule.ticket_field))


def matching_rules(event, payload):
    rules = (
        VoucherRule.objects
        .filter(is_active=True, ends_at__gt=timezone.now())
        .filter(Q(endpoint__isnull=True) | Q(endpoint_id=event.endpoint_id))
    )
    return [r for r in rules if rule_matches(r, event, payload)]


# --- Issuing --------------------------------------------------------------------

def _attach_code(grant):
    """Claim the oldest unclaimed code for the grant. Caller must hold the rule
    row lock. Returns True if a code was attached."""
    code = (
        VoucherCode.objects
        .filter(rule_id=grant.rule_id, claimed=False)
        .order_by('created_at')
        .first()
    )
    if not code:
        return False
    code.claimed = True
    code.save(update_fields=['claimed', 'updated_at'])
    grant.code = code
    grant.save(update_fields=['code', 'updated_at'])
    return True


def _issue(rule, email, event):
    """Create (or find) the grant for (rule, email). Returns (grant, created)."""
    try:
        with transaction.atomic():
            # Lock the rule so concurrent webhooks can't overshoot the cap or
            # claim the same code.
            rule = VoucherRule.objects.select_for_update().get(pk=rule.pk)
            existing = VoucherGrant.objects.filter(rule=rule, email=email).first()
            if existing:
                return existing, False
            status = VoucherGrant.PENDING
            if (rule.max_vouchers is not None
                    and rule.grants.filter(COUNTED_GRANTS).count() >= rule.max_vouchers):
                status = VoucherGrant.CAPPED
            grant = VoucherGrant.objects.create(
                rule=rule, email=email, webhook_event=event, status=status,
            )
            if status == VoucherGrant.PENDING:
                _attach_code(grant)
            return grant, True
    except IntegrityError:
        return VoucherGrant.objects.get(rule=rule, email=email), False


def deliver(grant):
    """Write the voucher link to the buyer's Mailchimp merge field and add the
    rule's tag (which triggers the email). Never raises."""
    rule = grant.rule
    grant.attempts += 1
    error = ''
    if not grant.code_id:
        error = 'No voucher code attached.'
    elif not mailchimp_client.is_configured():
        error = 'Mailchimp is not configured (MAILCHIMP_API_KEY / MAILCHIMP_AUDIENCE_ID).'
    elif not mailchimp_client.set_merge_fields(
            grant.email, {rule.mailchimp_merge_field: grant.code.code_link}):
        error = (f'Could not write merge field {rule.mailchimp_merge_field} in Mailchimp. '
                 f'Check the field exists in the audience and the email is valid.')
    elif rule.mailchimp_tag and not mailchimp_client.apply_tags(grant.email, [rule.mailchimp_tag]):
        error = f'Wrote the voucher link but could not add tag "{rule.mailchimp_tag}".'

    if error:
        grant.status = VoucherGrant.FAILED
        grant.error = error
        logger.warning('Voucher delivery failed for grant %s: %s', grant.id, error)
    else:
        grant.status = VoucherGrant.SENT
        grant.error = ''
        grant.sent_at = timezone.now()
    grant.save(update_fields=['status', 'error', 'attempts', 'sent_at', 'updated_at'])
    return not error


def handle_webhook_event(event, payload):
    """Issue vouchers for every active rule the purchase matches. Returns the
    grants touched (new or existing)."""
    email = str(payload.get('account_email') or '').strip().lower()
    if not email:
        return []
    grants = []
    for rule in matching_rules(event, payload):
        grant, created = _issue(rule, email, event)
        if created and grant.code_id:
            deliver(grant)
        elif created:
            logger.info('Voucher grant %s for rule %s is %s (no code yet / cap)',
                        grant.id, rule.id, grant.status)
        grants.append(grant)
    return grants


# --- Uber sync ------------------------------------------------------------------

@dataclass
class SyncResult:
    ok: bool = True
    error: str = ''
    notes: list = field(default_factory=list)
    fetched: int = 0
    generated: int = 0
    delivered: int = 0

    def summary(self):
        parts = []
        if self.fetched:
            parts.append(f'{self.fetched} new code{"s" if self.fetched != 1 else ""} fetched')
        if self.generated:
            parts.append(f'{self.generated} more requested')
        if self.delivered:
            parts.append(f'{self.delivered} voucher{"s" if self.delivered != 1 else ""} sent')
        parts.extend(self.notes)
        return '; '.join(parts) or 'Up to date'


def _codes_needed(rule):
    unclaimed = rule.codes.filter(claimed=False).count()
    waiting = rule.grants.filter(status=VoucherGrant.PENDING, code__isnull=True).count()
    want = waiting + _pool_size() - unclaimed
    if rule.max_vouchers is not None:
        known = max(rule.codes.count(), rule.codes_requested)
        want = min(want, rule.max_vouchers - known)
    return max(0, want)


def _pull_codes(rule, result):
    total, codes = uber_client.get_codes(rule.uber_program_id)
    ids = [c.get('code_id') for c in codes if c.get('code_id')]
    existing = set(VoucherCode.objects.filter(code_id__in=ids).values_list('code_id', flat=True))
    new = [
        VoucherCode(
            rule=rule,
            code_id=c['code_id'],
            code_text=c.get('code_text') or '',
            code_link=uber_client.code_link(c),
        )
        for c in codes
        if c.get('code_id') and c['code_id'] not in existing
        and not c.get('canceled_at') and not c.get('usage_count')
    ]
    VoucherCode.objects.bulk_create(new, ignore_conflicts=True)
    result.fetched += len(new)
    canceled = [c['code_id'] for c in codes if c.get('code_id') and c.get('canceled_at')]
    if canceled:
        VoucherCode.objects.filter(rule=rule, code_id__in=canceled, claimed=False).delete()
    return total


def _fulfil_pending(rule, result):
    waiting = rule.grants.filter(status=VoucherGrant.PENDING, code__isnull=True).order_by('created_at')
    for grant in waiting:
        with transaction.atomic():
            VoucherRule.objects.select_for_update().get(pk=rule.pk)
            if not _attach_code(grant):
                break
        if deliver(grant):
            result.delivered += 1


def _retry_failed(rule, result):
    retry = rule.grants.filter(
        Q(status=VoucherGrant.FAILED) | Q(status=VoucherGrant.PENDING),
        code__isnull=False,
        attempts__lt=VoucherGrant.MAX_ATTEMPTS,
    )
    for grant in retry:
        if deliver(grant):
            result.delivered += 1


def sync_rule(rule):
    """Create/update the Uber program, keep the code pool topped up, and send
    any vouchers that were waiting for a code. Never raises."""
    result = SyncResult()
    now = timezone.now()
    update_fields = ['last_synced_at', 'last_error', 'updated_at']
    try:
        # Retry earlier Mailchimp failures first so grants delivered below
        # aren't retried twice in the same pass.
        _retry_failed(rule, result)
        if rule.ends_at <= now:
            result.notes.append('Voucher window has ended; nothing to sync')
        else:
            if not rule.uber_program_id:
                n = max(1, _codes_needed(rule))
                rule.uber_program_id = uber_client.create_program(rule, n)
                rule.codes_requested = n
                rule.uber_dirty = False
                update_fields += ['uber_program_id', 'codes_requested', 'uber_dirty']
                rule.save(update_fields=update_fields)
                result.generated += n
                result.notes.append('Uber program created')
            elif rule.uber_dirty:
                uber_client.update_program(rule, started=rule.starts_at <= now)
                rule.uber_dirty = False
                update_fields.append('uber_dirty')
                result.notes.append('Settings pushed to Uber')

            uber_total = _pull_codes(rule, result)
            if uber_total < rule.codes_requested:
                result.notes.append('Uber is still generating codes')
            else:
                n = _codes_needed(rule)
                if n:
                    try:
                        uber_client.generate_codes(rule.uber_program_id, n)
                        rule.codes_requested = uber_total + n
                        update_fields.append('codes_requested')
                        result.generated += n
                    except uber_client.UberAPIError as e:
                        if e.status != 409:
                            raise
                        result.notes.append('Uber is still generating codes')

            _fulfil_pending(rule, result)
        rule.last_error = ''
    except uber_client.UberAPIError as e:
        result.ok = False
        result.error = str(e)
        rule.last_error = str(e)
    except Exception as e:  # keep the worker alive whatever happens
        logger.exception('Voucher sync failed for rule %s', rule.id)
        result.ok = False
        result.error = f'Unexpected error: {e}'
        rule.last_error = result.error
    rule.last_synced_at = now
    rule.save(update_fields=list(dict.fromkeys(update_fields)))
    return result


def sync_all():
    return [(rule, sync_rule(rule)) for rule in VoucherRule.objects.filter(is_active=True)]


def pool_stats(rule):
    return {
        'unclaimed': rule.codes.filter(claimed=False).count(),
        'sent': rule.grants.filter(status=VoucherGrant.SENT).count(),
        'pending': rule.grants.filter(status=VoucherGrant.PENDING).count(),
        'failed': rule.grants.filter(status=VoucherGrant.FAILED).count(),
        'capped': rule.grants.filter(status=VoucherGrant.CAPPED).count(),
    }
