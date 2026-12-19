"""Community metadata uses individual requests and resumes from SQLite."""
import test_safety
import io
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from discovery.history import HistoryArchive
from discovery.social import CivitaiHTTPError, SocialClient

calls = []


def lookup(request):
    url = urlsplit(request.full_url)
    assert url.path == '/api/trpc/image.get'
    params = parse_qs(url.query)
    assert set(params) == {'input'}
    image = json.loads(params['input'][0])['json']['id']
    calls.append(image)
    if image == 3 and calls.count(3) == 1:
        raise CivitaiHTTPError(429, 'limited')
    if image in (4, 7):
        data = dict(httpStatus=404, code='NOT_FOUND', path='image.get')
        body = json.dumps({'error': {'json': {'data': data}}}).encode() if image == 4 else b'proxy'
        error = HTTPError(request.full_url, 404, 'missing', {}, io.BytesIO(body))
        with patch('urllib.request.urlopen', side_effect=error):
            return SocialClient._send(request)
    raw = dict(id=image, postId=image, user=dict(id=42, username='Artist'),
               createdAt='2026-10-25T10:00:00Z', type='image', nsfwLevel=1,
               url=f'https://image.civitai.com/a/b/width=768/{image}.jpeg', stats={})
    return {'result': {'data': {'json': raw}}}


with tempfile.TemporaryDirectory() as root:
    history = HistoryArchive(Path(root))
    client = SocialClient()
    ids = [1, 2, 3, 4, 5, 6]
    with patch.object(client, '_request', side_effect=lookup):
        try:
            history.gallery_images(ids, client)
        except CivitaiHTTPError as error:
            assert error.status == 429
        else:
            raise AssertionError('429 was swallowed')
        assert calls == [1, 2, 3]
        assert [row['id'] for row in history.gallery_images(ids, client)] == [1, 2, 3, 5, 6]
        assert calls == [1, 2, 3, 3, 4, 5, 6]
        try:
            client.optional_image(7)
        except CivitaiHTTPError as error:
            assert error.status == 404
        else:
            raise AssertionError('proxy error treated as missing image')
print('Individual lookups, cache recovery and missing-image handling passed')
