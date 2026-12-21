from pathlib import Path

import pytest

from tiancheng_mcp.codex_native_env import codex_env_names


def test_selected_provider_names_from_base_and_overlay_only(tmp_path):
    (tmp_path / 'config.toml').write_text('''
model_provider = "other"
[model_providers.other]
env_key = "OTHER_KEY"
[model_providers.pool]
env_key = "POOL_KEY"
[model_providers.pool.env_http_headers]
X-Tenant = "TENANT_ID"
[model_providers.pool.http_headers]
Authorization = "DO_NOT_RETURN_LITERAL_SECRET"
''')
    profile = tmp_path / 'pool.config.toml'
    profile.write_text('model_provider = "pool"\n')
    assert codex_env_names(tmp_path, 'pool') == (['POOL_KEY', 'TENANT_ID'], 'detected')
    profile.write_text('model_provider = "pool"\n[model_providers.pool]\nenv_key = "OVERRIDE_KEY"\n')
    assert codex_env_names(tmp_path, 'pool') == (['OVERRIDE_KEY', 'TENANT_ID'], 'detected')


@pytest.mark.parametrize('profile', ['../outside', 'nested/name', 'nested\\name'])
def test_profile_name_does_not_escape_home(tmp_path, profile):
    assert codex_env_names(tmp_path, profile) == ([], 'unsupported_name')


def test_missing_profile_does_not_guess_base_provider(tmp_path):
    (tmp_path / 'config.toml').write_text('model_provider="other"\n[model_providers.other]\nenv_key="OTHER_KEY"\n')
    assert codex_env_names(tmp_path, 'missing') == ([], 'profile_missing')
    assert codex_env_names(tmp_path, '') == (['OTHER_KEY'], 'detected')


@pytest.mark.parametrize('content', ['DO_NOT_ECHO_SECRET invalid toml',
    'model_provider="pool"\n[model_providers.pool]\nenv_key="CONTROL_PLANE_API_KEY"'])
def test_bad_or_protected_declarations_have_no_defaults(tmp_path, content):
    (tmp_path / 'config.toml').write_text(content)
    assert codex_env_names(tmp_path, '') == ([], 'unavailable')
