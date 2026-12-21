"""Presence-only secret lookup, source priority and failure/absence distinctions."""
from contextlib import nullcontext
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from tiancheng_mcp.control_api import connection_secrets as secrets, schemas
from test_control_api_readonly import _call, _envelope, _session, install, plane  # noqa: F401

SENTINEL = 'c2_5_private_sentinel_never_send_this_value_36ce65'


@pytest.fixture(autouse=True)
def no_real_user_key(monkeypatch):
    monkeypatch.setattr(secrets, '_user_configured', lambda: False)


def read(env=None, file=None, platform='windows'):
    result = secrets.secret_status(platform=platform, environ=env or {}, env_file=str(file) if file else None)
    if result is not None:
        assert schemas.validate('SecretStatus', result) == []
        assert result['length'] is result['value'] is None
        assert SENTINEL not in json.dumps(result)
    return result


def test_process_value_stops_before_registry_or_file(monkeypatch):
    monkeypatch.setattr(secrets, '_user_configured', lambda: pytest.fail('registry should not be read'))
    monkeypatch.setattr(secrets, '_file_configured', lambda p: pytest.fail('file should not be read'))
    result = read({'CONTROL_PLANE_API_KEY': SENTINEL})
    assert result['configured'] and result['source'] == 'environment' and result['updated_at'] is None


@pytest.mark.parametrize('user', [True, None])
def test_registry_presence_or_unknown_stops_before_file(monkeypatch, tmp_path, user):
    monkeypatch.setattr(secrets, '_user_configured', lambda: user)
    monkeypatch.setattr(secrets, '_file_configured', lambda p: pytest.fail('file should not be read'))
    result = read(file=tmp_path / '.env')
    assert (result is None) == (user is None)
    if result:
        assert result['configured'] and result['source'] == 'environment'


@pytest.mark.parametrize('contents', [
    SENTINEL, "'" + SENTINEL + "'", '"' + SENTINEL + '"',
])
def test_file_matches_tc_quoting_and_reports_only_mtime(tmp_path, contents):
    file = tmp_path / '.env'
    file.write_text('\ufeff# ignored\ncontrol_plane_api_key = ' + contents + '\n', encoding='utf-8')
    result = read({'CONTROL_PLANE_API_KEY': ' \t\r\n'}, file)
    assert result['configured'] and result['source'] == 'secret_store'
    assert result['updated_at'] == secrets.utc_timestamp(file.stat().st_mtime)


@pytest.mark.parametrize('contents', ['', '# only comment\n', 'OTHER=value\n',
    'CONTROL_PLANE_API_KEY= \n', 'CONTROL_PLANE_API_KEY="   "\n'])
def test_all_sources_absent_is_false(tmp_path, contents):
    file = tmp_path / '.env'
    file.write_text(contents, encoding='utf-8')
    result = read({'CONTROL_PLANE_API_KEY': '\t'}, file)
    assert result == {'secret_kind': 'tunnel_runtime_secret', 'configured': False, 'length': None,
                      'source': None, 'updated_at': None, 'value': None}


def test_missing_file_is_absent_and_blank_assignments_do_not_shadow_later_values(tmp_path):
    file = tmp_path / '.env'
    assert read(file=file)['configured'] is False
    file.write_text('CONTROL_PLANE_API_KEY=" "\nCONTROL_PLANE_API_KEY=' + SENTINEL, encoding='utf-8')
    assert read(file=file)['configured'] is True


@pytest.mark.parametrize('kind', ['unreadable', 'encoding', 'oversize', 'directory'])
def test_unreadable_file_is_unknown(tmp_path, monkeypatch, capsys, kind):
    file = tmp_path / '.env'
    if kind == 'unreadable':
        def denied(*args, **kwargs):
            raise PermissionError(SENTINEL)
        monkeypatch.setattr(Path, 'open', denied)
    elif kind == 'encoding':
        file.write_bytes(b'\xff\xfe' + SENTINEL.encode())
    elif kind == 'oversize':
        file.write_bytes(b'#' * (secrets.SECRET_FILE_MAX_BYTES + 1))
    else:
        file.mkdir()
    assert read(file=file) is None
    assert SENTINEL not in str(capsys.readouterr())


def test_bad_or_unreadable_process_source_is_unknown(monkeypatch):
    monkeypatch.setattr(secrets, '_user_configured', lambda: pytest.fail('must stop before registry'))
    assert read({'CONTROL_PLANE_API_KEY': 123}) is None
    class Denied(dict):
        def get(self, *args):
            raise PermissionError(SENTINEL)
    assert secrets.secret_status(platform='windows', environ=Denied(), env_file=None) is None


def test_linux_never_reads_windows_sources(monkeypatch):
    monkeypatch.setattr(secrets, '_user_configured', lambda: pytest.fail('Linux cannot read HKCU'))
    assert read({'CONTROL_PLANE_API_KEY': SENTINEL}, platform='linux') is None


# Test the real registry reader against an in-memory winreg substitute, never HKCU.
REGISTRY_READER = secrets._user_configured


def registry(monkeypatch, value='', kind=1, error=None, expanded=''):
    def query(key, name):
        assert name == 'CONTROL_PLANE_API_KEY'
        if error:
            raise error(SENTINEL)
        return value, kind
    def open_key(hive, name, reserved, access):
        assert (hive, name, reserved, access) == ('HKCU', 'Environment', 0, 1)
        return nullcontext('key')
    fake = SimpleNamespace(HKEY_CURRENT_USER='HKCU', KEY_QUERY_VALUE=1, REG_SZ=1, REG_EXPAND_SZ=2,
                           OpenKey=open_key, QueryValueEx=query, ExpandEnvironmentStrings=lambda v: expanded)
    monkeypatch.setitem(sys.modules, 'winreg', fake)
    return REGISTRY_READER()


@pytest.mark.parametrize(('value', 'kind', 'expanded', 'expected'), [
    (SENTINEL, 1, '', True), (' \t', 1, '', False),
    ('%C2_KEY%', 2, SENTINEL, True), ('%C2_KEY%', 2, '  ', False),
    (SENTINEL, 3, '', None), (123, 1, '', None),
])
def test_registry_types_and_expansion(monkeypatch, value, kind, expanded, expected):
    assert registry(monkeypatch, value, kind, expanded=expanded) is expected


@pytest.mark.parametrize(('error', 'expected'), [(FileNotFoundError, False), (PermissionError, None),
                                                (OSError, None), (ValueError, None)])
def test_registry_failure_is_not_absence(monkeypatch, capsys, error, expected):
    assert registry(monkeypatch, error=error) is expected
    assert SENTINEL not in str(capsys.readouterr())


@pytest.mark.parametrize('source', ['process', 'user', 'file', 'unknown', 'absent', 'linux'])
def test_endpoint_never_returns_a_value_and_omits_unknown(plane, install, monkeypatch, capsys, source):
    if source == 'process':
        plane.read_model.environ = {'CONTROL_PLANE_API_KEY': SENTINEL}
    elif source == 'user':
        monkeypatch.setattr(secrets, '_user_configured', lambda: True)
    elif source == 'file':
        (install['root'] / '.env').write_text('CONTROL_PLANE_API_KEY=' + SENTINEL, encoding='utf-8')
    elif source == 'unknown':
        monkeypatch.setattr(secrets, '_user_configured', lambda: None)
    elif source == 'linux':
        plane.read_model.platform = 'linux'
    status, _, raw = _call(plane, 'GET', '/api/v1/connection', _session(plane))
    assert status == 200 and SENTINEL.encode() not in raw
    doc = _envelope(raw, 'Connection')
    unknown = source in ('unknown', 'linux')
    assert bool(doc['data']['secrets']) != unknown
    assert ('SECRET_STATUS_UNKNOWN' in {w['code'] for w in doc['warnings']}) == unknown
    if not unknown:
        secret = doc['data']['secrets'][0]
        assert secret['configured'] == (source != 'absent')
        assert secret['value'] is secret['length'] is None
    assert SENTINEL not in str(capsys.readouterr())
