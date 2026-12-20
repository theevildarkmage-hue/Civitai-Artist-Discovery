"""The app must never occupy the port Civitai redirects sign-in to.

The redirect URI is registered against one fixed port. If the app server binds it, the
callback listener cannot, and Civitai's redirect lands on the app — which answers 404
and strands the user mid-login with no way to tell what went wrong.
"""

import test_safety  # Fail closed before any test network request.

from contextlib import ExitStack
from pathlib import Path
import socket
import sys
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from discovery.oauth import CALLBACK_PORT, REDIRECT_URI
import server

# The redirect URI and the reserved port must agree; a drift between them would make
# this test pass while sign-in still broke.
assert f":{CALLBACK_PORT}/" in REDIRECT_URI, (CALLBACK_PORT, REDIRECT_URI)


def bound_port(request_reserved: bool) -> tuple[int, int]:
    # Exercise main's actual binds without touching an installed app or another
    # checkout running a callback listener. The real URI/port contract is tested above.
    with socket.socket() as callback, socket.socket() as ordinary:
        callback.bind(('127.0.0.1', 0))
        ordinary.bind(('127.0.0.1', 0))
        reserved_port = callback.getsockname()[1]
        requested = reserved_port if request_reserved else ordinary.getsockname()[1]
    with ExitStack() as context:
        for mock in (patch.object(server, 'CALLBACK_PORT', reserved_port),
                     patch.object(sys, 'argv', ['server.py', '--port', str(requested), '--no-browser']),
                     patch.object(server, 'claim_single_instance', return_value=True),
                     patch.object(server.ThreadingHTTPServer, 'serve_forever'),
                     patch.object(server.UPDATES, 'schedule_success_cleanup')):
            context.enter_context(mock)
        publish = context.enter_context(patch.object(server, 'save_instance_url', wraps=server.save_instance_url))
        server.main()
        publish.assert_called_once()
        return requested, urlsplit(publish.call_args.args[0]).port


# Asking for the reserved port explicitly must not get it.
requested, reserved = bound_port(True)
assert reserved != requested, reserved

# An ordinary request is still honoured exactly, so the guard is not blanket-rerolling.
requested, ordinary = bound_port(False)
assert ordinary == requested, ordinary

print({"reservedPortRefused": True, "fellBackTo": reserved,
       "ordinaryPortHonoured": ordinary, "redirectMatchesReservedPort": True})
