"""Minimal Uber for Business Vouchers API client.

Docs: https://developer.uber.com/docs/vouchers/introduction

Like the other integration clients in this repo it uses plain urllib and is
configured from settings. Unlike them, failures raise UberAPIError with a
readable message so the sync job can surface it on the rule in the UI. Nothing
in the webhook request path calls this module.
"""
import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

TOKEN_CACHE_KEY = 'uber_vouchers_access_token'
SCOPE = 'organizations.voucher_programs'
TIMEOUT = 30


class UberAPIError(Exception):
    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def is_configured():
    return bool(
        getattr(settings, 'UBER_CLIENT_ID', '')
        and getattr(settings, 'UBER_CLIENT_SECRET', '')
        and getattr(settings, 'UBER_ORGANIZATION_ID', '')
    )


def _api_base():
    return getattr(settings, 'UBER_API_BASE', 'https://api.uber.com').rstrip('/')


def _org_path():
    org = urllib.parse.quote(settings.UBER_ORGANIZATION_ID, safe='')
    return f'/v1/organizations/{org}'


def _fetch_token():
    body = urllib.parse.urlencode({
        'client_id': settings.UBER_CLIENT_ID,
        'client_secret': settings.UBER_CLIENT_SECRET,
        'grant_type': 'client_credentials',
        'scope': SCOPE,
    }).encode()
    req = urllib.request.Request(
        settings.UBER_AUTH_URL, data=body, method='POST',
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read() or b'{}')
    except urllib.error.HTTPError as e:
        raise UberAPIError(
            f'Uber auth failed ({e.code}): {e.read()[:300].decode(errors="replace")}',
            status=e.code,
        )
    except Exception as e:
        raise UberAPIError(f'Uber auth request failed: {e}')
    token = data.get('access_token')
    if not token:
        raise UberAPIError('Uber auth response had no access_token')
    # Tokens last ~30 days and Uber allows only 100 new tokens/hour, so cache.
    expires_in = int(data.get('expires_in') or 3600)
    cache.set(TOKEN_CACHE_KEY, token, timeout=max(60, expires_in - 3600))
    return token


def _token():
    return cache.get(TOKEN_CACHE_KEY) or _fetch_token()


def _request(method, path, data=None, _retry=True):
    if not is_configured():
        raise UberAPIError('Uber is not configured (set UBER_CLIENT_ID, UBER_CLIENT_SECRET, '
                           'UBER_ORGANIZATION_ID).')
    url = f'{_api_base()}{_org_path()}{path}'
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers={
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {_token()}',
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 401 and _retry:
            cache.delete(TOKEN_CACHE_KEY)
            return _request(method, path, data, _retry=False)
        raw = e.read()[:1000].decode(errors='replace')
        code = None
        message = raw
        try:
            err = json.loads(raw)
            code = err.get('code')
            message = err.get('message') or raw
        except Exception:
            pass
        logger.warning('Uber %s %s returned %s: %s', method, path, e.code, raw)
        raise UberAPIError(f'Uber API {e.code} {code or ""}: {message}'.strip(),
                           status=e.code, code=code)
    except UberAPIError:
        raise
    except Exception as e:
        logger.warning('Uber %s %s failed', method, path, exc_info=True)
        raise UberAPIError(f'Uber request failed: {e}')


def _epoch_ms(dt):
    return int(dt.timestamp() * 1000)


def build_program_payload(rule, number_of_codes=None):
    """Uber create/update payload for a VoucherRule. Pass number_of_codes for
    create; omit it for a PATCH."""
    payload = {
        'name': rule.name,
        'currency_code': rule.currency_code.upper(),
        'starts_at': _epoch_ms(rule.starts_at),
        'ends_at': _epoch_ms(rule.ends_at),
        'timezone': rule.timezone,
        'voucher_type': rule.voucher_type,
        'value_per_trip_max_amount': float(rule.amount_per_trip),
        'value_per_period_max_trips': rule.trips_per_voucher,
        'value_recurrence_period': 'SINGLE',
        'vehicle_category_types': list(rule.vehicle_categories or []),
        'description': f'Familiar Faces voucher rule {rule.id}',
    }
    if rule.expense_memo:
        payload['expense_memo'] = rule.expense_memo
    if rule.has_geofence:
        location = {
            'latitude': float(rule.venue_lat),
            'longitude': float(rule.venue_lng),
            'radius': max(20, int(rule.venue_radius_m)),
            'address': rule.venue_address,
        }
        payload['trip_restriction_type'] = rule.trip_restriction_type
        if rule.trip_restriction_type != 'DROPOFF_ONLY':
            payload['pickup_locations'] = [location]
        if rule.trip_restriction_type != 'PICKUP_ONLY':
            payload['dropoff_locations'] = [location]
    if number_of_codes is not None:
        payload['code_scheme'] = 'MULTI_CODE_SINGLE_REDEEM'
        payload['number_of_codes'] = number_of_codes
    return payload


def create_program(rule, number_of_codes):
    """Returns the new voucher_program_id."""
    data = _request('POST', '/voucher-programs',
                    build_program_payload(rule, number_of_codes=number_of_codes))
    program_id = (data or {}).get('voucher_program_id')
    if not program_id:
        raise UberAPIError(f'Uber create program returned no voucher_program_id: {data}')
    return program_id


def update_program(rule, started):
    """PATCH the program. Once a program is live Uber only lets you edit some
    fields (start time and vehicle categories are locked), so drop those."""
    payload = build_program_payload(rule)
    payload.pop('currency_code', None)
    payload.pop('voucher_type', None)
    if started:
        payload.pop('starts_at', None)
        payload.pop('vehicle_category_types', None)
    path = f'/voucher-programs/{urllib.parse.quote(rule.uber_program_id, safe="")}'
    return _request('PATCH', path, payload)


def generate_codes(program_id, number_of_codes):
    path = f'/voucher-programs/{urllib.parse.quote(program_id, safe="")}/codes/generate'
    return _request('POST', path, {'number_of_codes': number_of_codes})


def get_codes(program_id):
    """Returns (total_number_of_codes, [code dicts])."""
    path = f'/voucher-programs/{urllib.parse.quote(program_id, safe="")}/codes'
    data = _request('GET', path) or {}
    codes = data.get('codes') or []
    return int(data.get('total_number_of_codes') or len(codes)), codes


def cancel_program(program_id):
    path = f'/voucher-programs/{urllib.parse.quote(program_id, safe="")}/cancel'
    return _request('POST', path)


def code_link(code):
    """Best redemption link for a code dict from get_codes. The docs show
    redemption_link without a scheme, so normalise it."""
    link = (code.get('redemption_link') or code.get('code_link') or '').strip()
    if link and not link.startswith(('http://', 'https://')):
        link = f'https://{link}'
    if not link and code.get('code_text'):
        link = f'https://m.uber.com/?promotion_code={urllib.parse.quote(code["code_text"])}'
    return link
