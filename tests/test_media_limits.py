from dataclasses import replace
import base64
import pytest
from PIL import Image
from tiancheng_mcp.image_io import ImageLimits
from tiancheng_mcp.media_limits import ImageBudget
from tiancheng_mcp.media_config import MediaSettings
from tiancheng_mcp.media_admin import edit
from test_media_admin import configured


def test_defaults_overrides_and_server_budgets():
    budget = ImageBudget()
    assert budget.resolve().seconds == 30
    assert budget.resolve(timeout_seconds=90, max_source_bytes=64*1024*1024).seconds == 90
    assert budget.resolve('original', max_output_bytes=8*1024*1024).json_bytes == budget.response_bytes
    assert ImageBudget.parse({'defaults': {'seconds': 45}}).resolve().seconds == 45
    assert budget.defaults == ImageLimits()  # Requests never mutate deployment defaults.


@pytest.mark.parametrize('values', [
    {'timeout_seconds': True}, {'timeout_seconds': 0}, {'timeout_seconds': float('nan')},
    {'timeout_seconds': float('inf')}, {'max_pixels': 2.5}, {'max_source_bytes': True},
    {'timeout_seconds': 121}, {'max_edge': 4097}])
def test_invalid_and_excessive_requests(values):
    with pytest.raises(ValueError): ImageBudget().resolve(**values)


def test_mode_and_config_coherence():
    for mode, kwargs in [('metadata', {'max_output_bytes': 10}), ('original', {'max_edge': 10})]:
        with pytest.raises(ValueError): ImageBudget().resolve(mode, **kwargs)
    for doc in ({'response_bytes': 100}, {'defaults': {'seconds': 121}},
                {'defaults': {'json_bytes': 12}}, {'cache_items': True}):
        with pytest.raises(ValueError): ImageBudget.parse(doc)


def test_admin_patch_preserves_defaults_maximum_and_switches(tmp_path):
    local = configured(tmp_path)
    state = edit(tmp_path, local, 'image-limits', '{"defaults":{"seconds":60}}')
    assert state['image_limits']['defaults']['seconds'] == 60
    state = edit(tmp_path, local, 'exports', 'on')
    assert state['exports'] and state['image_limits']['defaults']['seconds'] == 60
    before = local.read_bytes()
    with pytest.raises(ValueError): edit(tmp_path, local, 'image-limits', '{"defaults":{"seconds":999}}')
    assert local.read_bytes() == before


def test_snapshot_survives_delayed_source_recheck(service, workspace, monkeypatch):
    from tiancheng_mcp import service as module, media_results
    path = workspace/'picture.png'
    Image.new('RGB', (20, 10)).save(path)
    observed = []
    decode = module.decode_image
    def capture(*args, **kwargs):
        observed.append(kwargs['limits'])
        return decode(*args, **kwargs)
    monkeypatch.setattr(module, 'decode_image', capture)
    handle = service.read_image('picture.png', 'original', max_source_bytes=64*1024*1024,
                                max_output_bytes=8*1024*1024, timeout_seconds=90)
    service.media_settings = MediaSettings()  # Retrieval must retain the request's resolved snapshot.
    bounded = media_results.bounded_file_read
    def checked(path, maximum):
        assert maximum == 64*1024*1024
        return bounded(path, maximum)
    monkeypatch.setattr(media_results, 'bounded_file_read', checked)
    result = service.media.response(handle['media_id'])
    assert base64.b64decode(result.content[0].data) == path.read_bytes()
    assert observed[0].seconds == 90 and observed[0].original_bytes == 8*1024*1024
    assert result.structured_content['effective_limits']['source_bytes'] == 64*1024*1024


def test_large_source_retrieval_exceeds_old_32_mib_limit(service, workspace):
    path = workspace/'large.png'
    Image.new('RGB', (20, 10)).save(path)
    with path.open('ab') as stream:
        stream.write(b'\0' * (33*1024*1024))
    with pytest.raises(ValueError, match='byte limit'):
        service.read_image('large.png', 'metadata')
    handle = service.read_image('large.png', 'metadata', max_source_bytes=64*1024*1024)
    result = service.media.response(handle['media_id'])
    assert result.structured_content['source_bytes'] == path.stat().st_size


@pytest.mark.asyncio
async def test_stdio_override_and_strict_numeric_validation(workspace, tmp_path):
    import sys
    from pathlib import Path
    from mcp import Client, StdioServerParameters
    from test_stdio import _isolated_server_config_args
    Image.new('RGB', (20, 10)).save(workspace/'sample.png')
    params = StdioServerParameters(command=sys.executable,
        args=['-m','tiancheng_mcp','--workspace',str(workspace), *_isolated_server_config_args(tmp_path)],
        cwd=str(Path(__file__).resolve().parents[1]))
    async with Client(params, mode='legacy', raise_exceptions=False) as client:
        value = await client.call_tool('read_image', {'path':'sample.png','max_edge':8,'timeout_seconds':90})
        assert not value.is_error and value.structured_content['width'] == 8
        for bad in ({'timeout_seconds':True}, {'max_pixels':12.5}, {'max_edge':'8'},
                    {'mode':'metadata','max_output_bytes':10}, {'timeout_seconds':121}):
            rejected = await client.call_tool('read_image', {'path':'sample.png', **bad})
            assert rejected.is_error, bad
