import json
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from webhooks import mailchimp_client
from webhooks.models import WebhookEvent

from . import service, uber_client
from .forms import VoucherRuleDeleteForm, VoucherRuleForm
from .models import VoucherRule

logger = logging.getLogger(__name__)

PAGE_SIZE = 25
SAMPLE_EVENTS = 20
MAX_SAMPLE_PATHS = 60


def _integration_status():
    return {
        'uber': uber_client.is_configured(),
        'mailchimp': mailchimp_client.is_configured(),
    }


def _flatten(node, prefix='', out=None):
    """{dot.path: sample value} for every scalar in a JSON payload; list items
    collapse onto the list's path (matching how rules resolve paths)."""
    if out is None:
        out = {}
    if isinstance(node, dict):
        for key, value in node.items():
            _flatten(value, f'{prefix}.{key}' if prefix else str(key), out)
    elif isinstance(node, list):
        for item in node:
            _flatten(item, prefix, out)
    elif prefix and prefix not in out:
        out[prefix] = '' if node is None else str(node)[:80]
    return out


def _payload_fields(endpoint_id=None):
    """Field paths seen in recent JSON webhooks, to help pick the ticket field."""
    qs = WebhookEvent.objects.order_by('-created_at')
    if endpoint_id:
        qs = qs.filter(endpoint_id=endpoint_id)
    paths = {}
    for body in qs.values_list('body', flat=True)[:SAMPLE_EVENTS]:
        try:
            payload = json.loads(body)
        except (ValueError, TypeError):
            continue
        for path, sample in _flatten(payload).items():
            paths.setdefault(path, sample)
        if len(paths) >= MAX_SAMPLE_PATHS:
            break
    return sorted(paths.items())[:MAX_SAMPLE_PATHS]


@login_required
def rule_list(request):
    rules = list(VoucherRule.objects.select_related('endpoint'))
    for rule in rules:
        rule.stats = service.pool_stats(rule)
    return render(request, 'vouchers/rule_list.html', {
        'rules': rules,
        'integrations': _integration_status(),
    })


def _sync_with_message(request, rule):
    if not uber_client.is_configured():
        messages.warning(request, 'Saved. Uber is not configured yet, so nothing was sent to Uber.')
        return
    result = service.sync_rule(rule)
    if result.ok:
        messages.success(request, f'Synced with Uber: {result.summary()}.')
    else:
        messages.error(request, f'Uber sync failed: {result.error}')


def _form_page(request, form, rule=None):
    endpoint_id = rule.endpoint_id if rule else None
    return render(request, 'vouchers/rule_form.html', {
        'form': form,
        'rule': rule,
        'is_edit': rule is not None,
        'payload_fields': _payload_fields(endpoint_id),
        'integrations': _integration_status(),
    })


@login_required
def rule_create(request):
    form = VoucherRuleForm(request.POST or None)
    if form.is_valid():
        rule = form.save()
        messages.success(request, f'Voucher rule "{rule.name}" created.')
        if rule.is_active:
            _sync_with_message(request, rule)
        return redirect('vouchers:rule_detail', id=rule.id)
    return _form_page(request, form)


@login_required
def rule_edit(request, id):
    rule = get_object_or_404(VoucherRule, id=id)
    form = VoucherRuleForm(request.POST or None, instance=rule)
    if form.is_valid():
        rule = form.save()
        messages.success(request, f'Voucher rule "{rule.name}" updated.')
        if rule.is_active and (rule.uber_dirty or not rule.uber_program_id):
            _sync_with_message(request, rule)
        return redirect('vouchers:rule_detail', id=rule.id)
    return _form_page(request, form, rule)


@login_required
def rule_detail(request, id):
    rule = get_object_or_404(VoucherRule.objects.select_related('endpoint'), id=id)
    grants = rule.grants.select_related('code', 'webhook_event')
    status = request.GET.get('status', '')
    if status:
        grants = grants.filter(status=status)
    page_obj = Paginator(grants, PAGE_SIZE).get_page(request.GET.get('page'))
    return render(request, 'vouchers/rule_detail.html', {
        'rule': rule,
        'stats': service.pool_stats(rule),
        'page_obj': page_obj,
        'selected_status': status,
        'statuses': rule.grants.model.STATUSES,
        'integrations': _integration_status(),
    })


@login_required
@require_POST
def rule_sync(request, id):
    rule = get_object_or_404(VoucherRule, id=id)
    _sync_with_message(request, rule)
    return redirect('vouchers:rule_detail', id=rule.id)


@login_required
def rule_delete(request, id):
    rule = get_object_or_404(VoucherRule, id=id)
    form = VoucherRuleDeleteForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        name = rule.name
        if form.cleaned_data['cancel_uber_program'] and rule.uber_program_id:
            try:
                uber_client.cancel_program(rule.uber_program_id)
            except uber_client.UberAPIError as e:
                messages.error(request, f'Could not cancel the Uber program, so the rule was kept: {e}')
                return redirect('vouchers:rule_detail', id=rule.id)
        rule.delete()
        messages.success(request, f'Voucher rule "{name}" deleted.')
        return redirect('vouchers:rule_list')
    return render(request, 'vouchers/rule_confirm_delete.html', {
        'rule': rule,
        'form': form,
        'stats': service.pool_stats(rule),
    })
