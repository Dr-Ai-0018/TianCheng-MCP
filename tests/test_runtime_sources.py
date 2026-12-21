import pytest
from tiancheng_mcp.service import TianChengService


def enabled(workspace,tmp_path):
    return TianChengService(workspace,tmp_path/'audit',persistence_config={'enabled':True},
        runtime_state_directory=tmp_path/'runtime')


@pytest.mark.parametrize('engine',['python','rg'])
def test_search_result_authority_binds_actual_source_files(workspace,tmp_path,engine):
    (workspace/'source.txt').write_text('source needle',encoding='utf-8')
    first=enabled(workspace,tmp_path)
    if engine=='python':first.rg_executable=None
    if engine=='rg' and not first.rg_executable:
        first.shutdown();pytest.skip('ripgrep unavailable')
    first.run_with_fallback('search_text','.',lambda:first.search_text('needle',respect_gitignore=False))
    job=first.jobs.list()['jobs'][0]['job_id']
    assert first.jobs.get(job).result_scope['sources']
    first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        assert second.job_result(job)['result']['results'][0]['context']=='source needle'
        (workspace/'source.txt').write_text('different source',encoding='utf-8')
        with pytest.raises(PermissionError,match='source changed'):second.job_result(job)
    finally:second.shutdown()


def test_source_capture_budget_keeps_live_result_but_explains_missing_history(workspace,tmp_path):
    for number in range(129):(workspace/f'{number}.txt').write_text('needle',encoding='utf-8')
    first=enabled(workspace,tmp_path);first.rg_executable=None
    result=first.run_with_fallback('search_text','.',lambda:first.search_text('needle',max_results=200,respect_gitignore=False))
    assert len(result['results'])==129
    job=first.jobs.list()['jobs'][0]['job_id'];first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        historical=second.job_result(job)
        assert historical['state']=='succeeded' and historical['result'] is None
        assert historical['result_availability']=='not_captured'
        assert historical['result_unavailable_reason']=='source_count_budget'
    finally:second.shutdown()


def test_directory_mutation_receipt_is_reusable_after_its_own_move(workspace,tmp_path):
    (workspace/'before').mkdir()
    first=enabled(workspace,tmp_path)
    result=first.run_with_fallback('move','before',lambda:first.move('before','after'),
        idempotency_key='move-once',idempotency_fingerprint='same-move')
    first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        repeated=second.run_with_fallback('move','before',lambda:pytest.fail('move replayed'),
            idempotency_key='move-once',idempotency_fingerprint='same-move')
        assert repeated==result and (workspace/'after').is_dir()
    finally:second.shutdown()
