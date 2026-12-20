"""Offline access behavior using isolated credentials and synthetic Civitai replies."""

from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import socket
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import test_safety
from discovery import cloud_identity, oauth
from discovery.capture import AutoCapture
from discovery.history import HistoryArchive, LOCAL_ZONE
from discovery.settings import AppSettings
from discovery.social import SocialClient
from discovery.taste import TasteStore


class OfflineAccess(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.tokens = {'access_token': 'old-access', 'client_id': oauth.BUILTIN_CLIENT_ID,
                       'expires_at': int(self.now) + 3600, 'identity': {'id': 7},
                       'scope': '917539'}
        self.saved = None
        for mock in (patch.object(oauth, '_load_stored', side_effect=self.load),
                     patch.object(oauth, '_save_stored', side_effect=self.save),
                     patch.object(oauth, '_delete_linux', side_effect=lambda: setattr(self, 'saved', None)),
                     patch.object(oauth, '_uses_dpapi', return_value=False),
                     patch.object(oauth, '_uses_secret_service', return_value=True),
                     patch.object(oauth, '_SESSION_STATE', {'running': False, 'attemptedAt': 0, 'error': None}),
                     patch.object(oauth, 'client_id', return_value=oauth.BUILTIN_CLIENT_ID),
                     patch.object(oauth.time, 'time', side_effect=lambda: self.now)):
            self.enterContext(mock)
        self.save(self.tokens)

    def load(self):
        if self.saved is None:
            raise RuntimeError('Not connected')
        return json.loads(self.saved)

    def save(self, tokens):
        self.saved = json.dumps(tokens)

    def transport(self, payload):
        def reply(request, **_):
            self.assertEqual(request.full_url, oauth.AUTH_BASE + '/token')
            if isinstance(payload, Exception):
                raise payload
            return io.BytesIO(json.dumps(payload).encode())
        return patch.object(oauth.urllib.request, 'urlopen', side_effect=reply)

    def legacy(self, *, expires_in=-1):
        self.save({**self.tokens, 'expires_at': int(self.now) + expires_in, 'refresh_token': 'first'})

    def test_both_interactive_paths_keep_permissions_and_pkce(self):
        for community in (False, True):
            for response in ({'refresh_token': 'legacy'}, {'refresh_token': 'consented'}, {}):
                with self.subTest(community=community, response=response):
                    self.legacy(expires_in=3600)
                    flow = {}
                    def open_browser(url, **_):
                        params = parse_qs(urlsplit(url).query)
                        self.assertEqual(params['scope'], ['917539 offline_access'])
                        self.assertEqual(params['code_challenge_method'], ['S256'])
                        self.assertEqual(params['nonce'], ['n'*43])
                        flow.update(params)
                        server.return_value.result = {'state': params['state'][0], 'code': 'code'}
                    def exchange_code(name, values):
                        challenge = oauth.base64.urlsafe_b64encode(oauth.hashlib.sha256(
                            values['code_verifier'].encode()).digest()).rstrip(b'=').decode()
                        self.assertEqual(flow['code_challenge'], [challenge])
                        return {'access_token': 'new-access', 'scope': '917539', 'id_token': 'proof', **response}
                    with patch.object(oauth.http.server, 'ThreadingHTTPServer') as server, \
                         patch.object(oauth.webbrowser, 'open', side_effect=open_browser), \
                         patch.object(oauth, '_post', side_effect=exchange_code), \
                         patch.object(oauth, '_userinfo', return_value={'id': 7}), \
                         patch.object(cloud_identity, 'challenge', return_value={'nonce': 'n'*43}), \
                         patch.object(cloud_identity, 'exchange', return_value={'member_id': 7}) as exchange:
                        (oauth.reconnect_community if community else oauth.login)()
                    self.assertEqual(exchange.call_args.args[0], 'proof')
                    self.assertEqual(self.load().get('refresh_token'), response.get('refresh_token'))
                    self.assertNotIn('id_token', self.load())
                    self.assertEqual(oauth.get_access_token(), 'new-access')

    def test_access_only_available_up_to_expiry_then_requires_sign_in(self):
        self.now += 3599
        with patch.object(oauth, '_post') as post:
            self.assertEqual(oauth.get_access_token(), 'old-access')
            self.assertEqual(oauth.session_status()['sessionState'], 'ready')
            self.now += 1
            with self.assertRaises(oauth.OAuthReauthenticationRequired):
                SocialClient().query('image.get', {'id': 1})
            self.assertTrue(oauth.session_status()['needsReauthentication'])
            post.assert_not_called()

    def test_rejected_access_only_token_requires_sign_in_immediately(self):
        with self.assertRaises(oauth.OAuthReauthenticationRequired):
            oauth.refresh_access_token('old-access')
        self.assertFalse(oauth.status()['connected'])

    def test_existing_authorization_rotates_and_preserves_identity_and_scope(self):
        self.legacy()
        with self.transport({'access_token': 'new-access', 'refresh_token': 'second'}) as post:
            self.assertEqual(oauth.get_access_token(), 'new-access')
            self.assertEqual(self.load()['refresh_token'], 'second')
            self.assertEqual(self.load()['identity'], {'id': 7})
            self.assertEqual(self.load()['scope'], '917539')
            self.assertEqual(post.call_count, 1)

    def test_no_replacement_never_retains_old_token(self):
        for replacement in ({}, {'refresh_token': None}, {'refresh_token': 'first'}):
            self.legacy()
            with self.transport({'access_token': 'new-access', 'expires_in': 10, **replacement}) as post:
                self.assertEqual(oauth.get_access_token(), 'new-access')
                self.assertNotIn('refresh_token', self.load())
                self.now += 10
                with self.assertRaises(oauth.OAuthReauthenticationRequired):
                    oauth.get_access_token()
                self.assertEqual(post.call_count, 1)

    def provider_error(self, status, code):
        return HTTPError(oauth.AUTH_BASE + '/token', status, 'synthetic', {},
                         io.BytesIO(json.dumps({'error': code}).encode()))

    def test_revoked_grant_and_rate_limit_are_distinct(self):
        for status, code, expected in ((400, 'invalid_grant', oauth.OAuthReauthenticationRequired),
                                      (429, 'rate_limited', oauth.OAuthTemporarilyUnavailable)):
            self.legacy()
            with self.transport(self.provider_error(status, code)):
                with self.assertRaises(expected):
                    oauth.get_access_token()
            self.assertEqual(self.load().get('refresh_token'), 'first' if status == 429 else None)
            self.assertEqual(bool(self.load().get('reauth_required')), status == 400)

    def test_definite_connect_failure_keeps_grant_for_later_rotation(self):
        self.legacy()
        with self.transport(URLError(socket.gaierror('synthetic DNS outage'))):
            with self.assertRaises(oauth.OAuthTemporarilyUnavailable):
                oauth.get_access_token()
        self.assertEqual(self.load()['refresh_token'], 'first')
        with self.transport({'access_token': 'new-access', 'refresh_token': 'second'}):
            self.assertEqual(oauth.get_access_token(), 'new-access')

    def test_ambiguous_transport_errors_and_malformed_replies_never_replay(self):
        for payload in (TimeoutError(), self.provider_error(503, 'invalid_grant'),
                        {'access_token': 'new-access', 'expires_in': None}, []):
            self.legacy()
            with self.transport(payload) as post:
                with self.assertRaises(oauth.OAuthTemporarilyUnavailable):
                    oauth.get_access_token()
                self.assertNotIn('refresh_token', self.load())
                with self.assertRaises(oauth.OAuthReauthenticationRequired):
                    oauth.get_access_token()
                self.assertEqual(post.call_count, 1)

    def test_ambiguous_proactive_refresh_keeps_live_access_and_does_not_retry(self):
        self.legacy(expires_in=60)
        with self.transport(TimeoutError()) as post:
            self.assertEqual(oauth.get_access_token(), 'old-access')
            self.assertEqual(oauth.get_access_token(), 'old-access')
            self.assertNotIn('refresh_token', self.load())
            self.assertEqual(post.call_count, 1)

    def test_disconnect_then_access_only_reconnection(self):
        with patch.object(oauth, '_revoke') as revoke:
            oauth.disconnect()
        revoke.assert_any_call('old-access', 'access_token', oauth.BUILTIN_CLIENT_ID)
        self.assertFalse(oauth.session_status()['cachedSession'])
        with patch.object(cloud_identity, 'challenge', side_effect=OSError), \
             patch.object(oauth, '_authorize_tokens', return_value={
                 'access_token': 'new-access', 'expires_at': int(self.now)+60,
                 'client_id': oauth.BUILTIN_CLIENT_ID}), \
             patch.object(oauth, '_userinfo', return_value={'id': 7}):
            oauth.login()
        self.assertEqual(oauth.get_access_token(), 'new-access')

    def test_expiry_during_background_archive_failure_is_not_completion(self):
        root = Path(oauth.APP_DATA) / 'archive-case'
        archive = HistoryArchive(root / 'history')
        settings = AppSettings(root / 'settings.json')
        now = datetime.fromtimestamp(self.now, LOCAL_ZONE)
        day = (now.date() - timedelta(days=1)).isoformat()
        key = archive.archive_key(day, 'morning')
        capture = AutoCapture(archive, settings, now=lambda: now)
        requested = threading.Event()
        def failing_feed(*args, **kwargs):
            requested.set()
            self.now += 3601
            oauth.get_access_token()
            self.fail('Expired authorization unexpectedly worked')
        # Inject at the feed boundary. Production's public archive fetch does
        # not use account OAuth; authenticated enrichment is a separate sweep.
        with patch.object(capture, 'pending_blocks', return_value=[(day, 'morning')]), \
             patch.object(archive, '_request', side_effect=failing_feed):
            outcome = capture.run_once()
        self.assertTrue(requested.is_set())
        self.assertEqual(outcome['captured'], [])
        self.assertEqual(outcome['failed'], [key])
        self.assertFalse(archive.status(key)['archiveComplete'])
        self.assertIn(key, capture.recovery.entries())

    def test_expired_authorization_leaves_tag_preparation_pending(self):
        store = TasteStore(Path(oauth.APP_DATA) / 'tag-case')
        self.now += 3601
        with patch('discovery.taste.random.uniform', return_value=0), \
             patch.object(oauth.urllib.request, 'urlopen') as network:
            with self.assertRaises(oauth.OAuthReauthenticationRequired):
                store.sweep_image_tags(SocialClient(), [42], threading.Event())
            network.assert_not_called()
        coverage = store.tag_preparation_coverage([42])
        self.assertEqual(coverage['pending'], 1)
        self.assertEqual(coverage['unavailable'], 0)
        self.assertFalse(coverage['complete'])


if __name__ == '__main__':
    unittest.main()
