import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from webhooks.models import WebhookEndpoint, WebhookEvent

from . import service, uber_client
from .forms import VoucherRuleForm
from .models import VoucherCode, VoucherGrant, VoucherRule

UBER_SETTINGS = dict(
    UBER_CLIENT_ID='cid', UBER_CLIENT_SECRET='secret', UBER_ORGANIZATION_ID='org-1',
    UBER_VOUCHER_POOL_SIZE=3,
)


def make_rule(**kwargs):
    now = timezone.now()
    defaults = dict(
        name='FF Oakland ride home', ticket_field='ticket_type', ticket_value='VIP + Ride',
        amount_per_trip=Decimal('20.00'), starts_at=now - timedelta(hours=1),
        ends_at=now + timedelta(days=2),
    )
    defaults.update(kwargs)
    return VoucherRule.objects.create(**defaults)


def add_codes(rule, n, start=0):
    return [
        VoucherCode.objects.create(rule=rule, code_id=f'c{start + i}', code_text=f'CODE{start + i}',
                                   code_link=f'https://redeem.uber.com/CODE{start + i}')
        for i in range(n)
    ]


class ResolvePathTests(TestCase):
    def test_top_level(self):
        self.assertEqual(service.resolve_path({'ticket_type': 'VIP'}, 'ticket_type'), ['VIP'])

    def test_nested_lists(self):
        payload = {'order': {'tickets': [{'type': {'name': 'VIP'}}, {'type': {'name': 'GA'}}]}}
        self.assertEqual(service.resolve_path(payload, 'order.tickets.type.name'), ['VIP', 'GA'])

    def test_missing_and_dict_values(self):
        self.assertEqual(service.resolve_path({'a': {'b': 1}}, 'a'), [])
        self.assertEqual(service.resolve_path({'a': 1}, 'x.y'), [])
        self.assertEqual(service.resolve_path({'a': 1}, ''), [])


class MatchingTests(TestCase):
    def setUp(self):
        self.endpoint = WebhookEndpoint.objects.create(name='Tickets')
        self.other = WebhookEndpoint.objects.create(name='Other')

    def event(self, endpoint=None):
        return WebhookEvent.objects.create(endpoint=endpoint or self.endpoint, method='POST', body='{}')

    def test_case_insensitive_ticket_match(self):
        rule = make_rule()
        self.assertTrue(service.rule_matches(rule, self.event(), {'ticket_type': ' vip + ride '}))
        self.assertFalse(service.rule_matches(rule, self.event(), {'ticket_type': 'GA'}))

    def test_endpoint_and_event_name_filters(self):
        rule = make_rule(endpoint=self.endpoint, event_name_contains='oakland')
        payload = {'ticket_type': 'VIP + Ride', 'event_name': 'Familiar Faces: Oakland'}
        self.assertTrue(service.rule_matches(rule, self.event(), payload))
        self.assertFalse(service.rule_matches(rule, self.event(self.other), payload))
        self.assertFalse(service.rule_matches(
            rule, self.event(), {**payload, 'event_name': 'Familiar Faces: Seattle'}))

    def test_inactive_and_ended_rules_ignored(self):
        make_rule(is_active=False)
        make_rule(ends_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(service.matching_rules(self.event(), {'ticket_type': 'VIP + Ride'}), [])


@mock.patch('vouchers.service.mailchimp_client')
class IssueTests(TestCase):
    def setUp(self):
        self.endpoint = WebhookEndpoint.objects.create(name='Tickets')
        self.payload = {'account_email': 'Buyer@Example.com', 'ticket_type': 'VIP + Ride'}

    def event(self):
        return WebhookEvent.objects.create(endpoint=self.endpoint, method='POST',
                                           body=json.dumps(self.payload))

    def test_claims_code_and_delivers_via_mailchimp(self, mc):
        mc.is_configured.return_value = True
        mc.set_merge_fields.return_value = True
        mc.apply_tags.return_value = True
        rule = make_rule()
        add_codes(rule, 2)

        [grant] = service.handle_webhook_event(self.event(), self.payload)

        self.assertEqual(grant.status, VoucherGrant.SENT)
        self.assertEqual(grant.email, 'buyer@example.com')
        self.assertEqual(grant.code.code_id, 'c0')
        self.assertTrue(VoucherCode.objects.get(code_id='c0').claimed)
        mc.set_merge_fields.assert_called_once_with(
            'buyer@example.com', {'UBERLINK': 'https://redeem.uber.com/CODE0'})
        mc.apply_tags.assert_called_once_with('buyer@example.com', ['Uber Voucher Sent'])

    def test_replay_does_not_issue_twice(self, mc):
        mc.is_configured.return_value = True
        mc.set_merge_fields.return_value = True
        mc.apply_tags.return_value = True
        rule = make_rule()
        add_codes(rule, 2)
        service.handle_webhook_event(self.event(), self.payload)
        service.handle_webhook_event(self.event(), self.payload)
        self.assertEqual(VoucherGrant.objects.count(), 1)
        self.assertEqual(VoucherCode.objects.filter(claimed=True).count(), 1)
        self.assertEqual(mc.set_merge_fields.call_count, 1)

    def test_empty_pool_leaves_grant_pending(self, mc):
        make_rule()
        [grant] = service.handle_webhook_event(self.event(), self.payload)
        self.assertEqual(grant.status, VoucherGrant.PENDING)
        self.assertIsNone(grant.code)
        mc.set_merge_fields.assert_not_called()

    def test_cap_respected(self, mc):
        mc.is_configured.return_value = True
        mc.set_merge_fields.return_value = True
        mc.apply_tags.return_value = True
        rule = make_rule(max_vouchers=1)
        add_codes(rule, 3)
        service.handle_webhook_event(self.event(), self.payload)
        [second] = service.handle_webhook_event(
            self.event(), {**self.payload, 'account_email': 'other@example.com'})
        self.assertEqual(second.status, VoucherGrant.CAPPED)
        self.assertIsNone(second.code)

    def test_mailchimp_failure_marks_failed(self, mc):
        mc.is_configured.return_value = True
        mc.set_merge_fields.return_value = False
        rule = make_rule()
        add_codes(rule, 1)
        [grant] = service.handle_webhook_event(self.event(), self.payload)
        self.assertEqual(grant.status, VoucherGrant.FAILED)
        self.assertIn('UBERLINK', grant.error)

    def test_no_email_no_grant(self, mc):
        make_rule()
        self.assertEqual(service.handle_webhook_event(self.event(), {'ticket_type': 'VIP + Ride'}), [])


@override_settings(**UBER_SETTINGS)
@mock.patch('vouchers.service.mailchimp_client')
@mock.patch('vouchers.service.uber_client')
class SyncTests(TestCase):
    def setUp(self):
        self.endpoint = WebhookEndpoint.objects.create(name='Tickets')

    def _uber(self, uber, codes=()):
        uber.UberAPIError = uber_client.UberAPIError
        uber.code_link = uber_client.code_link
        uber.create_program.return_value = 'prog-1'
        uber.get_codes.return_value = (len(codes), list(codes))

    def test_creates_program_and_pulls_codes(self, uber, mc):
        codes = [{'code_id': f'u{i}', 'code_text': f'U{i}', 'redemption_link': f'redeem.uber.com/U{i}'}
                 for i in range(3)]
        self._uber(uber, codes)
        rule = make_rule()

        result = service.sync_rule(rule)

        self.assertTrue(result.ok, result.error)
        uber.create_program.assert_called_once_with(rule, 3)
        rule.refresh_from_db()
        self.assertEqual(rule.uber_program_id, 'prog-1')
        self.assertEqual(rule.codes_requested, 3)
        self.assertEqual(rule.codes.count(), 3)
        self.assertEqual(rule.codes.first().code_link, 'https://redeem.uber.com/U0')
        uber.generate_codes.assert_not_called()  # pool is full

    def test_fulfils_pending_grants(self, uber, mc):
        mc.is_configured.return_value = True
        mc.set_merge_fields.return_value = True
        mc.apply_tags.return_value = True
        rule = make_rule(uber_program_id='prog-1', codes_requested=1)
        event = WebhookEvent.objects.create(endpoint=self.endpoint, method='POST', body='{}')
        [grant] = service.handle_webhook_event(
            event, {'account_email': 'a@example.com', 'ticket_type': 'VIP + Ride'})
        self.assertEqual(grant.status, VoucherGrant.PENDING)

        self._uber(uber, [{'code_id': 'u1', 'code_text': 'U1', 'redemption_link': 'redeem.uber.com/U1'}])
        result = service.sync_rule(rule)

        grant.refresh_from_db()
        self.assertEqual(grant.status, VoucherGrant.SENT)
        self.assertEqual(grant.code.code_text, 'U1')
        self.assertEqual(result.delivered, 1)
        # Pool topped back up: 3 buffer, 0 unclaimed, capped by nothing.
        uber.generate_codes.assert_called_once_with('prog-1', 3)

    def test_waits_while_uber_is_generating(self, uber, mc):
        self._uber(uber, [])
        rule = make_rule(uber_program_id='prog-1', codes_requested=3)
        result = service.sync_rule(rule)
        self.assertIn('Uber is still generating codes', result.notes)
        uber.generate_codes.assert_not_called()

    def test_generation_respects_cap(self, uber, mc):
        self._uber(uber, [])
        rule = make_rule(max_vouchers=2)
        service.sync_rule(rule)
        uber.create_program.assert_called_once_with(rule, 2)

    def test_pushes_dirty_settings(self, uber, mc):
        self._uber(uber, [{'code_id': f'u{i}'} for i in range(3)])
        rule = make_rule(uber_program_id='prog-1', codes_requested=3, uber_dirty=True)
        service.sync_rule(rule)
        uber.update_program.assert_called_once()
        self.assertTrue(uber.update_program.call_args.kwargs['started'])
        rule.refresh_from_db()
        self.assertFalse(rule.uber_dirty)

    def test_uber_error_recorded_on_rule(self, uber, mc):
        self._uber(uber)
        uber.create_program.side_effect = uber_client.UberAPIError('Uber API 403 unauthorized')
        rule = make_rule()
        result = service.sync_rule(rule)
        self.assertFalse(result.ok)
        rule.refresh_from_db()
        self.assertIn('403', rule.last_error)


class ProgramPayloadTests(TestCase):
    def test_payload_with_geofence(self):
        rule = make_rule(
            venue_lat=Decimal('37.804363'), venue_lng=Decimal('-122.271111'), venue_radius_m=150,
            venue_address='1 Broadway, Oakland', trip_restriction_type='DROPOFF_ONLY',
            vehicle_categories=['ECONOMY'], expense_memo='FF OAK', trips_per_voucher=2,
        )
        payload = uber_client.build_program_payload(rule, number_of_codes=5)
        self.assertEqual(payload['code_scheme'], 'MULTI_CODE_SINGLE_REDEEM')
        self.assertEqual(payload['number_of_codes'], 5)
        self.assertEqual(payload['starts_at'], int(rule.starts_at.timestamp() * 1000))
        self.assertEqual(payload['value_per_trip_max_amount'], 20.0)
        self.assertEqual(payload['value_per_period_max_trips'], 2)
        self.assertEqual(payload['vehicle_category_types'], ['ECONOMY'])
        self.assertEqual(payload['expense_memo'], 'FF OAK')
        self.assertEqual(payload['trip_restriction_type'], 'DROPOFF_ONLY')
        self.assertNotIn('pickup_locations', payload)
        self.assertEqual(payload['dropoff_locations'][0]['radius'], 150)
        self.assertAlmostEqual(payload['dropoff_locations'][0]['latitude'], 37.804363)

    def test_payload_without_geofence_or_codes(self):
        payload = uber_client.build_program_payload(make_rule())
        self.assertNotIn('pickup_locations', payload)
        self.assertNotIn('trip_restriction_type', payload)
        self.assertNotIn('code_scheme', payload)

    def test_code_link_normalised(self):
        self.assertEqual(uber_client.code_link({'redemption_link': 'redeem.uber.com/X'}),
                         'https://redeem.uber.com/X')
        self.assertEqual(uber_client.code_link({'code_text': 'AB C'}),
                         'https://m.uber.com/?promotion_code=AB%20C')


class FormTests(TestCase):
    def data(self, **kw):
        start = (timezone.now() + timedelta(days=1)).astimezone(ZoneInfo('America/Los_Angeles'))
        d = {
            'name': 'Ride home', 'is_active': 'on', 'ticket_field': 'ticket_type',
            'ticket_value': 'VIP', 'voucher_type': 'PERSONAL_TRANSPORT', 'currency_code': 'usd',
            'amount_per_trip': '25', 'trips_per_voucher': '1', 'timezone': 'America/Los_Angeles',
            'starts_at': start.strftime('%Y-%m-%dT18:00'),
            'ends_at': (start + timedelta(days=1)).strftime('%Y-%m-%dT04:00'),
            'venue_radius_m': '200', 'trip_restriction_type': 'PICKUP_OR_DROPOFF',
            'mailchimp_merge_field': 'uberlink', 'mailchimp_tag': 'Uber Voucher Sent',
        }
        d.update(kw)
        return d

    def test_times_are_in_rule_timezone(self):
        form = VoucherRuleForm(self.data())
        self.assertTrue(form.is_valid(), form.errors)
        rule = form.save()
        local = timezone.localtime(rule.starts_at, ZoneInfo('America/Los_Angeles'))
        self.assertEqual((local.hour, local.minute), (18, 0))
        self.assertEqual(rule.currency_code, 'USD')
        self.assertEqual(rule.mailchimp_merge_field, 'UBERLINK')
        # Edit form shows the same wall-clock time back.
        edit = VoucherRuleForm(instance=rule)
        self.assertEqual(edit.initial['starts_at'].hour, 18)

    def test_validation(self):
        form = VoucherRuleForm(self.data(venue_lat='37.8', ends_at='2000-01-01T00:00'))
        self.assertFalse(form.is_valid())
        self.assertIn('venue_lng', form.errors)
        self.assertIn('ends_at', form.errors)

    def test_edit_marks_program_dirty(self):
        form = VoucherRuleForm(self.data())
        rule = form.save() if form.is_valid() else None
        rule.uber_program_id = 'prog-1'
        rule.save()
        form = VoucherRuleForm(self.data(amount_per_trip='30'), instance=rule)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.save().uber_dirty)


class ViewTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user(username='owen', password='pw'))

    def test_login_required(self):
        self.client.logout()
        resp = self.client.get(reverse('vouchers:rule_list'))
        self.assertEqual(resp.status_code, 302)

    def test_pages_render(self):
        rule = make_rule()
        endpoint = WebhookEndpoint.objects.create(name='Tickets')
        WebhookEvent.objects.create(endpoint=endpoint, method='POST',
                                    body=json.dumps({'tickets': [{'name': 'VIP'}]}))
        self.assertContains(self.client.get(reverse('vouchers:rule_list')), rule.name)
        self.assertContains(self.client.get(reverse('vouchers:rule_detail', args=[rule.id])), rule.name)
        create = self.client.get(reverse('vouchers:rule_create'))
        self.assertContains(create, 'tickets.name')  # payload field hint
        self.assertEqual(self.client.get(reverse('vouchers:rule_edit', args=[rule.id])).status_code, 200)
        self.assertEqual(self.client.get(reverse('vouchers:rule_delete', args=[rule.id])).status_code, 200)

    def test_create_without_uber_configured(self):
        data = FormTests.data(FormTests())
        resp = self.client.post(reverse('vouchers:rule_create'), data)
        rule = VoucherRule.objects.get()
        self.assertRedirects(resp, reverse('vouchers:rule_detail', args=[rule.id]))

    @override_settings(**UBER_SETTINGS)
    @mock.patch('vouchers.views.service.sync_rule')
    def test_sync_button(self, sync_rule):
        sync_rule.return_value = service.SyncResult()
        rule = make_rule()
        resp = self.client.post(reverse('vouchers:rule_sync', args=[rule.id]))
        self.assertRedirects(resp, reverse('vouchers:rule_detail', args=[rule.id]))
        sync_rule.assert_called_once()

    @mock.patch('vouchers.views.uber_client.cancel_program')
    def test_delete_optionally_cancels_program(self, cancel):
        rule = make_rule(uber_program_id='prog-1')
        self.client.post(reverse('vouchers:rule_delete', args=[rule.id]), {'cancel_uber_program': 'on'})
        cancel.assert_called_once_with('prog-1')
        self.assertFalse(VoucherRule.objects.exists())


@mock.patch('vouchers.service.mailchimp_client')
class WebhookIntegrationTests(TestCase):
    def test_receiver_issues_voucher(self, mc):
        mc.is_configured.return_value = True
        mc.set_merge_fields.return_value = True
        mc.apply_tags.return_value = True
        endpoint = WebhookEndpoint.objects.create(name='Tickets')
        rule = make_rule()
        add_codes(rule, 1)
        body = {'event_name': 'Familiar Faces: Oakland', 'account_email': 'a@example.com',
                'ticket_type': 'VIP + Ride'}
        with mock.patch('webhooks.mailchimp_client.upsert_subscriber'):
            resp = self.client.post(reverse('webhooks:receive_webhook', args=[endpoint.slug]),
                                    data=json.dumps(body), content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        grant = VoucherGrant.objects.get()
        self.assertEqual(grant.status, VoucherGrant.SENT)
        self.assertEqual(grant.webhook_event.endpoint, endpoint)

    def test_receiver_survives_voucher_crash(self, mc):
        endpoint = WebhookEndpoint.objects.create(name='Tickets')
        with mock.patch('vouchers.service.handle_webhook_event', side_effect=RuntimeError('boom')), \
                mock.patch('webhooks.mailchimp_client.upsert_subscriber'), \
                self.assertLogs('webhooks', level='ERROR'):
            resp = self.client.post(reverse('webhooks:receive_webhook', args=[endpoint.slug]),
                                    data=json.dumps({'account_email': 'a@example.com'}),
                                    content_type='application/json')
        self.assertEqual(resp.status_code, 200)
