from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from io import BytesIO, StringIO
import json
import hashlib
from pathlib import Path
import runpy
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from server import (DashboardHandler, GOOGLE_UA, execute_google_ai, google_ai_model_quota,
                    google_ai_quota_periods, provider_response_ok, query_agy_quotas)


def quota(five_hour=0.8, weekly=0.4):
    return {'groups': [
        {'displayName': 'Claude and GPT models', 'buckets': [
            {'window': '5h', 'remainingFraction': 1},
        ]},
        {'displayName': 'Gemini Models', 'buckets': [
            {'window': 'weekly', 'remainingFraction': weekly},
            {'window': '5h', 'remainingFraction': five_hour},
        ]},
    ]}


def model_quota(model_id='gemini-3.8-flash-tiered', remaining=0.9899333):
    return {'models': {model_id: {'quotaInfo': {'remainingFraction': remaining}}}}


def agron_quota(weekly=0.6, five_hour=0.2, model_remaining=0.9):
    payload = model_quota('gemini-4-agron', model_remaining)
    payload['models']['gemini-4-agron']['displayName'] = 'GEMINI 4 AGRON'
    payload['models']['gemini-3.8-flash-tiered'] = {'quotaInfo': {'remainingFraction': 1}}
    payload['groups'] = [{'displayName': 'GEMINI 4 AGRON', 'buckets': [
        {'window': '5h', 'remainingFraction': five_hour},
        {'window': 'weekly', 'remainingFraction': weekly, 'resetTime': '2026-11-01T00:00:00Z'},
    ]}]
    return payload


def argon_quota():
    return {'models': {f'gemini-4-argon-{effort}': {
        'displayName': f'Gemini 4 Argon ({effort.title()})',
        'quotaInfo': {'remainingFraction': 0.9},
    } for effort in ['high', 'medium', 'low']}, 'groups': [{
        'displayName': 'Gemini 4 Argon', 'buckets': [{
            'bucketId': 'gemini-argon-wtu-weekly', 'window': 'weekly',
            'remainingFraction': 0.65, 'resetTime': '2026-11-01T00:00:00Z',
        }],
    }]}


class QuotaApiTests(unittest.TestCase):
    def test_gemini_five_hour_is_separate_from_weekly_and_third_party(self):
        result = google_ai_quota_periods(quota())
        self.assertEqual(result['fiveHour'], {'remainingPercent': 80, 'resetAt': None})
        self.assertEqual(result['weekly'], {'remainingPercent': 40, 'resetAt': None})

    def test_missing_or_invalid_five_hour_is_never_assumed_unused(self):
        for fraction in (None, True, '', 'invalid', float('nan'), float('inf'), -0.1, 1.1):
            with self.subTest(fraction=fraction), self.assertRaises(ValueError):
                google_ai_quota_periods(quota(fraction))
        with self.assertRaises(ValueError):
            google_ai_quota_periods({'groups': []})

    def test_zero_remaining_is_a_valid_quota_and_missing_weekly_stays_absent(self):
        self.assertEqual(google_ai_quota_periods(quota(0, None)), {
            'fiveHour': {'remainingPercent': 0, 'resetAt': None}, 'weekly': None,
        })

    def test_weekly_only_gemini_group_is_valid_without_falling_back_to_models(self):
        payload = {
            'models': {'gemini-4-hydrogen-sonar': {'quotaInfo': {'remainingFraction': 1}}},
            'groups': [{'displayName': 'Gemini Models', 'buckets': [{
                'bucketId': 'gemini-weekly', 'window': 'weekly',
                'remainingFraction': 0, 'resetTime': '2026-12-10T06:27:40Z',
            }]}],
        }
        self.assertEqual(google_ai_quota_periods(payload), {
            'fiveHour': None,
            'weekly': {'remainingPercent': 0, 'resetAt': '2026-12-10T06:27:40Z'},
            'weeklyOnly': True,
        })
        with mock.patch('server.execute_google_ai', return_value=(200, json.dumps(payload), '')):
            response = query_agy_quotas({'acc_alpha': {'source': 'googleAi', 'refreshToken': 'REDACTED'}}, {}, ['acc_alpha'])
        account = response['accounts']['acc_alpha']
        self.assertTrue(account['ok'])
        self.assertTrue(account['weeklyOnly'])
        self.assertIsNone(account['fiveHour'])
        self.assertEqual(account['weekly'], {'remainingPercent': 0, 'resetAt': '2026-12-10T06:27:40Z'})
        self.assertIsNone(account['fallback'])

    def test_retrieve_user_quota_summary_resolves_project_after_403(self):
        weekly_only = {'groups': [{'displayName': 'Gemini Models', 'buckets': [{
            'bucketId': 'gemini-weekly', 'window': 'weekly',
            'remainingFraction': 0, 'resetTime': '2026-12-10T06:27:40Z',
        }]}]}
        seen_bodies = []

        class Response(BytesIO):
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            url = request.full_url
            raw = request.data.decode('utf-8') if request.data else ''
            seen_bodies.append((url, raw))
            if 'oauth2' in url:
                return Response(b'{"access_token": "REDACTED"}')
            if url.endswith(':fetchAvailableModels'):
                return Response(json.dumps(model_quota('gemini-4-hydrogen-sonar', 1)).encode())
            if url.endswith(':loadCodeAssist'):
                return Response(json.dumps({'cloudaicompanionProject': 'aicode-consumers'}).encode())
            if url.endswith(':retrieveUserQuotaSummary'):
                parsed = json.loads(raw or '{}')
                if parsed.get('project') == 'aicode-consumers':
                    return Response(json.dumps(weekly_only).encode())
                raise HTTPError(url, 403, 'Forbidden', {}, BytesIO(b'{"error":{"code":403}}'))
            raise HTTPError(url, 404, 'Not Found', {}, BytesIO())

        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake_urlopen):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        periods = google_ai_quota_periods(json.loads(body))
        self.assertTrue(periods['weeklyOnly'])
        self.assertIsNone(periods['fiveHour'])
        self.assertEqual(periods['weekly']['remainingPercent'], 0)
        summary_bodies = [json.loads(raw or '{}') for url, raw in seen_bodies if url.endswith(':retrieveUserQuotaSummary')]
        self.assertIn({'project': 'aicode-consumers'}, summary_bodies)

    def test_preserves_reported_reset_without_inventing_missing_reset(self):
        payload = quota()
        payload['groups'][1]['buckets'][1]['resetTime'] = '2026-01-01T05:00:00Z'
        self.assertEqual(google_ai_quota_periods(payload)['fiveHour']['resetAt'], '2026-01-01T05:00:00Z')

    def test_business_error_cannot_supply_successful_quota(self):
        payload = quota()
        payload['error'] = {'message': 'fixture business failure'}
        with self.assertRaises(ValueError):
            google_ai_quota_periods(payload)

    def test_queries_only_requested_google_accounts_and_redacts_failures(self):
        accounts = {
            'acc_alpha': {'source': 'googleAi', 'refreshToken': 'REDACTED_ALPHA'},
            'acc_beta': {'source': 'googleAi', 'refreshToken': 'REDACTED_BETA'},
            'acc_other': {'source': 'kimi', 'curl': 'REDACTED_CURL'},
        }

        def execute(credentials, **kwargs):
            if credentials['refreshToken'] == 'REDACTED_ALPHA':
                return 200, json.dumps(quota()), ''
            return 401, 'REDACTED_PROVIDER_BODY', 'REDACTED_PROVIDER_ERROR'

        with mock.patch('server.execute_google_ai', side_effect=execute) as call:
            response = query_agy_quotas(accounts, {}, ['acc_alpha', 'acc_beta', 'acc_other', 'acc_missing'])
        self.assertTrue(response['ok'])
        self.assertEqual(call.call_count, 2)
        self.assertTrue(response['accounts']['acc_alpha']['ok'])
        self.assertIsNotNone(response['accounts']['acc_alpha']['updatedAt'])
        self.assertFalse(response['accounts']['acc_beta']['ok'])
        self.assertIsNone(response['accounts']['acc_beta']['updatedAt'])
        self.assertNotIn('REDACTED_', json.dumps(response))

    def test_http_200_with_unusable_body_is_a_query_failure(self):
        with mock.patch('server.execute_google_ai', return_value=(200, '{"groups":[]}', '')):
            response = query_agy_quotas({'acc_alpha': {'source': 'googleAi', 'refreshToken': 'REDACTED'}}, {}, ['acc_alpha'])
        self.assertFalse(response['ok'])
        self.assertIsNone(response['accounts']['acc_alpha']['fiveHour'])

    def test_model_only_quota_reports_a_fallback_without_becoming_successful(self):
        body = json.dumps(model_quota(remaining=0.9899333))
        with mock.patch('server.execute_google_ai', return_value=(200, body, '')):
            response = query_agy_quotas({'acc_alpha': {'source': 'googleAi', 'refreshToken': 'REDACTED'}}, {}, ['acc_alpha'])
        account = response['accounts']['acc_alpha']
        # The contract is unchanged: no explicit 5-hour window is a failed query.
        self.assertFalse(account['ok'])
        self.assertIsNone(account['fiveHour'])
        self.assertEqual(account['fallback'], {
            'modelId': 'gemini-3.8-flash-tiered',
            'remainingPercent': 98.99333,
            'resetAt': None,
        })
        self.assertNotIn('REDACTED', json.dumps(response))

    def _fake_google(self, bodies):
        seen = []

        class Response(BytesIO):
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            url = request.full_url
            seen.append(url)
            if 'oauth2' in url:
                return Response(b'{"access_token": "REDACTED"}')
            if url in bodies:
                return Response(json.dumps(bodies[url]).encode())
            for host, body in bodies.items():
                if url.startswith(host + '/'):
                    return Response(json.dumps(body).encode())
            raise HTTPError(url, 404, 'Not Found', {}, BytesIO())
        return seen, fake_urlopen

    def test_skips_quota_host_without_gemini_group(self):
        third_party = {'groups': [{'displayName': 'Claude and GPT models', 'buckets': [{'window': '5h', 'remainingFraction': 1}]}]}
        seen, fake = self._fake_google({
            'https://daily-cloudcode-pa.googleapis.com': third_party,
            'https://cloudcode-pa.googleapis.com': quota(),
        })
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(google_ai_quota_periods(json.loads(body))['fiveHour']['remainingPercent'], 80)
        quota_urls = [url for url in seen if 'oauth2' not in url]
        self.assertEqual(quota_urls[0], 'https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels')

    def test_daily_host_takes_precedence_over_stale_production_summary(self):
        seen, fake = self._fake_google({
            'https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': model_quota(),
            'https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': quota(five_hour=0.95, weekly=0.99),
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': quota(five_hour=1.0, weekly=0.37),
        })
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(google_ai_quota_periods(json.loads(body)), {
            'fiveHour': {'remainingPercent': 95.0, 'resetAt': None},
            'weekly': {'remainingPercent': 99.0, 'resetAt': None},
        })
        self.assertNotIn('https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary', seen)

    def test_daily_weekly_only_starter_quota_stops_before_stale_production(self):
        starter = {'groups': [{'displayName': 'Gemini Models', 'buckets': [
            {'bucketId': 'gemini-weekly', 'window': 'weekly', 'remainingFraction': 0.9897},
        ]}]}
        stale = {'groups': [{'displayName': 'Gemini Models', 'buckets': [
            {'bucketId': 'gemini-weekly', 'window': 'weekly', 'remainingFraction': 0},
        ]}]}
        seen, fake = self._fake_google({
            'https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': model_quota(),
            'https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': starter,
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': stale,
        })
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(google_ai_quota_periods(json.loads(body)), {
            'fiveHour': None,
            'weekly': {'remainingPercent': 98.97, 'resetAt': None},
            'weeklyOnly': True,
        })
        self.assertNotIn('https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary', seen)

    def test_dropped_connection_on_one_host_falls_through_to_next_host(self):
        from http.client import RemoteDisconnected
        seen, fake = self._fake_google({'https://cloudcode-pa.googleapis.com': quota()})

        def flaky(request, timeout=None):
            if request.full_url.startswith('https://daily-cloudcode-pa.googleapis.com/'):
                seen.append(request.full_url)
                raise RemoteDisconnected('Remote end closed connection without response')
            return fake(request, timeout)
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=flaky):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(google_ai_quota_periods(json.loads(body))['fiveHour']['remainingPercent'], 80)
        self.assertIn('https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels', seen)

    def test_dropped_connection_everywhere_is_reported_without_raising(self):
        from http.client import RemoteDisconnected

        def dropped(request, timeout=None):
            if 'oauth2' in request.full_url:
                return self._fake_google({})[1](request, timeout)
            raise RemoteDisconnected('Remote end closed connection without response')
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=dropped):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, body), (1, ''))
        self.assertIn('Remote end closed connection without response', error)

    def test_oauth_retries_same_client_after_transient_timeout(self):
        from urllib.error import URLError
        seen, fake = self._fake_google({
            'https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': model_quota(),
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': quota(),
        })
        oauth_attempts = 0

        def flaky_oauth(request, timeout=None):
            nonlocal oauth_attempts
            if 'oauth2' in request.full_url:
                oauth_attempts += 1
                if oauth_attempts == 1:
                    raise URLError('The handshake operation timed out')
                if oauth_attempts == 2:
                    raise TimeoutError('The read operation timed out')
            return fake(request, timeout)

        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=flaky_oauth):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'}, attempts=3)
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(oauth_attempts, 3)
        self.assertEqual(google_ai_quota_periods(json.loads(body))['weekly']['remainingPercent'], 40)

    def test_quota_read_timeout_retries_instead_of_aborting_or_degrading(self):
        _, fake = self._fake_google({
            'https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': model_quota(),
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': quota(),
        })
        counts = {}

        def flaky_quota(request, timeout=None):
            url = request.full_url
            counts[url] = counts.get(url, 0) + 1
            if url.endswith(':fetchAvailableModels') and counts[url] == 1:
                raise TimeoutError('The read operation timed out')
            if url.endswith(':retrieveUserQuotaSummary') and counts[url] <= 2:
                raise TimeoutError('The read operation timed out')
            return fake(request, timeout)

        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=flaky_quota):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'}, attempts=3)
        self.assertEqual((code, error), (200, ''))
        periods = google_ai_quota_periods(json.loads(body))
        self.assertEqual(periods['fiveHour']['remainingPercent'], 80)
        self.assertEqual(periods['weekly']['remainingPercent'], 40)

    def test_per_request_timeout_falls_through_to_next_host_instead_of_raising(self):
        seen, fake = self._fake_google({'https://cloudcode-pa.googleapis.com': quota()})

        def primary_times_out(request, timeout=None):
            if request.full_url.startswith('https://daily-cloudcode-pa.googleapis.com/'):
                seen.append(request.full_url)
                raise TimeoutError('The read operation timed out')
            return fake(request, timeout)

        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=primary_times_out):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'}, attempts=2)
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(google_ai_quota_periods(json.loads(body))['fiveHour']['remainingPercent'], 80)
        self.assertIn('https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels', seen)

    def test_retry_uses_fresh_request_after_proxy_mutation(self):
        _, fake = self._fake_google({
            'https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': model_quota(),
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': quota(),
        })
        seen_types = []

        class MutatingOpener:
            def open(self, request, timeout=None):
                seen_types.append((request.full_url, request.type))
                # Simulate urllib ProxyHandler mutating Request.type from https to http.
                request.set_proxy('127.0.0.1:8080', 'http')
                if len(seen_types) == 2:
                    raise TimeoutError('The read operation timed out')
                return fake(request, timeout)

        with mock.patch('server._google_opener', return_value=MutatingOpener()):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED', 'proxy': 'http://127.0.0.1:8080'}, attempts=3)
        self.assertEqual((code, error), (200, ''))
        self.assertTrue(all(scheme == 'https' for _, scheme in seen_types), seen_types)

    def test_third_party_only_response_is_not_successful_gemini_quota(self):
        third_party = {'groups': [{'displayName': 'Claude and GPT models', 'buckets': [{'window': '5h', 'remainingFraction': 1}]}]}
        _, fake = self._fake_google({'https://cloudcode-pa.googleapis.com': third_party})
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual(code, 1)
        self.assertEqual(body, '')
        self.assertIn('quota endpoints failed', error)
        self.assertFalse(provider_response_ok('googleAi', 200, json.dumps(third_party)))

    def test_fallback_reads_preferred_model_after_all_summary_hosts(self):
        bodies = {base + '/v1internal:retrieveUserQuotaSummary': {'groups': []} for base in (
            'https://cloudcode-pa.googleapis.com', 'https://daily-cloudcode-pa.googleapis.com',
            'https://daily-cloudcode-pa.sandbox.googleapis.com',
        )}
        bodies['https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels'] = model_quota()
        seen, fake = self._fake_google(bodies)
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(google_ai_model_quota(json.loads(body))['modelId'], 'gemini-3.8-flash-tiered')
        self.assertEqual(len([url for url in seen if url.endswith(':retrieveUserQuotaSummary')]), 3)
        self.assertTrue(seen[-1].endswith(':retrieveUserQuotaSummary'))

    def test_agron_catalog_is_joined_to_its_weekly_summary_before_returning(self):
        catalog = {'models': agron_quota()['models']}
        summary = {'groups': quota()['groups'] + agron_quota()['groups']}
        seen, fake = self._fake_google({
            'https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': catalog,
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': summary,
        })
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        payload = json.loads(body)
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(payload['models'], catalog['models'])
        self.assertEqual(payload['groups'], summary['groups'])
        self.assertEqual(google_ai_model_quota(payload)['modelId'], 'gemini-4-agron')
        self.assertTrue(provider_response_ok('googleAi', 200, body))
        self.assertEqual(seen[-1], 'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary')

    def test_consumer_build_metadata_reveals_canonical_argon_catalog_and_weekly_quota(self):
        catalog = argon_quota()
        _, modern = self._fake_google({
            'https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': {'models': catalog['models']},
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': {'groups': catalog['groups']},
        })
        _, legacy = self._fake_google({'https://cloudcode-pa.googleapis.com': model_quota()})
        agents = []

        def upstream(request, timeout=None):
            if 'oauth2' in request.full_url:
                return modern(request, timeout)
            agent = request.get_header('User-agent') or ''
            agents.append(agent)
            native_profile = all(marker in agent for marker in (
                'antigravity-cli/', 'cl=1000353293', 'auth_method=consumer',
            ))
            return (modern if native_profile else legacy)(request, timeout)

        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=upstream):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        payload = json.loads(body)
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(payload['groups'], catalog['groups'])
        self.assertEqual(google_ai_model_quota(payload)['modelName'], 'GEMINI 4 ARGON')
        self.assertTrue(provider_response_ok('googleAi', 200, body))
        self.assertTrue(all(agent == GOOGLE_UA for agent in agents))
        with mock.patch('server.GOOGLE_UA', 'antigravity-tools/1.1.5'), mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=upstream):
            code, body, _ = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual(code, 200)
        self.assertEqual(google_ai_model_quota(json.loads(body))['modelId'], 'gemini-3.8-flash-tiered')

    def test_canonical_argon_ids_win_over_legacy_agron_aliases(self):
        payload = agron_quota()
        payload['models'].update(argon_quota()['models'])
        selected = google_ai_model_quota(payload)
        self.assertEqual(selected['modelId'], 'gemini-4-argon-high')
        self.assertEqual(selected['modelName'], 'GEMINI 4 ARGON')

    def test_later_model_host_can_enable_agron_before_accepting_legacy_summary(self):
        _, fake = self._fake_google({
            'https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': model_quota(),
            'https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': {'models': agron_quota()['models']},
            'https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': {'groups': agron_quota()['groups']},
        })
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(google_ai_model_quota(json.loads(body))['planLabel'], 'Agron')

    def test_agron_weekly_is_sought_before_returning_a_five_hour_only_summary(self):
        five_hour = agron_quota(weekly=None)
        weekly = agron_quota()
        _, fake = self._fake_google({
            'https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': {'models': weekly['models']},
            'https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': {'groups': five_hour['groups']},
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': {'groups': weekly['groups']},
        })
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(json.loads(body)['groups'], weekly['groups'])

    def test_argon_weekly_does_not_stop_lookup_before_regular_gemini_windows(self):
        catalog = argon_quota()
        seen, fake = self._fake_google({
            'https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': {'models': catalog['models']},
            'https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': {'groups': catalog['groups']},
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': quota(),
        })
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        payload = json.loads(body)
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(payload['models'], catalog['models'])
        self.assertEqual(payload['groups'][0], catalog['groups'][0])
        self.assertEqual(google_ai_quota_periods(payload), {
            'fiveHour': {'remainingPercent': 80, 'resetAt': None},
            'weekly': {'remainingPercent': 40, 'resetAt': None},
        })
        self.assertTrue(provider_response_ok('googleAi', code, body))
        self.assertTrue(seen[-1].startswith('https://cloudcode-pa.googleapis.com/'))

    def test_regular_gemini_windows_are_combined_across_summary_hosts(self):
        _, fake = self._fake_google({
            'https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': model_quota(),
            'https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': quota(five_hour=0.2, weekly=None),
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': quota(five_hour=0.8, weekly=0.4),
        })
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(google_ai_quota_periods(json.loads(body)), {
            'fiveHour': {'remainingPercent': 20, 'resetAt': None},
            'weekly': {'remainingPercent': 40, 'resetAt': None},
        })

    def test_argon_only_summary_does_not_relabel_third_party_windows_as_gemini(self):
        catalog = argon_quota()
        third_party = quota()['groups'][0]
        _, fake = self._fake_google({
            'https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': {'models': catalog['models']},
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': {'groups': catalog['groups'] + [third_party]},
        })
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertTrue(provider_response_ok('googleAi', code, body))
        with self.assertRaises(ValueError):
            google_ai_quota_periods(json.loads(body))

    def test_agron_capability_accepts_display_name_and_enum_but_not_disabled_models(self):
        for metadata in [{'displayName': 'GEMINI 4 AGRON'}, {'model': 'MODEL_GEMINI_4_AGRON'}]:
            payload = {'models': {'MODEL_FIXTURE': {**metadata, 'quotaInfo': {'remainingFraction': 0}}}}
            result = google_ai_model_quota(payload)
            self.assertEqual(result['planLabel'], 'Agron')
            self.assertEqual(result['remainingPercent'], 0)
            self.assertTrue(provider_response_ok('googleAi', 200, json.dumps(payload)))
            for unavailable in [{'disabled': True}, {'available': False}]:
                variant = {'models': {'MODEL_FIXTURE': {**payload['models']['MODEL_FIXTURE'], **unavailable}}}
                self.assertIsNone(google_ai_model_quota(variant))

    def test_agron_presence_without_any_agron_quota_rejects_flash_and_other_group_quota(self):
        payload = agron_quota(weekly=None, five_hour=None, model_remaining=None)
        payload['groups'] += quota()['groups']
        self.assertIsNone(google_ai_model_quota(payload))
        self.assertFalse(provider_response_ok('googleAi', 200, json.dumps(payload)))
        _, fake = self._fake_google({'https://cloudcode-pa.googleapis.com': payload})
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual(code, 1)
        self.assertEqual(body, '')

    def test_agron_summary_is_usable_even_if_model_level_fraction_is_missing(self):
        payload = agron_quota(model_remaining=None)
        self.assertIsNone(google_ai_model_quota(payload))
        self.assertTrue(provider_response_ok('googleAi', 200, json.dumps(payload)))

    def test_agron_group_or_raw_bucket_alone_does_not_establish_model_availability(self):
        payload = {'groups': agron_quota()['groups'], 'buckets': [
            {'modelId': 'gemini-4-agron', 'remainingFraction': 0.5},
        ]}
        self.assertFalse(provider_response_ok('googleAi', 200, json.dumps(payload)))
        self.assertIsNone(google_ai_model_quota(payload))
        with self.assertRaises(ValueError):
            google_ai_quota_periods(payload)

    def test_legacy_per_model_buckets_are_a_valid_fallback_when_models_endpoint_is_unavailable(self):
        buckets = {'buckets': [
            {'modelId': 'gemini-2.5-pro', 'remainingFraction': 1},
            {'modelId': 'gemini-3.8-flash', 'remainingFraction': 0.25},
        ]}
        _, fake = self._fake_google({'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota': buckets})
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(google_ai_model_quota(json.loads(body))['remainingPercent'], 25)

    def test_model_selection_prefers_exact_id_then_alias_not_highest_remaining(self):
        payload = model_quota(remaining=0.7)
        payload['models'].update({
            'gemini-3.8-flash-high': {'quotaInfo': {'remainingFraction': 1}},
            'gemini-3.8-flash': {'quotaInfo': {'remainingFraction': 0.2}},
            'gemini-2.5-pro': {'quotaInfo': {'remainingFraction': 1}},
            'claude-sonnet-4-6': {'quotaInfo': {'remainingFraction': 1}},
        })
        self.assertEqual(google_ai_model_quota(payload), {
            'modelId': 'gemini-3.8-flash', 'remainingPercent': 20, 'resetAt': None,
        })
        del payload['models']['gemini-3.8-flash']
        self.assertEqual(google_ai_model_quota(payload)['modelId'], 'gemini-3.8-flash-tiered')
        del payload['models']['gemini-3.8-flash-tiered']
        self.assertEqual(google_ai_model_quota(payload)['modelId'], 'gemini-3.8-flash-high')

    def test_latest_available_gemini_version_wins_over_fixed_flash_and_larger_remaining(self):
        payload = model_quota(remaining=1)
        payload['models'].update({
            'gemini-3.9-pro': {'quotaInfo': {'remainingFraction': 1}},
            'gemini-3.10-pro': {'quotaInfo': {'remainingFraction': 0}},
            'gemini-9-pro': {'disabled': True, 'quotaInfo': {'remainingFraction': 1}},
            'gemini-8-pro': {'available': False, 'quotaInfo': {'remainingFraction': 1}},
            'gemini-7-pro': {'isInternal': True, 'quotaInfo': {'remainingFraction': 1}},
        })
        payload['buckets'] = [{'modelId': 'gemini-9-pro', 'remainingFraction': 1}]
        self.assertEqual(google_ai_model_quota(payload), {
            'modelId': 'gemini-3.10-pro', 'remainingPercent': 0, 'resetAt': None,
        })
        self.assertTrue(provider_response_ok('googleAi', 200, json.dumps(payload)))

    def test_refresh_preserves_current_public_model_catalog_with_new_gemini_and_claude(self):
        catalog = model_quota('gemini-3.10-pro', 0.2)
        catalog['models']['claude-sonnet-5-5-medium'] = {
            'displayName': 'Claude Sonnet 5.5 (Medium)',
            'quotaInfo': {'remainingFraction': 0.75, 'resetTime': '2026-12-01T05:00:00Z'},
        }
        _, fake = self._fake_google({
            'https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels': catalog,
            'https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary': quota(),
        })
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertEqual(json.loads(body)['models'], catalog['models'])
        self.assertEqual(google_ai_quota_periods(json.loads(body))['weekly']['remainingPercent'], 40)
        self.assertEqual(google_ai_model_quota(json.loads(body))['modelId'], 'gemini-3.10-pro')

    def test_invalid_summary_does_not_hide_valid_model_fallback(self):
        payload = model_quota()
        payload.update(quota(five_hour=None, weekly=None))
        _, fake = self._fake_google({'https://cloudcode-pa.googleapis.com': payload})
        with mock.patch('server._google_opener', return_value=None), mock.patch('server.urlopen', side_effect=fake):
            code, body, error = execute_google_ai({'refreshToken': 'REDACTED'})
        self.assertEqual((code, error), (200, ''))
        self.assertIsNotNone(google_ai_model_quota(json.loads(body)))

    def test_model_zero_quota_is_valid_but_invalid_values_and_errors_are_not(self):
        self.assertEqual(google_ai_model_quota(model_quota(remaining=0)), {
            'modelId': 'gemini-3.8-flash-tiered', 'remainingPercent': 0, 'resetAt': None,
        })
        self.assertTrue(provider_response_ok('googleAi', 200, json.dumps(model_quota(remaining=0))))
        for value in (None, True, False, '', ' ', 'invalid', float('nan'), float('inf'), -0.1, 1.1):
            with self.subTest(value=value):
                payload = model_quota(remaining=value)
                self.assertIsNone(google_ai_model_quota(payload))
                self.assertFalse(provider_response_ok('googleAi', 200, json.dumps(payload)))
        for payload in [dict(model_quota(), error={'message': 'fixture failure'}),
                        {'data': dict(model_quota(), success=False)}]:
            self.assertFalse(provider_response_ok('googleAi', 200, json.dumps(payload)))

    def test_model_fallback_never_invents_rotation_windows(self):
        with self.assertRaises(ValueError):
            google_ai_quota_periods(model_quota())
        with mock.patch('server.execute_google_ai', return_value=(200, json.dumps(model_quota()), '')):
            result = query_agy_quotas({'acc_fixture': {'source': 'googleAi', 'refreshToken': 'REDACTED'}}, {}, ['acc_fixture'])
        self.assertFalse(result['ok'])
        self.assertIsNone(result['accounts']['acc_fixture']['fiveHour'])
        self.assertIsNone(result['accounts']['acc_fixture']['weekly'])

    def test_failed_google_refresh_keeps_last_successful_agron_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            accounts = {'acc_fixture': {'source': 'googleAi', 'refreshToken': 'REDACTED'}}
            cached = {'acc_fixture': {'ok': True, 'status': 200, 'body': json.dumps(agron_quota()),
                                      'error': '', 'updatedAt': '2026-10-22T00:00:00Z'}}
            (root / 'requests.json').write_text(json.dumps(accounts))
            (root / 'results.json').write_text(json.dumps(cached))

            class Handler(DashboardHandler):
                def log_message(self, *_):
                    pass

            for name in ('requests', 'results', 'snapshot', 'credentials', 'order', 'hidden'):
                setattr(Handler, name + '_path', root / (name + '.json'))
            httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                request = Request(f'http://127.0.0.1:{httpd.server_port}/api/refresh', data=b'{}',
                                  headers={'Content-Type': 'application/json'})
                body = json.dumps(agron_quota(weekly=None, five_hour=None, model_remaining=None))
                with mock.patch('server.execute_google_ai', return_value=(200, body, '')):
                    with urlopen(request, timeout=5) as response:
                        result = json.load(response)
                self.assertFalse(result['acc_fixture']['ok'])
                self.assertEqual(json.loads((root / 'results.json').read_text()), cached)
                self.assertEqual(json.loads((root / 'requests.json').read_text()), accounts)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

    def test_deadline_expires_before_network_request(self):
        with mock.patch('server.time.monotonic', return_value=50), mock.patch('server.urlopen') as call:
            with self.assertRaises(TimeoutError):
                execute_google_ai({'refreshToken': 'REDACTED'}, deadline=49)
        call.assert_not_called()

    def test_endpoint_preserves_all_state_bytes_and_rejects_invalid_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = {name: root / (name + '.json') for name in (
                'requests', 'credentials', 'results', 'snapshot', 'order', 'hidden',
            )}
            for name, path in paths.items():
                value = {'acc_alpha': {'source': 'googleAi', 'refreshToken': 'REDACTED'}} if name == 'requests' else {'fixture': name}
                path.write_text(json.dumps(value) + '\n')
            before = {name: path.read_bytes() for name, path in paths.items()}

            class Handler(DashboardHandler):
                def log_message(self, *_):
                    pass

            for name, path in paths.items():
                setattr(Handler, name + '_path', path)
            httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{httpd.server_port}/api/agy/quotas'
                body = json.dumps({'accountIds': ['acc_alpha', 'acc_alpha']}).encode()
                with mock.patch('server.execute_google_ai', return_value=(200, json.dumps(quota()), '')) as call:
                    with urlopen(Request(url, data=body, headers={'Content-Type': 'application/json'}), timeout=5) as response:
                        output = json.load(response)
                self.assertEqual(call.call_count, 1)
                self.assertEqual(list(output['accounts']), ['acc_alpha'])
                self.assertEqual({name: path.read_bytes() for name, path in paths.items()}, before)
                for ids in ([], 'acc_alpha', [None], [''], ['acc_alpha'] * 21):
                    with self.subTest(ids=ids), self.assertRaises(HTTPError) as caught:
                        urlopen(Request(url, data=json.dumps({'accountIds': ids}).encode()), timeout=5)
                    self.assertEqual(caught.exception.code, 400)
                    caught.exception.close()
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.rotation = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/agy_quota_rotate.py'))['select_dashboard_profile'].__globals__
        self.profiles = dict.fromkeys(['alpha', 'beta', 'beta_alias'])
        self.config = {'dashboardUrl': 'http://localhost:8080', 'accountIds': {
            'alpha': 'acc_alpha', 'beta': 'acc_beta', 'beta_alias': 'acc_beta',
        }}
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def response(self, alpha, beta, beta_weekly=100, alpha_weekly=100):
        def row(value, weekly=None):
            return {'ok': True, 'updatedAt': self.now.isoformat(),
                    'fiveHour': {'remainingPercent': value},
                    'weekly': None if weekly is None else {'remainingPercent': weekly}}
        return {'ok': True, 'accounts': {'acc_alpha': row(alpha, alpha_weekly), 'acc_beta': row(beta, beta_weekly)}}

    def select(self, response, current='alpha'):
        self.rotation['query_dashboard'] = mock.Mock(return_value=response)
        with redirect_stdout(StringIO()):
            result = self.rotation['select_dashboard_profile'](self.profiles, current, self.config, self.now)
        self.rotation['query_dashboard'].assert_called_once_with(self.config, ['acc_alpha', 'acc_beta'])
        return result

    def model_row(self, remaining, reset_minutes=None, model_id='gemini-3.8-flash-tiered'):
        fallback = {'modelId': model_id, 'remainingPercent': remaining}
        if reset_minutes is not None:
            fallback['resetAt'] = (self.now + timedelta(minutes=reset_minutes)).isoformat()
        return {'ok': False, 'updatedAt': None, 'fiveHour': None, 'weekly': None,
                'fallback': fallback,
                'error': 'Google AI returned no explicit 5-hour window; only a per-model quota is available'}

    def test_model_only_quota_is_usable_when_no_window_account_exists(self):
        response = {'ok': True, 'accounts': {
            'acc_alpha': self.model_row(40, 5),
            'acc_beta': self.model_row(90, 30),
        }}
        # Selection now depends on per-model values instead of falling back to
        # the fixed hourly order.
        self.assertEqual(self.select(response), ('beta', 90))

    def test_model_quota_only_account_can_beat_a_depleted_window_account(self):
        response = self.response(20, 90, 30, 10)
        response['accounts']['acc_beta']['ok'] = False
        response['accounts']['acc_beta']['fiveHour'] = None
        response['accounts']['acc_beta']['weekly'] = None
        response['accounts']['acc_beta']['fallback'] = {'modelId': 'gemini-3.8-flash-tiered', 'remainingPercent': 99}
        # acc_alpha is window-limited by weekly (10%), while acc_beta only reports
        # its per-model pool (99%). Rotation must pick the account with more
        # headroom instead of being stuck on the window-limited one.
        self.assertEqual(self.select(response), ('beta', 99))

    def test_model_fallback_can_be_disabled(self):
        self.config['modelFallback'] = False
        response = {'ok': True, 'accounts': {
            'acc_alpha': self.model_row(40, 5),
            'acc_beta': self.model_row(90, 30),
        }}
        with self.assertRaises(RuntimeError):
            self.select(response)

    def test_model_only_accounts_still_tie_break_on_reset(self):
        response = {'ok': True, 'accounts': {
            'acc_alpha': self.model_row(80, 60),
            'acc_beta': self.model_row(80, 10),
        }}
        self.assertEqual(self.select(response, current='alpha'), ('beta', 80))

    def test_selection_is_limited_by_the_more_depleted_quota_window(self):
        self.assertEqual(self.select(self.response(20, 90, 5)), ('alpha', 20))
        self.assertEqual(self.select(self.response(90, 30, 95, 10)), ('beta', 30))

    def test_equal_combined_scores_keep_current_despite_different_window_values(self):
        self.assertEqual(self.select(self.response(20, 90, 20, 95), current='beta_alias'), ('beta_alias', 20))

    def test_missing_weekly_is_skipped_without_assuming_full_quota(self):
        self.assertEqual(self.select(self.response(100, 70, 50, None)), ('beta', 50))
        with self.assertRaises(RuntimeError):
            self.select(self.response(100, 70, None, None))

    def test_equal_quota_prefers_five_hour_reset_soonest_over_current_account(self):
        response = self.response(80, 80)
        for aid, minutes in (('acc_alpha', 120), ('acc_beta', 10)):
            response['accounts'][aid]['fiveHour']['resetAt'] = (self.now + timedelta(minutes=minutes)).isoformat()
            response['accounts'][aid]['weekly']['resetAt'] = (self.now + timedelta(days=5)).isoformat()
        self.assertEqual(self.select(response, current='alpha'), ('beta', 80))

    def test_weekly_reset_also_participates_in_tie_breaking(self):
        response = self.response(80, 80)
        for row in response['accounts'].values():
            row['fiveHour']['resetAt'] = (self.now + timedelta(hours=4)).isoformat()
        response['accounts']['acc_alpha']['weekly']['resetAt'] = (self.now + timedelta(minutes=5)).isoformat()
        response['accounts']['acc_beta']['weekly']['resetAt'] = (self.now + timedelta(days=2)).isoformat()
        self.assertEqual(self.select(response, current='beta'), ('alpha', 80))

    def test_equal_quota_and_reset_time_preserve_current_alias(self):
        response = self.response(80, 80)
        for row in response['accounts'].values():
            row['fiveHour']['resetAt'] = (self.now + timedelta(hours=2)).isoformat()
        self.assertEqual(self.select(response, current='beta_alias'), ('beta_alias', 80))

    def test_unknown_reset_time_is_not_fabricated_as_zero(self):
        response = self.response(80, 80)
        response['accounts']['acc_alpha']['fiveHour']['resetAt'] = 'invalid'
        response['accounts']['acc_beta']['fiveHour']['resetAt'] = (self.now + timedelta(minutes=30)).isoformat()
        self.assertEqual(self.select(response, current='alpha'), ('beta', 80))
        self.assertIsNone(self.rotation['reset_seconds']({'resetAt': None}, self.now))

    def test_higher_quota_precedes_earlier_reset_and_due_reset_does_not_restore_quota(self):
        response = self.response(90, 80)
        response['accounts']['acc_alpha']['fiveHour']['resetAt'] = (self.now + timedelta(hours=5)).isoformat()
        response['accounts']['acc_beta']['fiveHour']['resetAt'] = (self.now - timedelta(minutes=1)).isoformat()
        self.assertEqual(self.select(response, current='beta'), ('alpha', 90))
        self.assertEqual(self.rotation['reset_seconds'](response['accounts']['acc_beta']['fiveHour'], self.now), 0)

    def test_duplicate_alias_and_equal_quota_keep_current_account(self):
        self.assertEqual(self.select(self.response(90, 90), current='beta_alias'), ('beta_alias', 90))

    def test_known_exhausted_weekly_account_is_not_usable(self):
        self.assertEqual(self.select(self.response(20, 90, 0)), ('alpha', 20))

    def test_weekly_only_account_uses_weekly_quota_instead_of_model_fallback(self):
        response = self.response(99, 10, 10, 92)
        response['accounts']['acc_beta'] = {
            'ok': True,
            'updatedAt': self.now.isoformat(),
            'fiveHour': None,
            'weekly': {'remainingPercent': 0, 'resetAt': (self.now + timedelta(days=7)).isoformat()},
            'weeklyOnly': True,
            'fallback': None,
        }
        self.assertEqual(self.select(response, current='beta'), ('alpha', 92))
        response['accounts']['acc_beta']['weekly']['remainingPercent'] = 100
        self.assertEqual(self.select(response, current='alpha'), ('beta', 100))

    def test_all_zero_quotas_remain_valid_and_keep_current(self):
        self.assertEqual(self.select(self.response(0, 0), current='beta'), ('beta', 0))

    def test_partial_failure_uses_successful_account(self):
        response = self.response(30, 100)
        response['accounts']['acc_beta'] = {'ok': False}
        self.assertEqual(self.select(response), ('alpha', 30))

    def test_pending_login_identity_is_skipped_then_automatically_becomes_ready(self):
        self.config['identityHashes'] = {'alpha': hashlib.sha256(b'new-subject').hexdigest()}
        self.profiles = {alias: {'info': {'sub': 'old-subject'}} for alias in self.profiles}
        self.assertEqual(self.select(self.response(100, 20)), ('beta', 20))
        self.profiles['alpha']['info']['sub'] = 'new-subject'
        self.assertEqual(self.select(self.response(100, 20)), ('alpha', 100))

    def test_stale_invalid_and_unsuccessful_responses_are_failures(self):
        for change in ('stale', 'future', 'invalid', 'failed', 'missing'):
            response = self.response(30, 100)
            for row in response['accounts'].values():
                if change == 'stale': row['updatedAt'] = (self.now - timedelta(minutes=3)).isoformat()
                if change == 'future': row['updatedAt'] = (self.now + timedelta(minutes=2)).isoformat()
                if change == 'invalid': row['fiveHour']['remainingPercent'] = None
                if change == 'failed': row['ok'] = False
                if change == 'missing': row.pop('fiveHour')
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.select(response)

    def test_hourly_fallback_keeps_the_original_wraparound(self):
        for hour in range(24):
            self.assertEqual(self.rotation['target_profile'](self.profiles, hour)[0], list(self.profiles)[hour % 3])

    def test_busy_account_lock_skips_without_querying_or_switching(self):
        manager = {'account_lock': mock.Mock(side_effect=BlockingIOError)}
        self.rotation['run_locked'] = mock.Mock()
        with redirect_stdout(StringIO()):
            self.assertEqual(self.rotation['run_hourly'](manager), 0)
        self.rotation['run_locked'].assert_not_called()

    def run_with_fixture_manager(self, query, hour=1, identity_hashes=None, switch_error=None):
        """Exercise the real decision, switch and verification sequence in isolation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = {**self.config, 'identityHashes': identity_hashes or {}}
            path = root / 'rotation.json'
            path.write_text(json.dumps(config))
            self.rotation['CONFIG_PATH'] = path
            self.rotation['query_dashboard'] = query
            self.rotation['probe_models'] = mock.Mock(return_value=(0, 'gemini-fixture-model'))
            active = {'active': 'alpha', 'desired_active': 'alpha'}
            profiles = {alias: {'token_path': alias, 'info': {'sub': 'old-subject'}} for alias in self.profiles}
            installed = ['alpha']

            def switch(alias):
                if switch_error:
                    raise switch_error
                installed[0] = alias
                active.update(active=alias, desired_active=alias)

            def verify(expected):
                if installed[0] != expected:
                    raise RuntimeError('fixture identity mismatch')

            manager = {'SWITCH_DIR': root, 'auto_init': mock.Mock(), 'sync_live_token': mock.Mock(),
                       'list_profiles': lambda: profiles, 'get_config': lambda: active,
                       'read_token_data': lambda path: path, 'cmd_switch': mock.Mock(side_effect=switch),
                       'verify_live_token': mock.Mock(side_effect=verify)}
            captured = StringIO()
            with redirect_stdout(captured):
                try:
                    result = self.rotation['run_locked'](manager, self.now.replace(hour=hour))
                except RuntimeError as error:
                    result = error
            return result, dict(active), manager['cmd_switch'], captured.getvalue()

    def test_real_dashboard_decision_installs_and_verifies_the_maximum(self):
        query = mock.Mock(return_value=self.response(20, 90))
        code, active, switch, output = self.run_with_fixture_manager(query, hour=0)
        self.assertEqual(code, 0)
        self.assertEqual(active, {'active': 'beta', 'desired_active': 'beta'})
        switch.assert_called_once_with('beta')
        self.assertIn('source=dashboard target=beta verified=true', output)

    def test_transport_failure_runs_the_original_hourly_switch(self):
        query = mock.Mock(side_effect=OSError('fixture unreachable'))
        code, active, switch, output = self.run_with_fixture_manager(query)
        self.assertEqual(code, 0)
        self.assertEqual(active['active'], 'beta')
        switch.assert_called_once_with('beta')
        self.assertIn('FALLBACK', output)
        self.assertIn('source=hourly-fallback target=beta verified=true', output)

    def test_pending_identity_cannot_be_selected_by_hourly_fallback(self):
        query = mock.Mock(side_effect=OSError('fixture unreachable'))
        result, active, switch, _ = self.run_with_fixture_manager(
            query, identity_hashes={'beta': hashlib.sha256(b'new-subject').hexdigest()},
        )
        self.assertIsInstance(result, RuntimeError)
        self.assertEqual(active['active'], 'alpha')
        switch.assert_not_called()
        self.rotation['probe_models'].assert_not_called()

    def test_switch_failure_does_not_fall_back_after_a_successful_query(self):
        query = mock.Mock(return_value=self.response(20, 90))
        result, active, switch, output = self.run_with_fixture_manager(query, hour=0, switch_error=RuntimeError('fixture Keychain failure'))
        self.assertIsInstance(result, RuntimeError)
        self.assertEqual(active['active'], 'alpha')
        switch.assert_called_once_with('beta')
        self.assertNotIn('FALLBACK', output)


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.rotation = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/agy_quota_rotate.py'))['select_dashboard_profile'].__globals__
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / 'alert.json'
        self.rotation['ALERT_PATH'] = self.path
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def tearDown(self):
        self.directory.cleanup()

    def run_once(self, condition, now=None, config=None):
        output = StringIO()
        with redirect_stdout(output):
            self.rotation['alert_sequence'](condition, config or {}, now or self.now, 1)
        return output.getvalue()

    def test_healthy_run_clears_the_streak_file(self):
        self.path.write_text(json.dumps({'runs': 5}))
        self.assertEqual(self.run_once(False), '')
        self.assertFalse(self.path.exists())

    def test_degraded_runs_stay_quiet_until_the_threshold(self):
        self.path.unlink(missing_ok=True)
        first = self.run_once(True, config={'alertAfterRuns': 3})
        second = self.run_once(True, config={'alertAfterRuns': 3})
        self.assertNotIn('ALERT ', first + second)
        self.assertIn('DEGRADED runs=2/3', second)

    def test_threshold_run_emits_one_alert_per_hour(self):
        config = {'alertAfterRuns': 2}
        self.run_once(True, config=config)
        third = self.run_once(True, config=config)
        self.assertIn('ALERT runs=2', third)
        # A second unhealthy run within the hour must not repeat the alert.
        later = self.run_once(True, now=self.now + timedelta(minutes=10), config=config)
        self.assertNotIn('ALERT ', later)
        # After an hour it may alert again.
        self.assertIn('ALERT runs=4', self.run_once(True, now=self.now + timedelta(hours=2), config=config))

    def test_invalid_threshold_falls_back_to_three(self):
        for value in (0, -1, True, 'x', None):
            self.path.unlink(missing_ok=True)
            self.assertNotIn('ALERT ', self.run_once(True, config={'alertAfterRuns': value}))
        self.path.unlink(missing_ok=True)
        self.assertIn('DEGRADED runs=1/3', self.run_once(True, config={'alertAfterRuns': 'x'}))


if __name__ == '__main__':
    unittest.main()
