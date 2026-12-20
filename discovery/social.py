"""Authenticated Civitai social actions; OAuth tokens never leave this process."""

from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request


from .flatjson import unwrap_result
from .oauth import get_access_token, refresh_access_token, status
from .retry import retry_after_seconds
from .diagnostics import redact_sensitive


BASE_URL = "https://civitai.red"
SOCIAL_WRITE = 1 << 19
REACTION_NAMES = ("Like", "Heart", "Laugh", "Cry")


class CivitaiHTTPError(RuntimeError):
    """Carries the HTTP status so callers can back off on 429 without parsing text."""

    def __init__(self, status: int, message: str, retry_after: str | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class SocialClient:
    def __init__(self, lane: object | None = None):
        # Civitai's accepted tRPC batch size has changed over time. Learn the current
        # ceiling from a rejected request so long sweeps do not repeat the same failure
        # for every chunk, while retaining the historical 100-item client-side cap.
        self._batch_limits: dict[str, int] = {}
        # Background jobs pass the shared RequestLane so their traffic is paced against
        # everything else reaching Civitai. Left unset for anything a reader is waiting
        # on, which must not queue behind a collection's rate-limit backoff.
        self.lane = lane

    def public_model_version(self, model_version_id: int) -> dict:
        for attempt in range(3):
            try:
                return self._public_model_version_once(model_version_id)
            except CivitaiHTTPError as error:
                if error.status not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise
                delay = retry_after_seconds(error.retry_after)
                delay = delay if delay is not None else 2 ** attempt
                if delay > 30:
                    raise
            except (TimeoutError, urllib.error.URLError):
                if attempt == 2:
                    raise
                delay = 2 ** attempt
            time.sleep(delay + random.uniform(0, .5))

    def _public_model_version_once(self, model_version_id: int) -> dict:
        """Resolve a public model-version id without sending the OAuth token."""
        request = urllib.request.Request(
            f"{BASE_URL}/api/v1/model-versions/{int(model_version_id)}",
            headers={"Accept": "application/json",
                     "User-Agent": "CivitaiArtistDiscovery/1.0 (local artist discovery app)"},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                value = json.loads(response.read())
        except urllib.error.HTTPError as error:
            detail = redact_sensitive(error.read(4096).decode("utf-8", "replace"))[:600]
            raise CivitaiHTTPError(
                error.code, f"Civitai returned HTTP {error.code}: {detail}",
                (error.headers or {}).get("Retry-After")) from error
        if not isinstance(value, dict):
            raise RuntimeError("Civitai returned an unexpected model-version response")
        return value

    def _request(self, request: urllib.request.Request) -> object:
        token = get_access_token()
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", "CivitaiArtistDiscovery/1.0 (local Windows artist discovery app; user-requested reads)")
        if self.lane is None:
            return self._send_authenticated(request, token)
        with self.lane.lock:
            self.lane.wait()
            self.lane.last_request = time.monotonic()
            started = time.monotonic()
            try:
                value = self._send_authenticated(request, token)
            except CivitaiHTTPError as error:
                # Feed the shared pacer so a limit hit here also slows the collection
                # engine, instead of each subsystem having to rediscover it alone.
                if error.status == 429:
                    self.lane.pacer.failure("rate_limited")
                elif error.status >= 500:
                    self.lane.pacer.failure("service_retry")
                raise
            except (TimeoutError, urllib.error.URLError):
                self.lane.pacer.failure("network_retry")
                raise
            self.lane.pacer.success(time.monotonic() - started)
            return value

    def _send_authenticated(self, request: urllib.request.Request, token: str) -> object:
        read = request.get_method() == 'GET'
        # Background callers own their larger, cancellable budget. Never replay writes.
        attempts = (3 if self.lane is None else 2) if read else 1
        refreshed = False
        for attempt in range(attempts):
            try:
                return self._send(request)
            except CivitaiHTTPError as error:
                if read and error.status == 401 and not refreshed and attempt + 1 < attempts:
                    request.add_unredirected_header('Authorization', f'Bearer {refresh_access_token(token)}')
                    refreshed = True
                    continue
                if not read or self.lane is not None or error.status not in (429, 500, 502, 503, 504) or attempt + 1 == attempts:
                    raise
                delay = retry_after_seconds(error.retry_after)
                delay = delay if delay is not None else 2 ** attempt
                # Long server pauses belong to background scheduling or a later user retry.
                if delay > 30:
                    raise
            except (TimeoutError, urllib.error.URLError):
                if not read or self.lane is not None or attempt + 1 == attempts:
                    raise
                delay = 2 ** attempt
            time.sleep(delay + random.uniform(0, .5))

    @staticmethod
    def _send(request: urllib.request.Request) -> object:
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            single = getattr(request, '_optional_image', False)
            procedure = 'image.get' if single else getattr(request, '_optional_missing_batch', None)
            if error.code == 404 and procedure:
                # tRPC may return HTTP 404 for optional batches containing missing
                # rows. Keep valid successes, but accept only endpoint-specific
                # NOT_FOUND errors, never a proxy/plain 404.
                raw = error.read(1024 * 1024 + 1)
                error.close()
                try:
                    value = json.loads(raw) if len(raw) <= 1024 * 1024 else None
                    def missing(item):
                        data = item.get('error', {}).get('json', {}).get('data', {})
                        return (data.get('httpStatus') == 404 and data.get('code') == 'NOT_FOUND'
                                and data.get('path', 'image.get' if procedure == 'image.get' else None) == procedure)
                    if single:
                        if missing(value) and 'result' not in value:
                            return None
                    elif (isinstance(value, list) and value and any(missing(item) for item in value)
                        and all(isinstance(item, dict) and
                                (missing(item) or ('result' in item and 'error' not in item)) for item in value)):
                        return value
                except (ValueError, AttributeError, TypeError):
                    pass
                raise CivitaiHTTPError(404, 'Civitai returned an invalid missing-artwork response') from error
            detail = redact_sensitive(error.read(4096).decode("utf-8", "replace"))[:600]
            error.close()
            raise CivitaiHTTPError(
                error.code, f"Civitai returned HTTP {error.code}: {detail}",
                (error.headers or {}).get("Retry-After")) from error

    def optional_image(self, image_id: int) -> object:
        return self.query('image.get', {'id': image_id}, optional_image=True)

    def query(self, procedure: str, payload: dict, *, optional_image=False) -> object:
        encoded = urllib.parse.quote(json.dumps({"json": payload}, separators=(",", ":")))
        request = urllib.request.Request(f"{BASE_URL}/api/trpc/{procedure}?input={encoded}")
        if optional_image:
            request._optional_image = True
        response = self._request(request)
        if optional_image and response is None:
            return None
        if "error" in response:
            raise RuntimeError(response["error"].get("json", {}).get("message", "Civitai query failed"))
        return unwrap_result(response["result"])

    @staticmethod
    def _batch_size_error(error: CivitaiHTTPError) -> bool:
        message = str(error).casefold()
        return error.status in (400, 413, 414) and "batch" in message and (
            "maximum size" in message or "too large" in message)

    def _batch_request(self, procedure: str, payloads: list[dict],
                       optional: bool) -> list[object | None]:
        procedures = ",".join(procedure for _ in payloads)
        inputs = {str(index): {"json": payload} for index, payload in enumerate(payloads)}
        encoded = urllib.parse.quote(json.dumps(inputs, separators=(",", ":")))
        request = urllib.request.Request(f"{BASE_URL}/api/trpc/{procedures}?batch=1&input={encoded}")
        request._optional_missing_batch = procedure if optional and procedure in ('image.get', 'tag.getVotableTags') else None
        response = self._request(request)
        if not isinstance(response, list) or len(response) != len(payloads):
            raise RuntimeError("Civitai returned an incomplete query batch")
        for item in response:
            if not isinstance(item, dict):
                raise RuntimeError('Civitai returned a malformed query result')
            if 'error' in item:
                detail = item['error'].get('json', {})
                data = detail.get('data') or {}
                code = data.get('httpStatus')
                missing = code == 404 or data.get('code') == 'NOT_FOUND'
                if procedure == 'tag.getVotableTags':
                    missing = (code == 404 and data.get('code') in (None,'NOT_FOUND')
                               and data.get('path') in (None,procedure))
                if missing:
                    continue
                raise CivitaiHTTPError(int(code or 502), detail.get('message') or 'Civitai query failed')
        if optional:
            values = [None if "error" in item else unwrap_result(item["result"]) for item in response]
            if procedure == 'tag.getVotableTags' and any('error' not in item and not isinstance(value,list)
                                                       for item,value in zip(response,values)):
                raise RuntimeError('Civitai returned an invalid tag result')
            return values
        results = []
        for item in response:
            if not isinstance(item, dict) or "error" in item:
                message = item.get("error", {}).get("json", {}).get("message") if isinstance(item, dict) else None
                raise RuntimeError(message or "Civitai batch query failed")
            results.append(unwrap_result(item["result"]))
        return results

    def _adaptive_batch(self, procedure: str, payloads: list[dict],
                        optional: bool) -> list[object | None]:
        if not payloads:
            return []
        limit = self._batch_limits.get(procedure, 100)
        if len(payloads) > limit:
            results: list[object | None] = []
            for start in range(0, len(payloads), limit):
                results.extend(self._adaptive_batch(
                    procedure, payloads[start:start + limit], optional))
            return results
        try:
            return self._batch_request(procedure, payloads, optional)
        except CivitaiHTTPError as error:
            if len(payloads) <= 1 or not self._batch_size_error(error):
                raise
            smaller = max(1, len(payloads) // 2)
            self._batch_limits[procedure] = min(limit, smaller)
            return self._adaptive_batch(procedure, payloads, optional)

    def batch_query(self, procedure: str, payloads: list[dict]) -> list[object]:
        if len(payloads) > 100:
            raise ValueError("Civitai query batches are limited to 100 items")
        return list(self._adaptive_batch(procedure, payloads, False))

    def batch_query_optional(self, procedure: str, payloads: list[dict]) -> list[object | None]:
        """Run a read batch while preserving successful rows if one item is unavailable."""
        if len(payloads) > 100:
            raise ValueError("Civitai query batches are limited to 100 items")
        return self._adaptive_batch(procedure, payloads, True)

    def mutate(self, procedure: str, payload: dict) -> object:
        body = json.dumps({"json": payload}, separators=(",", ":")).encode()
        request = urllib.request.Request(
            f"{BASE_URL}/api/trpc/{procedure}", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        response = self._request(request)
        if "error" in response:
            raise RuntimeError(response["error"].get("json", {}).get("message", "Civitai mutation failed"))
        return unwrap_result(response["result"])

    def writable_image_collections(self, user_id: int | None = None) -> list[dict]:
        value = self.query("collection.getAllUser", {
            "permissions": ["ADD", "ADD_REVIEW"], "type": "Image",
            "includeActiveContests": False,
        })
        if not isinstance(value, list):
            raise RuntimeError("Civitai returned an unexpected collections response")
        return [{"id": int(row["id"]), "name": str(row.get("name") or "Untitled collection"),
                 "userId": row.get("userId"), "read": row.get("read")}
                for row in value if isinstance(row, dict) and row.get("id") and
                (user_id is None or int(row.get("userId") or -1) == int(user_id))]

    def add_image_to_collection(self, image_id: int, collection: dict) -> object:
        selected = {"collectionId": int(collection["id"])}
        if collection.get("userId") is not None:
            selected["userId"] = int(collection["userId"])
        if collection.get("read"):
            selected["read"] = collection["read"]
        return self.mutate("collection.saveItem", {
            "type": "Image", "imageId": int(image_id), "collections": [selected],
            "removeFromCollectionIds": [],
        })

    def hide_user(self, user_id: int, username: str | None = None) -> object:
        """Add one creator to the connected account's Civitai Content Controls."""
        data = {"id": int(user_id), "username": username or None}
        return self.mutate("hiddenPreferences.toggleHidden", {
            "kind": "user", "data": [data], "hidden": True,
        })

    def images_page(self, *, cursor: object = None, limit: int = 100,
                    reactions: list[str] | None = None, with_tags: bool = True,
                    tags: list[int] | None = None, period: str = "AllTime") -> dict:
        """One page of `image.getInfinite`.

        Passing `reactions` without a username asks Civitai for images the *connected
        account reacted to*, which is what the profile page's My Reactions tab shows.
        Supplying a username instead would filter by uploader and is not what we want.
        """
        payload: dict = {"limit": max(1, min(200, limit)), "period": period, "sort": "Newest"}
        if reactions:
            payload["reactions"] = list(reactions)
        if tags:
            # Tag ids, never names: Civitai rejects names, and an id from a different
            # namespace silently returns unrelated images.
            payload["tags"] = [int(value) for value in tags]
        if with_tags:
            payload["include"] = ["tags"]
        if cursor is not None:
            payload["cursor"] = cursor
        page = self.query("image.getInfinite", payload)
        if not isinstance(page, dict):
            raise RuntimeError("Civitai returned an unexpected image page")
        return {"items": page.get("items") or [], "nextCursor": page.get("nextCursor")}

    def creator_images_page(self, username: str, cursor: object = None,
                            limit: int = 100) -> dict:
        """One newest-first page of a creator's public images, including tags."""
        clean = str(username or "").strip()
        if not clean:
            raise ValueError("Provide a creator username")
        payload = {"limit": max(1, min(200, int(limit))), "period": "AllTime",
                   "sort": "Newest", "username": clean, "include": ["tags"]}
        if cursor is not None:
            payload["cursor"] = cursor
        page = self.query("image.getInfinite", payload)
        if not isinstance(page, dict):
            raise RuntimeError("Civitai returned an unexpected creator image page")
        return {"items": page.get("items") or [], "nextCursor": page.get("nextCursor")}


def auth_status() -> dict:
    value = status()
    raw_scope = value.get("scope") or 0
    if isinstance(raw_scope, list):
        raw_scope = raw_scope[0] if raw_scope else 0
    try:
        scope = int(raw_scope)
    except (TypeError, ValueError):
        scope = 0
    # Follows and reactions are part of signing in, so Civitai's grant is the only
    # gate. If it withheld write access, the app must not attempt one.
    granted = (scope & SOCIAL_WRITE) == SOCIAL_WRITE
    return {**value, "scopeGrantsWrite": granted, "socialWrite": granted}


def reaction_names(image: object) -> set[str]:
    if not isinstance(image, dict):
        return set()
    result = set()
    for value in image.get("reactions") or []:
        name = value.get("reaction") if isinstance(value, dict) else value
        if name in {"Like", "Heart", "Laugh", "Cry"}:
            result.add(name)
    return result


def following_ids(value: object) -> set[int]:
    if isinstance(value, dict):
        value = value.get("items") or value.get("users") or value.get("following") or []
    result = set()
    for item in value if isinstance(value, list) else []:
        raw = item.get("id") if isinstance(item, dict) else item
        try:
            result.add(int(raw))
        except (TypeError, ValueError):
            pass
    return result
