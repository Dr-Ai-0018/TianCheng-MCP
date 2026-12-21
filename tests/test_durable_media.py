import base64
import json
import sys
from pathlib import Path
import pytest
from PIL import Image
from mcp import Client, StdioServerParameters
from tiancheng_mcp.service import TianChengService
from tiancheng_mcp.artifacts import URI_PREFIX
from tiancheng_mcp.policy import AccessPolicy, AccessRule
from test_stdio import _isolated_server_config_args


def enabled(workspace,tmp_path,**kwargs):
    return TianChengService(workspace,tmp_path/'audit',persistence_config={'enabled':True},
        runtime_state_directory=tmp_path/'runtime',media_config={'exports':True},**kwargs)


def test_media_and_export_keep_original_handles_bytes_and_expiry(workspace,tmp_path):
    source=workspace/'sample.png';Image.new('RGB',(32,16),'red').save(source)
    data=source.read_bytes()
    first=enabled(workspace,tmp_path)
    image=first.read_image('sample.png','original')['media_id']
    exported=first.export_file('sample.png')['artifact_id']
    expiry=first.runtime_store.get('media',image)['expires']
    first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        response=second.media.response(image)
        assert base64.b64decode(response.content[0].data)==data
        assert response.structured_content['historical']
        assert second.artifacts.read(exported)==data
        assert second.artifacts.response(exported).structured_content['historical']
        assert second.runtime_store.get('media',image)['expires']==expiry
        second.access_policy=AccessPolicy(workspace,[AccessRule(workspace,'read')])
        with pytest.raises(PermissionError):second.media.response(image)
        with pytest.raises(PermissionError):second.artifacts.read(exported)
    finally:second.shutdown()


def test_expired_or_replaced_source_is_not_restored(workspace,tmp_path):
    source=workspace/'sample.png';Image.new('RGB',(8,8),'blue').save(source)
    first=enabled(workspace,tmp_path)
    image=first.read_image('sample.png')['media_id']
    exported=first.export_file('sample.png')['artifact_id']
    first.shutdown()
    source.write_bytes(b'replaced')
    second=enabled(workspace,tmp_path)
    try:
        with pytest.raises(ValueError,match='source changed'):second.media.response(image)
        with pytest.raises(ValueError,match='source changed'):second.artifacts.read(exported)
        with second.runtime_store._db:
            second.runtime_store._db.execute('UPDATE objects SET expires=0 WHERE kind IN (\'media\',\'artifact\')')
        with pytest.raises(ValueError,match='expired'):second.media.response(image)
        with pytest.raises(ValueError,match='expired'):second.artifacts.read(exported)
    finally:second.shutdown()


def test_binary_payload_is_not_text_redacted_and_failed_save_has_no_handle(workspace,tmp_path,monkeypatch):
    source=workspace/'sample.png';Image.new('RGB',(8,8),'red').save(source)
    original=source.read_bytes()
    first=enabled(workspace,tmp_path)
    try:
        first._persistence_secrets=(base64.b64encode(original).decode()[:20],)
        image=first.read_image('sample.png','original')['media_id']
        def fail(*args,**kwargs):raise OSError('storage failed')
        monkeypatch.setattr(first.runtime_store,'put',fail)
        with pytest.raises(OSError):first.read_image('sample.png')
        assert len(first.media._entries)==1
    finally:first.shutdown()
    second=enabled(workspace,tmp_path)
    try:assert base64.b64decode(second.media.response(image).content[0].data)==original
    finally:second.shutdown()


def test_persistence_byte_budget_preserves_full_live_image(workspace,tmp_path):
    source=workspace/'sample.png';Image.new('RGB',(8,8),'red').save(source)
    original=source.read_bytes()
    def open_instance():
        return TianChengService(workspace,tmp_path/'audit',persistence_config={'enabled':True,'result_bytes':128},
            runtime_state_directory=tmp_path/'runtime')
    first=open_instance()
    image=first.read_image('sample.png','original')['media_id']
    assert base64.b64decode(first.media.response(image).content[0].data)==original
    saved=first.runtime_store.get('media',image)
    assert saved['availability']=='not_captured'
    assert saved['metadata']['result_unavailable_reason']=='persistent_byte_budget'
    first.shutdown()
    second=open_instance()
    try:
        with pytest.raises(ValueError,match='persistent_byte_budget'):second.media.response(image)
    finally:second.shutdown()


def test_temporary_media_grant_is_never_restored(workspace,tmp_path):
    outside=tmp_path/'outside';outside.mkdir();Image.new('RGB',(8,8)).save(outside/'sample.png')
    first=enabled(workspace,tmp_path,allow_external_grants=True)
    request=first.request_external_access(str(outside),'read')
    grant=first.approve_external_access(request['request_id'],request['challenge'],'批准')
    image=first.read_image('sample.png',external=True,grant_id=grant['grant_id'])['media_id']
    first.shutdown()
    second=enabled(workspace,tmp_path,allow_external_grants=True)
    try:
        with pytest.raises(PermissionError,match='never restored'):second.media.response(image)
        assert grant['grant_id'].encode() not in second.runtime_store.path.read_bytes()
    finally:second.shutdown()


@pytest.mark.asyncio
async def test_real_two_stdio_processes_restore_job_to_native_image_and_export(workspace,tmp_path):
    source=workspace/'sample.png';Image.new('RGB',(32,16),'red').save(source)
    original=source.read_bytes()
    params=StdioServerParameters(command=sys.executable,args=['-m','tiancheng_mcp',
        '--workspace',str(workspace),'--persistence-config','{"enabled":true}',
        '--runtime-state-directory',str(tmp_path/'stdio-runtime'),'--media-config','{"exports":true}',
        *_isolated_server_config_args(tmp_path)],cwd=str(Path(__file__).resolve().parents[1]))
    async with Client(params,mode='legacy',raise_exceptions=False) as client:
        image=await client.call_tool('read_image',{'path':'sample.png','mode':'original'})
        assert not image.is_error
        exported=await client.call_tool('export_file',{'path':'sample.png'})
        assert not exported.is_error
        uri=str(exported.content[0].uri)
        listed=(await client.call_tool('job_list',{})).structured_content['jobs']
        image_job=next(row['job_id'] for row in listed if row['operation']=='read_image')
        export_job=next(row['job_id'] for row in listed if row['operation']=='export_file')
    async with Client(params,mode='legacy',raise_exceptions=False) as client:
        recovered=await client.call_tool('media_result',{'job_id':image_job})
        assert not recovered.is_error
        assert base64.b64decode(recovered.content[0].data)==original
        assert recovered.structured_content['historical']
        link=await client.call_tool('media_result',{'job_id':export_job})
        assert not link.is_error and str(link.content[0].uri)==uri
        resource=await client.read_resource(uri)
        assert base64.b64decode(resource.contents[0].blob)==original
