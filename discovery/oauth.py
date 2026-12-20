"""OAuth 2.0 + PKCE with operating-system-protected per-user tokens."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
import webbrowser

from .paths import data_root


# The OAuth application this build ships with. Civitai's own documentation describes
# registering an application per integration, so shipping one is the expected pattern and
# spares every user a setup step.
#
# Setting this to "" is the switch: the app then ships with no application of its own and
# each user must register one before connecting. Everything else — storage, validation, the
# setup panel, the disabled Connect button — already handles both modes, so no other change
# is needed. Worth flipping if the registration ever becomes a liability: every user's
# authorization runs through it, abuse is attributed to it, and rate limits may be pooled
# across everyone using it.
BUILTIN_CLIENT_ID = "b9e2edf5-4bf0-4381-8823-ed01603256c5"
COMMUNITY_UNSUPPORTED_CLIENT = ('Your custom Civitai application still works with Daily Gallery, but is not supported for Community identity enrollment. '
    'Community requires the built-in application. Reconnecting will not resolve this. Switching applications requires fresh authorization; no switch was made.')
AUTH_BASE = "https://auth.civitai.com/api/auth/oauth"
CALLBACK_PORT = 8765
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}/oauth/callback"
SOCIAL_WRITE = 1 << 19
USER_WRITE = 1 << 1
COLLECTIONS_READ = 1 << 17
COLLECTIONS_WRITE = 1 << 18
READ_SCOPE = 1 | 32  # UserRead | MediaRead
APP_DATA = data_root()
TOKEN_PATH = APP_DATA / "oauth_tokens.dpapi"
KEYRING_SERVICE = "CivitaiDiscoveryBeta"
# Local keyring namespace only; never sent to the registry or another service.
KEYRING_ACCOUNT = hashlib.sha256(str(APP_DATA.resolve()).encode()).hexdigest()
# The 3.0 development namespace must not import a token from an earlier installation.
LEGACY_TOKEN_PATH = TOKEN_PATH  # No credential migration in the isolated 3.0 build.
HEADERS = {"Accept": "application/json", "User-Agent": "CivitaiArtistDiscovery/1.0"}
CLIENT_PATH = APP_DATA / "oauth_client.json"


class OAuthSetupError(RuntimeError):
    """A failure the user can act on, so its message is shown rather than generalised."""


class OAuthReauthenticationRequired(RuntimeError):
    pass


class OAuthTemporarilyUnavailable(RuntimeError):
    pass


class _OAuthRefreshRetryable(OAuthTemporarilyUnavailable):
    """The refresh was definitely not redeemed."""


def _uses_dpapi() -> bool:
    return os.name == "nt"


def _uses_secret_service() -> bool:
    return sys.platform.startswith("linux")


def _unsupported_storage() -> OAuthSetupError:
    return OAuthSetupError(f"Secure OAuth storage is not supported on {sys.platform}. "
                           "Use Windows or a Linux desktop with Secret Service.")


def _stored_client_id() -> str:
    try:
        stored = json.loads(CLIENT_PATH.read_text(encoding="utf-8")).get("clientId")
        return stored.strip() if isinstance(stored, str) else ""
    except (OSError, ValueError):
        return ""


def client_id() -> str:
    """The Civitai application this install authorizes against.

    Order: an environment override for development, then one the user chose, then the
    application this build ships with. Empty means nothing is configured, which happens
    only when the build ships without one.
    """
    override = (os.environ.get("CIVITAI_OAUTH_CLIENT_ID") or "").strip()
    return override or _stored_client_id() or BUILTIN_CLIENT_ID


def client_info() -> dict:
    current = client_id()
    return {"clientId": current, "configured": bool(current), "redirectUri": REDIRECT_URI,
            "hasBuiltin": bool(BUILTIN_CLIENT_ID),
            "isCustom": bool(current) and current != BUILTIN_CLIENT_ID,
            "fromEnvironment": bool((os.environ.get("CIVITAI_OAUTH_CLIENT_ID") or "").strip())}


def set_client_id(value: str | None) -> dict:
    """Record which Civitai application to use, or clear it.

    Any stored authorization belongs to the previous application, so it is removed rather
    than left to fail confusingly on the next call.
    """
    APP_DATA.mkdir(parents=True, exist_ok=True)
    # Disconnect first, while the old application is still the configured one. Revoking a
    # grant requires naming the application that issued it, so switching before
    # disconnecting would leave the old authorization live on the user's Civitai account.
    disconnect()
    cleaned = (value or "").strip()
    if cleaned:
        temporary = CLIENT_PATH.with_suffix(".tmp")
        temporary.write_text(json.dumps({"clientId": cleaned}), encoding="utf-8")
        os.replace(temporary, CLIENT_PATH)
    elif CLIENT_PATH.exists():
        CLIENT_PATH.unlink()
    return client_info()


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _blob(data: bytes):
    buffer = ctypes.create_string_buffer(data)
    return DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer


def _crypt(data: bytes, protect: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("DPAPI credential storage is available on Windows only")
    source, keepalive = _blob(data); result = DATA_BLOB()
    function = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    args = (ctypes.byref(source), "Civitai OAuth tokens", None, None, None, 0, ctypes.byref(result)) if protect else (ctypes.byref(source), None, None, None, None, 0, ctypes.byref(result))
    if not function(*args): raise ctypes.WinError()
    try: return ctypes.string_at(result.pbData, result.cbData)
    finally: ctypes.windll.kernel32.LocalFree(result.pbData); del keepalive


def _linux_keyring():
    """Return a usable Secret Service keyring, never a plaintext fallback."""
    try:
        import keyring
    except ImportError as error:
        raise OAuthSetupError("Secure OAuth storage on Linux requires the 'keyring' "
                              "package. Install the project's requirements and try again.") from error
    try:
        backend = keyring.get_keyring()
    except Exception as error:  # noqa: BLE001
        raise OAuthSetupError("Linux Secret Service could not be opened. Make sure a "
                              "desktop keyring is installed and unlocked.") from error
    backend_name = f"{type(backend).__module__}.{type(backend).__name__}"
    if type(backend).__module__ != "keyring.backends.SecretService":
        raise OAuthSetupError("Secure OAuth storage needs the Linux Secret Service "
                              f"keyring; the active backend is {backend_name}.")
    return keyring


def _load_linux() -> dict:
    keyring = _linux_keyring()
    try:
        serialized = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except Exception as error:  # noqa: BLE001
        raise OAuthSetupError("The Linux Secret Service keyring could not be read. "
                              "Make sure it is unlocked and try again.") from error
    if not serialized:
        raise RuntimeError("Civitai is not connected")
    try:
        return json.loads(serialized)
    except (TypeError, ValueError) as error:
        raise OAuthSetupError("The saved Civitai authorization is invalid. Disconnect "
                              "the credential and connect again.") from error


def _save_linux(tokens: dict) -> None:
    keyring = _linux_keyring()
    try:
        keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT,
                             json.dumps(tokens, separators=(",", ":")))
    except Exception as error:  # noqa: BLE001
        raise OAuthSetupError("The Linux Secret Service keyring could not save the "
                              "authorization. Make sure it is unlocked and try again.") from error


def _delete_linux() -> None:
    keyring = _linux_keyring()
    try:
        keyring.delete_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except keyring.errors.PasswordDeleteError:
        pass
    except Exception as error:  # noqa: BLE001
        raise OAuthSetupError("The Linux Secret Service keyring could not delete the "
                              "authorization. Make sure it is unlocked and try again.") from error


def _migrate_legacy_token() -> None:
    """Move a token saved by an earlier build into the documented data folder."""
    if TOKEN_PATH.exists() or LEGACY_TOKEN_PATH == TOKEN_PATH or not LEGACY_TOKEN_PATH.exists():
        return
    try:
        APP_DATA.mkdir(parents=True, exist_ok=True)
        os.replace(LEGACY_TOKEN_PATH, TOKEN_PATH)
    except OSError:
        pass  # A connection that cannot be moved is simply re-established by the user.


_FILE_LOCK=threading.RLock()
_ROTATED_PENDING=None

def _pending_for_profile():
    return _ROTATED_PENDING if _ROTATED_PENDING and _ROTATED_PENDING['path']==str(TOKEN_PATH.resolve()) else None

def _load() -> dict:
    with _FILE_LOCK:
        pending=_pending_for_profile()
        if pending:
            if time.monotonic()>=pending['retryAt']:
                pending['retryAt']=time.monotonic()+15
                try:_save(pending['tokens'])
                except (OSError,OAuthSetupError):pass
            return json.loads(json.dumps(pending['tokens']))
        return _load_stored()

def _load_stored() -> dict:
    if _uses_secret_service():
        return _load_linux()
    if not _uses_dpapi():
        raise _unsupported_storage()
    _migrate_legacy_token()
    if not TOKEN_PATH.exists(): raise RuntimeError("Civitai is not connected")
    return json.loads(_crypt(TOKEN_PATH.read_bytes(), False).decode())


def _save(tokens: dict) -> None:
    tokens = {key: value for key, value in tokens.items() if key != 'id_token'}
    with _FILE_LOCK:
        _save_stored(tokens)
        global _ROTATED_PENDING
        if _pending_for_profile():_ROTATED_PENDING=None

def _save_rotated(tokens):
    """A redeemed remote rotation must not be discarded if secure storage fails."""
    tokens = {key: value for key, value in tokens.items() if key != 'id_token'}
    try:_save(tokens)
    except (OSError,OAuthSetupError):
        global _ROTATED_PENDING
        with _FILE_LOCK:
            _ROTATED_PENDING={'path':str(TOKEN_PATH.resolve()),'tokens':json.loads(json.dumps(tokens)),
                              'retryAt':time.monotonic()+15}
        raise OAuthTemporarilyUnavailable('Secure credential storage is temporarily unavailable. Keep the app open while it retries.') from None

def _save_stored(tokens: dict) -> None:
    if _uses_secret_service():
        _save_linux(tokens)
        return
    if not _uses_dpapi():
        raise _unsupported_storage()
    from .atomic_file import write_bytes
    write_bytes(TOKEN_PATH,_crypt(json.dumps(tokens,separators=(",",":")).encode(),True))


def _post(name: str, values: dict) -> dict:
    refreshing = name == 'token' and values.get('grant_type') == 'refresh_token'
    request = urllib.request.Request(f"{AUTH_BASE}/{name}", data=urllib.parse.urlencode(values).encode(), method="POST",
        headers={**HEADERS, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        try:
            response = urllib.request.urlopen(request, timeout=20)
        except OSError as error:
            # Only DNS/connect refusal before a redirect proves this POST was
            # never delivered. Timeouts, resets and failures reading a reply don't.
            reason = getattr(error, 'reason', error)
            if (refreshing and not getattr(request, 'redirect_dict', None)
                    and isinstance(reason, (socket.gaierror, ConnectionRefusedError))):
                raise _OAuthRefreshRetryable('Could not connect to Civitai. Try again later.') from None
            raise
        with response:
            return json.loads(response.read(65537))
    except urllib.error.HTTPError as error:
        try:code=json.loads(error.read(8192)).get('error')
        except (ValueError, AttributeError, OSError, http.client.HTTPException):code=None
        finally:error.close()
        direct_refresh = refreshing and not getattr(request, 'redirect_dict', None)
        if direct_refresh and error.code == 400 and code == 'invalid_grant':
            raise OAuthReauthenticationRequired('Your Civitai authorization expired or was revoked. Please sign in again.') from None
        if direct_refresh and error.code == 429 and code == 'rate_limited':
            raise _OAuthRefreshRetryable('Civitai is rate limiting authorization requests. Try again later.') from None
        raise OAuthTemporarilyUnavailable('Civitai authorization is temporarily unavailable. Your saved session was kept.') from None
    except (OSError, ValueError, http.client.HTTPException):
        raise OAuthTemporarilyUnavailable('Civitai authorization is temporarily unavailable. Your saved session was kept.') from None


def _access_expiry(tokens: dict) -> int:
    if not isinstance(tokens, dict) or not isinstance(tokens.get('access_token'), str) or not tokens['access_token'].strip():
        raise OAuthTemporarilyUnavailable('Civitai did not return a valid access token.')
    try:
        return int(time.time()) + int(tokens.get('expires_in', 3600))
    except (TypeError, ValueError, OverflowError):
        raise OAuthTemporarilyUnavailable('Civitai did not return a valid access-token lifetime.') from None


def _refresh_token(tokens: dict) -> str | None:
    token = tokens.get('refresh_token')
    return token if isinstance(token, str) and token.strip() else None


def _userinfo(token: str) -> dict:
    request = urllib.request.Request(f"{AUTH_BASE}/userinfo", headers=HEADERS)
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=30) as response: return json.loads(response.read())


class Callback(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/oauth/callback": self.send_error(404); return
        result = {key: values[0] for key, values in urllib.parse.parse_qs(parsed.query).items()}
        expected = getattr(self.server, "expected_state", None)
        if not expected or not secrets.compare_digest(result.get("state", "").encode("utf-8"), expected.encode("utf-8")):
            self.send_error(400, "Invalid OAuth state")
            return
        # An unsolicited callback must not cancel the pending interactive login.
        with self.server.result_lock:
            if self.server.result is not None:
                self.send_error(409, "Authorization already received")
                return
            self.server.result = result
        body = b"<!doctype html><title>Civitai connected</title><style>body{background:#111;color:#eee;font:20px system-ui;display:grid;place-items:center;height:90vh}</style><h1>Connected. You may close this tab.</h1>"
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *_): return


def _authorize_tokens(requested_scope: int, timeout: int = 300, *, nonce: str | None = None) -> dict:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(32)
    # Signing in is required and the app's whole point is following and reacting, so
    # it asks for those once, on Civitai's consent screen, rather than a second
    # in-app switch the user has to find.
    active = client_id()
    if not active:
        raise OAuthSetupError("No Civitai application is set up yet. Register one on Civitai "
                              "and enter its client ID before connecting.")
    params = {"response_type": "code", "client_id": active, "redirect_uri": REDIRECT_URI, "scope": f"{requested_scope} offline_access",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    if nonce is not None:
        if not isinstance(nonce,str) or len(nonce)!=43:
            raise OAuthSetupError("Invalid cloud identity challenge.")
        params["nonce"] = nonce
    try:
        server = http.server.ThreadingHTTPServer(("localhost", CALLBACK_PORT), Callback)
    except OSError as error:
        # The redirect URI is registered against this exact port, so it cannot simply move.
        # Retrying is futile, and the generic failure message sends people in circles.
        raise OAuthSetupError(f"Port {CALLBACK_PORT} is already in use on this computer, so "
                              "Civitai cannot send the authorization back. Close whatever "
                              "is using it and try again.") from error
    server.expected_state = state
    server.result_lock = threading.Lock()
    server.result = None  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    try:
        webbrowser.open(f"{AUTH_BASE}/authorize?{urllib.parse.urlencode(params)}", new=1)
        deadline = time.monotonic() + timeout
        while server.result is None and time.monotonic() < deadline: time.sleep(.2)  # type: ignore[attr-defined]
        result = server.result  # type: ignore[attr-defined]
    finally: server.shutdown(); server.server_close()
    if not result: raise RuntimeError("Civitai authorization timed out")
    if result.get("state") != state: raise RuntimeError("OAuth state validation failed")
    if result.get("error"): raise RuntimeError(f"Authorization failed: {result['error']}")
    tokens = _post("token", {"grant_type": "authorization_code", "code": result["code"], "code_verifier": verifier,
        "client_id": active, "redirect_uri": REDIRECT_URI})
    tokens["expires_at"] = _access_expiry(tokens)
    tokens["client_id"] = active
    if not _refresh_token(tokens):
        tokens.pop("refresh_token", None)
    return tokens


_AUTHORIZATION_LOCK=threading.Lock()

def _enrollment_failure(tokens,phase,error):
    from .cloud_identity import EnrollmentError
    from .community import CommunityError
    from .diagnostics import community_failure
    reasons={'unsupported_client','clock_or_expired_challenge','missing_identity_proof'}
    reason=error.reason if isinstance(error,EnrollmentError) and error.reason in reasons else (
        'service_unavailable' if isinstance(error,(OSError,OAuthTemporarilyUnavailable)) or isinstance(error,CommunityError) and error.code=='UNAVAILABLE' else 'fresh_authorization_required')
    tokens['discovery_enrollment']={'state':'temporarily_unavailable' if reason=='service_unavailable' else 'incomplete','reason':reason}
    community_failure(APP_DATA,phase,error)

def login(timeout: int = 300) -> dict:
    with _AUTHORIZATION_LOCK:return _login(timeout)

def _login(timeout: int = 300) -> dict:
    # Cloud outages must not prevent local login or access to Daily Gallery.
    from . import cloud_identity
    pending=None
    try:
        pending=cloud_identity.challenge(client_id())
    except Exception as error:
        failure=error
    tokens=_authorize_tokens(READ_SCOPE | USER_WRITE | COLLECTIONS_READ | COLLECTIONS_WRITE | SOCIAL_WRITE,
        timeout,nonce=pending['nonce'] if pending else None)
    identity=_userinfo(tokens['access_token'])
    identity_id=int(identity.get('id') or identity.get('sub') or 0)
    if identity_id<=0:raise OAuthSetupError('Civitai did not return a verifiable account identity.')
    tokens['identity']={'id':identity_id,'username':identity.get('username') or identity.get('preferred_username')}
    assertion=tokens.pop('id_token',None)
    if not pending:_enrollment_failure(tokens,'challenge',failure)
    # Never persist or forward the token endpoint dictionary. Only its signed ID
    # assertion may enter the exchange; access/refresh credentials stay local.
    if pending:
        try:
            tokens['discovery_session']=cloud_identity.exchange(assertion,pending,identity_id)
        except Exception as error:_enrollment_failure(tokens,'exchange',error)
    with _REFRESH_LOCK:_save_rotated(tokens)
    return tokens['identity']

def reconnect_community(timeout=300):
    """Explicit fresh nonce authorization. Never silently replace another account."""
    from . import cloud_identity
    from .diagnostics import community_failure
    with _AUTHORIZATION_LOCK:
        with _REFRESH_LOCK:before=_load()
        expected=before.get('identity',{}).get('id');active=client_id()
        if not expected or before.get('client_id')!=active:
            raise OAuthSetupError('Sign in to Civitai before reconnecting Community.')
        if active!=BUILTIN_CLIENT_ID:
            raise OAuthSetupError(COMMUNITY_UNSUPPORTED_CLIENT)
        try:pending=cloud_identity.challenge(active)
        except Exception as error:
            with _REFRESH_LOCK:
                current=_load()
                if current.get('identity',{}).get('id')==expected:
                    _enrollment_failure(current,'challenge',error);_save(current)
            raise OAuthTemporarilyUnavailable('Community is temporarily unavailable. Retry when connectivity returns; Daily stays connected.') from None
        tokens=_authorize_tokens(READ_SCOPE|USER_WRITE|COLLECTIONS_READ|COLLECTIONS_WRITE|SOCIAL_WRITE,timeout,nonce=pending['nonce'])
        assertion=tokens.pop('id_token',None)
        identity=_userinfo(tokens['access_token']);member=int(identity.get('id') or identity.get('sub') or 0)
        if member!=expected:
            _revoke(_refresh_token(tokens) or tokens['access_token'],
                    'refresh_token' if _refresh_token(tokens) else 'access_token',active)
            community_failure(APP_DATA,'reconnect',ValueError())
            raise OAuthSetupError('Reconnect using the same Civitai account. Your saved Daily profile was not replaced.')
        tokens['identity']={'id':member,'username':identity.get('username') or identity.get('preferred_username')}
        try:tokens['discovery_session']=cloud_identity.exchange(assertion,pending,member)
        except Exception as error:_enrollment_failure(tokens,'exchange',error)
        with _REFRESH_LOCK:
            current=_load()
            if current.get('identity',{}).get('id')!=expected or current.get('client_id')!=active:
                raise OAuthSetupError('The signed-in account changed. Reconnect again from the current account.')
            # The provider may supersede a grant during authorization. Keep the
            # verified new primary grant even when the cloud exchange failed.
            _save_rotated(tokens)
        if 'discovery_session' not in tokens:
            raise OAuthTemporarilyUnavailable('Community authorization was not completed. Daily remains connected; retry Reconnect Community.')
        return tokens['identity']

def community_authorization(tokens):
    import re
    from .cloud_identity import SESSION
    active=client_id()
    if active and active!=BUILTIN_CLIENT_ID:
        return {'state':'unsupported_client','reason':'unsupported_client','action':'none','communityEnrolled':False}
    session=tokens.get('discovery_session');now=time.time()
    if not isinstance(session,dict) or not isinstance(session.get('session'),str) or not SESSION.fullmatch(session['session']) or type(session.get('expires_at')) is not int or session.get('member_id')!=tokens.get('identity',{}).get('id'):
        detail=tokens.get('discovery_enrollment',{})
        reason=detail.get('reason','fresh_authorization_required') if isinstance(detail,dict) else 'fresh_authorization_required'
        reason=reason if reason in {'unsupported_client','clock_or_expired_challenge','missing_identity_proof','service_unavailable','fresh_authorization_required'} else 'fresh_authorization_required'
        return {'state':'temporarily_unavailable' if reason=='service_unavailable' else 'incomplete','reason':reason,'action':'none' if reason=='unsupported_client' else 'reconnect','communityEnrolled':False}
    renewal=session.get('renewal')
    if renewal is not None and (not isinstance(renewal,dict)
            or not isinstance(renewal.get('credential'),str)
            or not re.fullmatch(r'sdr_[A-Za-z0-9_-]{43}',renewal['credential'])
            or not isinstance(renewal.get('device'),dict)
            or any(type(renewal.get(name)) is not int for name in ('expires_at','absolute_expires_at'))):
        return {'state':'authorization_required','reason':'fresh_authorization_required','action':'reconnect','communityEnrolled':False}
    if session.get('renewal_revoked'):
        return {'state':'authorization_required','reason':'device_revoked','action':'reconnect','communityEnrolled':False}
    if isinstance(renewal,dict) and min(renewal.get('expires_at',0),renewal.get('absolute_expires_at',0))<=now:
        return {'state':'authorization_required','reason':'device_expired','action':'reconnect','communityEnrolled':False}
    if session.get('expires_at',0)>now+30:return {'state':'ready','action':'none','communityEnrolled':True}
    if isinstance(renewal,dict):
        retry=_CLOUD_RETRY.get((session.get('member_id'),renewal.get('credential')),{})
        if retry.get('after',0)>now:
            return {'state':'temporarily_unavailable','reason':'renewal_unavailable','action':'retry','communityEnrolled':True}
        return {'state':'renewable','reason':'silent_renewal','action':'retry','communityEnrolled':True}
    return {'state':'authorization_required','reason':'device_expired','action':'reconnect','communityEnrolled':False}

def note_community_rejection(rejected):
    with _REFRESH_LOCK:
        try:
            current=_load();session=current.get('discovery_session',{})
            if session.get('session')==rejected:
                _save({**current,'discovery_session':{**session,'expires_at':0}})
        except (OSError,RuntimeError):pass


_CLOUD_REFRESH_LOCK=threading.Lock()
_CLOUD_RETRY={}


def get_community_session() -> str:
    """Renew Discovery authorization independently; never clear/refresh Civitai here."""
    from .cloud_identity import SESSION
    from . import cloud_identity
    def load():
        with _REFRESH_LOCK:primary=_load()
        active=client_id();session=primary.get('discovery_session')
        if (primary.get('reauth_required') or not active or primary.get('client_id')!=active
            or not isinstance(session,dict) or not isinstance(session.get('session'),str)
            or not SESSION.fullmatch(session['session']) or type(session.get('expires_at')) is not int
            or type(session.get('member_id')) is not int or session['member_id']!=primary.get('identity',{}).get('id')):
            raise OAuthReauthenticationRequired('Reconnect Community securely; your local Civitai login is preserved.')
        return primary,session
    primary,session=load();now=time.time()
    if session['expires_at']>now+300:return session['session']
    renewal=session.get('renewal')
    if (session.get('renewal_revoked') or not isinstance(renewal,dict)
        or min(renewal.get('expires_at',0),renewal.get('absolute_expires_at',0))<=now):
        if session['expires_at']>now+30:return session['session']
        raise OAuthReauthenticationRequired('Community device authorization needs renewal; your Civitai login is preserved.')
    marker=(session['member_id'],renewal.get('credential'))
    retry=_CLOUD_RETRY.get(marker,{})
    if retry.get('after',0)>now:
        if session['expires_at']>now+30:return session['session']
        raise OAuthTemporarilyUnavailable('Community renewal is temporarily unavailable. Daily Gallery still works.')
    if not _CLOUD_REFRESH_LOCK.acquire(blocking=False):
        if session['expires_at']>now+30:return session['session']
        # Startup registry and gallery can arrive together. Join the one bounded
        # cloud renewal without taking the independent Civitai refresh lock.
        if _CLOUD_REFRESH_LOCK.acquire(timeout=16):
            _CLOUD_REFRESH_LOCK.release()
            _,fresh=load()
            if fresh['expires_at']>time.time()+30:return fresh['session']
        raise OAuthTemporarilyUnavailable('Community renewal is temporarily unavailable. Daily Gallery still works.')
    try:
        primary,session=load()
        if session['expires_at']>time.time()+300:return session['session']
        # Persist the operation ID BEFORE sending. A crash/lost reply can retry
        # the same rotation with a fresh device signature, even after restart.
        session=json.loads(json.dumps(session));renewal=session['renewal']
        renewal.setdefault('pending_request',secrets.token_urlsafe(32))
        with _REFRESH_LOCK:
            current=_load()
            if current.get('identity',{}).get('id')!=session['member_id']:raise OAuthReauthenticationRequired('Community account changed.')
            _save({**current,'discovery_session':session})
        try:
            renewed=cloud_identity.renew(session)
        except Exception as error:
            from .community import CommunityError
            if isinstance(error,CommunityError) and error.code in ('AUTH_EXPIRED','AUTH_REQUIRED'):
                with _REFRESH_LOCK:
                    current=_load();stored=current.get('discovery_session',{})
                    if stored.get('session')==session['session']:_save({**current,'discovery_session':{**stored,'renewal_revoked':True}})
                raise OAuthReauthenticationRequired('Community device authorization was revoked. Local Civitai login is preserved.') from None
            failures=min(5,retry.get('failures',0)+1)
            _CLOUD_RETRY.clear();_CLOUD_RETRY[marker]={'after':time.time()+min(300,20*2**(failures-1)),'failures':failures}
            if session['expires_at']>time.time()+30:return session['session']
            raise OAuthTemporarilyUnavailable('Community renewal is temporarily unavailable. Daily Gallery still works.') from None
        with _REFRESH_LOCK:
            current=_load()
            if (current.get('identity',{}).get('id')!=session['member_id']
                or current.get('discovery_session',{}).get('session')!=session['session']):
                raise OAuthReauthenticationRequired('Community account changed during renewal.')
            _save_rotated({**current,'discovery_session':renewed})
        _CLOUD_RETRY.clear()
        return renewed['session']
    finally:_CLOUD_REFRESH_LOCK.release()


def get_community_access_token() -> str:
    # Compatibility name for older local integrations: it returns ONLY a Discovery
    # session. Existing scope-33 grants are never loaded, refreshed or transmitted.
    return get_community_session()


# Civitai rotates the refresh token: redeeming one invalidates it. The gallery makes
# several requests at once (tags, reaction status, metadata), so without this lock every
# thread that found the same expired token posted the same refresh token, one won, and the
# rest got HTTP 400 — which surfaced as cards stuck on "Could not verify this image".
_REFRESH_LOCK = threading.Lock()


def _expired(tokens: dict, margin: int = 0) -> bool:
    return int(tokens.get('expires_at', 0)) <= time.time() + margin


def _requires_reauthentication(tokens: dict) -> bool:
    return bool(tokens.get('reauth_required') or (_expired(tokens) and not _refresh_token(tokens)
                and not (tokens.get('refresh_unconfirmed') and _REFRESH_LOCK.locked())))


def _refreshed_tokens(active: str, rejected_token: str | None = None) -> dict:
    with _REFRESH_LOCK:
        # No further provider rotation until a prior successful one is durable.
        with _FILE_LOCK:
            pending=_pending_for_profile()
            if pending:
                try:_save(pending['tokens'])
                except (OSError,OAuthSetupError):
                    raise OAuthTemporarilyUnavailable('Secure credential storage is temporarily unavailable. The latest authorization remains in memory.') from None
        # Re-read inside the lock: whoever held it before this thread may already have
        # saved a fresh token, and redeeming the old one again would fail.
        tokens = _load()
        if tokens.get('reauth_required'):raise OAuthReauthenticationRequired('Please sign in to Civitai again.')
        if tokens.get("client_id") != active:
            raise RuntimeError("Stored authorization belongs to a different Civitai application")
        rejected = rejected_token is not None and tokens.get('access_token') == rejected_token
        refresh = _refresh_token(tokens)
        if not rejected and (not _expired(tokens, 120) or
                            (not _expired(tokens) and (rejected_token is not None or not refresh))):
            return tokens
        if not refresh:
            if rejected:
                _save_rotated({**tokens, 'reauth_required': True})
            raise OAuthReauthenticationRequired('Your Civitai session needs a new sign-in.')
        # Civitai cannot safely replay rotations. Commit a copy WITHOUT the old
        # refresh token before sending. A lost reply or a crash cannot resurrect
        # it, even after restarting or returning to an older binary.
        spent = {key: value for key, value in tokens.items() if key != 'refresh_token'}
        spent['refresh_unconfirmed'] = True
        try:
            _save(spent)
        except (OSError, OAuthSetupError):
            raise OAuthTemporarilyUnavailable('Secure credential storage is temporarily unavailable. No refresh was sent.') from None
        try:
            refreshed = _post("token", {"grant_type": "refresh_token", "refresh_token": refresh, "client_id": active})
            expires_at = _access_expiry(refreshed)
        except _OAuthRefreshRetryable:
            _save_rotated(tokens)
            if not rejected and not _expired(tokens):
                return tokens
            raise
        except OAuthReauthenticationRequired:
            spent.pop('refresh_unconfirmed')
            _save_rotated({**spent, 'reauth_required': True})
            raise
        except OAuthTemporarilyUnavailable:
            if rejected:
                _save_rotated({**spent, 'reauth_required': True})
            if not rejected and not _expired(spent):
                return spent
            raise OAuthTemporarilyUnavailable('Civitai did not confirm the refresh. For safety, this refresh token cannot be retried.') from None
        spent.pop('refresh_unconfirmed')
        tokens = {**spent, 'access_token': refreshed['access_token'], 'expires_at': expires_at}
        if 'scope' in refreshed:
            tokens['scope'] = refreshed['scope']
        replacement = _refresh_token(refreshed)
        if replacement and replacement != refresh:
            tokens['refresh_token'] = replacement
        _save_rotated(tokens)
        return tokens


def get_access_token() -> str:
    tokens = _load()
    if tokens.get('reauth_required'):raise OAuthReauthenticationRequired('Please sign in to Civitai again.')
    active = client_id()
    if not active or tokens.get("client_id") != active:
        raise RuntimeError("Stored authorization belongs to a different Civitai application")
    if _expired(tokens) or (_refresh_token(tokens) and _expired(tokens, 120)):
        tokens = _refreshed_tokens(active)
    return tokens["access_token"]


def refresh_access_token(rejected_token: str) -> str:
    """Replace a server-rejected token, sharing one rotation across concurrent reads."""
    active = client_id()
    if not active:
        raise RuntimeError("Civitai is not connected")
    return _refreshed_tokens(active, rejected_token)["access_token"]


def status() -> dict:
    tokens = _load()
    return _status(tokens)


def _status(tokens: dict) -> dict:
    # A stored authorization belongs to one application. If that application is no longer
    # the configured one, the token cannot be used for anything, so reporting a connection
    # would be a lie that only surfaces as failures later.
    active = client_id()
    if not active or tokens.get("client_id") != active:
        raise RuntimeError("Civitai is not connected")
    scope = tokens.get("scope") or 0
    if isinstance(scope, list): scope = scope[0] if scope else 0
    # Follows and reactions are requested at sign-in, so what Civitai granted is the
    # single source of truth. A grant that came back without write access still means
    # no writes, which keeps the app from attempting one it is not allowed to make.
    scope_value = int(scope)
    connected = not _requires_reauthentication(tokens)
    usable = connected
    granted = usable and (scope_value & SOCIAL_WRITE) == SOCIAL_WRITE
    user_write = usable and (scope_value & USER_WRITE) == USER_WRITE
    collections_read = usable and (scope_value & COLLECTIONS_READ) == COLLECTIONS_READ
    collections_write = usable and (scope_value & COLLECTIONS_WRITE) == COLLECTIONS_WRITE
    with _FILE_LOCK:persistence_pending=bool(_pending_for_profile())
    return {"connected": connected, **(tokens.get("identity") or {}), "scope": scope,
            "credentialPersistencePending":persistence_pending,
            "scopeGrantsWrite": granted, "socialWrite": granted,
            "userWrite": user_write,
            "collectionsRead": collections_read, "collectionsWrite": collections_write}


_SESSION_LOCK=threading.Lock()
_SESSION_STATE={'running':False,'attemptedAt':0,'error':None}


def session_status() -> dict:
    """Render protected cached identity immediately; refresh expired grants off-thread."""
    try:
        tokens=_load()
        if tokens.get('client_id')!=client_id():raise RuntimeError('Application changed')
        value=_status(tokens)
    except (OSError, OAuthSetupError):
        return {'connected':False,'cachedSession':False,'needsReauthentication':False,'sessionState':'offline',
                'refreshError':'temporarily_unavailable','socialWrite':False,'userWrite':False,
                'collectionsRead':False,'collectionsWrite':False}
    except Exception:
        return {'connected':False,'cachedSession':False,'needsReauthentication':True,'sessionState':'missing',
                'socialWrite':False,'userWrite':False,'collectionsRead':False,'collectionsWrite':False}
    expired=_expired(tokens)
    near_expiry=_expired(tokens, 120)
    revoked=_requires_reauthentication(tokens)
    with _SESSION_LOCK:
        if near_expiry and _refresh_token(tokens) and not revoked and not _SESSION_STATE['running'] and time.time()-_SESSION_STATE['attemptedAt']>=60:
            _SESSION_STATE.update(running=True,attemptedAt=time.time(),error=None)
            def renew():
                error=None
                try:get_access_token()
                except OAuthReauthenticationRequired:error='reauthentication_required'
                except Exception:error='temporarily_unavailable'
                with _SESSION_LOCK:_SESSION_STATE.update(running=False,error=error)
            threading.Thread(target=renew,daemon=True,name='oauth-refresh').start()
        state=dict(_SESSION_STATE)
    if expired or revoked:
        value.update(socialWrite=False,userWrite=False,collectionsRead=False,collectionsWrite=False)
    community=community_authorization(tokens)
    return {**value,'communityAuthorization':community,'communityEnrolled':community['communityEnrolled'],'cachedSession':True,'needsReauthentication':revoked,
        'sessionState':'reauthentication_required' if revoked else ('refreshing' if state['running'] else
            ('offline' if expired else 'ready')),'refreshError':state['error'] if expired else None}


def _revoke(token: str, hint: str, client: str) -> bool:
    """Ask Civitai to invalidate one token. Best effort: never blocks disconnecting."""
    if not token or not client:
        return False
    body = urllib.parse.urlencode({"token": token, "token_type_hint": hint,
                                   "client_id": client}).encode()
    request = urllib.request.Request(f"{AUTH_BASE}/revoke", data=body, method="POST",
        headers={**HEADERS, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status < 300
    except Exception:  # noqa: BLE001
        return False


def disconnect() -> None:
    # Lock order: refresh -> file. Never acquire refresh while holding file.
    with _REFRESH_LOCK:_disconnect_locked()

def _disconnect_locked() -> None:
    """Revoke the authorization at Civitai, then delete it locally.

    Deleting the local token only makes this installation forget the grant; the
    authorization stays live on the user's Civitai account until it is revoked. Disconnect
    should mean disconnected, so the revocation is attempted first — but a failure must not
    strand the user with a token they cannot remove, so the local file goes either way.
    """
    client = client_id()
    try:
        tokens = _load()
    except RuntimeError:
        tokens = {}
    if tokens.get("client_id") == client:
        # Best-effort cloud session revocation uses only the Discovery credential.
        # Failure never prevents local sign-out; the server also enforces expiry.
        try:
            from .cloud_identity import ENDPOINT, SESSION
            session=tokens.get('discovery_session',{}).get('session','')
            if isinstance(session,str) and SESSION.fullmatch(session):
                from .community import bounded_json
                bounded_json(ENDPOINT,session,{'apiVersion':1,'operation':'identityLogout'})
        except Exception:
            pass
        # The refresh token is the durable grant; revoking it takes the access token with
        # it on a compliant server, but both are sent because that is not guaranteed.
        _revoke(tokens.get("refresh_token") or "", "refresh_token", client)
        _revoke(tokens.get("access_token") or "", "access_token", client)
        restricted=tokens.get('community_identity',{})
        if isinstance(restricted,dict) and restricted.get('client_id')==client:
            _revoke(restricted.get('refresh_token') or '', 'refresh_token', client)
            _revoke(restricted.get('access_token') or '', 'access_token', client)
    with _FILE_LOCK:
        global _ROTATED_PENDING
        if _pending_for_profile():_ROTATED_PENDING=None
        if _uses_dpapi():
            for path in {TOKEN_PATH, LEGACY_TOKEN_PATH}:path.unlink(missing_ok=True)
        elif _uses_secret_service():_delete_linux()
        else:raise _unsupported_storage()
