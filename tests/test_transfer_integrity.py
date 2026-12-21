import hashlib
import io
import json
import pytest
from tiancheng_mcp import attachment_io, service as service_module
from tiancheng_mcp.media_config import MediaSettings
from tiancheng_mcp.attachment_io import DownloadError, DownloadLimits
from test_attachment_io import Response, HOSTS, URL, transport
from test_attachment_service import enabled, FILE


def test_default_host_is_exact_and_off_and_explicit_hosts_preserved():
    settings = MediaSettings.parse()
    assert settings.attachment_mode == 'off'
    assert settings.attachment_hosts == ('files.oaiusercontent.com',)
    assert MediaSettings.parse({'attachments':{'mode':'direct'}}).attachment_hosts == settings.attachment_hosts
    custom = MediaSettings.parse({'attachments':{'hosts':['files.example.com']}})
    assert custom.attachment_hosts == ('files.example.com',)
    assert MediaSettings.parse({'attachments':{'hosts':[]}}).attachment_hosts == ()
    with pytest.raises(ValueError): MediaSettings.parse({'attachments':{'mode':'direct','hosts':[]}})


@pytest.mark.parametrize('headers', [
    [('Content-Length','10'),('Content-Length','10')],
    [('Content-Length','10'),('Transfer-Encoding','chunked')],
    [('Transfer-Encoding','gzip')], [('Content-Length','1'*200)],
    [('Content-Length','１２')], [('Transfer-Encoding','chunked'),('Transfer-Encoding','chunked')]])
def test_ambiguous_framing_rejected_and_response_closed(monkeypatch, headers):
    response = Response()
    for k,v in headers: response.headers[k] = v
    _,_,closed=transport(monkeypatch,[response])
    with pytest.raises(DownloadError):
        attachment_io.stream_attachment(URL,HOSTS,io.BytesIO(),DownloadLimits())
    assert response.stream.closed and closed


@pytest.mark.parametrize('values', [{'seconds':True}, {'seconds':float('nan')},
    {'source_bytes':0}, {'source_bytes':1.5}, {'redirects':True}, {'redirects':11}])
def test_invalid_download_budgets(values):
    with pytest.raises(ValueError): DownloadLimits(**values)


def test_import_integrity_checked_before_exclusive_commit(workspace,tmp_path,monkeypatch):
    raw=b'\x00binary-source\xff'
    monkeypatch.setattr(service_module,'download_attachment',lambda *a,**k:raw)
    instance=enabled(workspace,tmp_path)
    try:
        for kwargs in ({'expected_size_bytes':1}, {'expected_sha256':'0'*64}):
            with pytest.raises(ValueError,match='expected'):
                instance.import_attachment(FILE,'wrong.bin',**kwargs)
            assert not (workspace/'wrong.bin').exists()
        result=instance.import_attachment(FILE,'verified.bin', expected_size_bytes=len(raw),
            expected_sha256=hashlib.sha256(raw).hexdigest().upper())
        assert result['integrity']=={'size_verified':True,'sha256_verified':True}
        assert (workspace/'verified.bin').read_bytes()==raw
        exported=instance.artifacts.export(lambda:workspace/'verified.bin')
        assert instance.artifacts.read(exported['artifact_id'])==raw
        assert 'signature' not in json.dumps(result)
    finally:instance.shutdown()


def test_invalid_expected_integrity_never_networks(workspace,tmp_path,monkeypatch):
    monkeypatch.setattr(service_module,'download_attachment',lambda *a,**k:pytest.fail('network'))
    instance=enabled(workspace,tmp_path)
    try:
        for kwargs in ({'expected_size_bytes':True},{'expected_size_bytes':-1},
                       {'expected_sha256':'not-a-hash'}):
            with pytest.raises(ValueError): instance.import_attachment(FILE,**kwargs)
    finally:instance.shutdown()
