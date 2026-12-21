"""User-activated homepage navigation must not open a cross-site API path."""
import pytest

from test_control_api_readonly import _call, _envelope, _session, install, plane  # noqa: F401

NAVIGATION = {'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'document', 'Sec-Fetch-User': '?1'}


@pytest.mark.parametrize('site', ['same-site', 'cross-site'])
def test_user_navigation_opens_only_the_html_entry(plane, site):
    status, headers, body = _call(plane, 'GET', '/', {**NAVIGATION, 'Sec-Fetch-Site': site})
    assert status == 200 and headers['content-type'].startswith('text/html')
    assert plane._nonce.encode() in body
    assert headers['x-frame-options'] == 'DENY'
    assert "frame-ancestors 'none'" in headers['content-security-policy']
    assert headers['cross-origin-opener-policy'] == 'same-origin'
    assert 'set-cookie' not in headers and not any(k.startswith('access-control-') for k in headers)
    # Opening HTML alone does not establish an authenticated API session.
    assert _call(plane, 'GET', '/api/v1/runtime', {'Sec-Fetch-Site': 'same-origin'})[0] == 401


@pytest.mark.parametrize(('field', 'value'), [
    ('Sec-Fetch-Mode', None), ('Sec-Fetch-Mode', 'cors'), ('Sec-Fetch-Mode', 'no-cors'),
    ('Sec-Fetch-Dest', None), ('Sec-Fetch-Dest', 'iframe'), ('Sec-Fetch-Dest', 'frame'),
    ('Sec-Fetch-Dest', 'embed'), ('Sec-Fetch-User', None), ('Sec-Fetch-User', '?0'),
    ('Sec-Fetch-Site', 'unexpected'),
])
def test_subresources_frames_and_non_user_navigation_still_fail(plane, field, value):
    sent = {**NAVIGATION, 'Sec-Fetch-Site': 'cross-site'}
    if value is None:
        sent.pop(field)
    else:
        sent[field] = value
    status, _, body = _call(plane, 'GET', '/', sent)
    assert status == 403 and _envelope(body)['errors'][0]['details']['reason'] == 'cross_site_request'
    assert plane._nonce.encode() not in body


@pytest.mark.parametrize('site', ['same-site', 'cross-site'])
@pytest.mark.parametrize(('method', 'path'), [
    ('GET', '/api/v1/bootstrap'), ('GET', '/api/v1/connection'), ('GET', '/api/v1/runtime'),
    ('GET', '/app.mjs'), ('GET', '/styles.css'), ('POST', '/api/v1/session'), ('POST', '/'), ('HEAD', '/'),
])
def test_navigation_headers_cannot_open_api_assets_or_writes(plane, site, method, path):
    sent = {**_session(plane), **NAVIGATION, 'Sec-Fetch-Site': site,
            'Origin': f'http://127.0.0.1:{plane.port}', 'X-TianCheng-UI-Nonce': plane._nonce}
    status, headers, body = _call(plane, method, path, sent)
    assert status == 403
    if method != 'HEAD':
        assert _envelope(body)['errors'][0]['details']['reason'] == 'cross_site_request'
    assert plane._nonce.encode() not in body and 'set-cookie' not in headers
    assert not any(k.startswith('access-control-') for k in headers)


@pytest.mark.parametrize(('extra', 'reason'), [
    ({'Host': 'evil.example:80'}, 'host_not_allowed'),
    ({'Origin': 'https://evil.example'}, 'origin_not_allowed'),
])
def test_navigation_does_not_bypass_host_or_explicit_origin(plane, extra, reason):
    status, _, body = _call(plane, 'GET', '/', {**NAVIGATION, 'Sec-Fetch-Site': 'cross-site', **extra})
    assert status == 403 and _envelope(body)['errors'][0]['details']['reason'] == reason
    assert plane._nonce.encode() not in body
