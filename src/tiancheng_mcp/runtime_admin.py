"""Local runtime history and next-start settings, never a second service owner."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .environment_admin import read_local, update_local_transaction
from .execution_paths import validate_root
from .runtime_state import PersistenceSettings, default_state_directory
from .runtime_query import RequestPageChanged, RuntimeQuery
from .runtime_config import launcher_config
from .execution_view import terminal_text


def resolve(project_root,local,workspace_override=None,*,config_snapshot=None,environment=None):
    if config_snapshot is None:
        read_local(local)
        config=launcher_config(project_root,local,environment)
    else:
        # The read model already parsed this configuration. Re-reading here could
        # mix another directory or budget into a response for the old revision.
        config=dict(config_snapshot)
    if not workspace_override and not config.get('workspace'):raise ValueError('Configure a workspace before persistence')
    workspace=Path(workspace_override or config['workspace'])
    root=(Path(config['runtimeStateDirectory']) if config.get('runtimeStateDirectory') else
          default_state_directory(workspace,project_root,environment=environment))
    return config,workspace,validate_root(root,workspace)


def inspect(project_root,local,action='status',*,kind='job',object_id=None,limit=50,offset=0,workspace_override=None,destination=None,
            config_snapshot=None,environment=None,kinds=(),before=None,choose=None):
    """Read history; an already parsed configuration may be supplied for read-only queries only."""
    if config_snapshot is not None and action not in ('status','requests','request','request_scan'):
        raise ValueError('Configuration snapshots are only accepted for read-only queries')
    config,workspace,root=resolve(project_root,local,workspace_override,
                                config_snapshot=config_snapshot,environment=environment)
    settings=PersistenceSettings.parse(config.get('persistence'))
    result={'configuration_role':'next_start','active_configuration':'unknown','configured':settings.document()}
    if not (root/'runtime.sqlite3').exists():
        if action!='status':raise FileNotFoundError('Runtime history is not initialized')
        return {**result,'available':False,'reason':'not_initialized','runtime_online':'unknown',
                'query_mode':'read_only','recovery_performed':False}
    with RuntimeQuery(root,workspace,settings) as query:
        report=(query.backup(destination) if action=='backup' else query.status() if action=='status' else query.recent(kind,limit=limit,offset=offset)
                if action=='recent' else query.requests(kinds,before=before,limit=limit) if action=='requests'
                else query.request_scan(kinds,choose) if action=='request_scan'
                else query.request(kind,object_id) if action=='request' else query.show(kind,object_id))
    return {**result,**report}


def edit(project_root,local,patch):
    if not isinstance(patch,dict):raise ValueError('Persistence patch must be an object')
    config,workspace,_=resolve(project_root,local)
    def transform(current):
        merged=launcher_config(project_root,local)
        candidate=PersistenceSettings.parse({**merged['persistence'],**patch}).document()
        current['persistence']=candidate
        return current

    candidate,identity=update_local_transaction(local,workspace,transform,
        backup_suffix='.persistence.bak',action='persistence')
    return {'configuration_role':'next_start','configured':candidate['persistence'],'restart_required':True,
            'runtime_changed':False,'receipt_id':identity}


def display_lines(report):
    lines=['任务持久化 · 本机查询；不会启动、恢复或控制任务。',
           '配置为 next_start；服务在线状态和当前生效配置未知。']
    if 'configured' in report:
        settings=report['configured']
        lines.append(f"下次启动 enabled={settings['enabled']} · metadata={settings['metadata_seconds']}s · result={settings['result_seconds']}s")
    if 'available' in report:lines.append('历史库：'+('可读' if report['available'] else '尚未初始化'))
    for row in report.get('counts',[]):lines.append(f"{row['kind']} / {row['state']}: {row['count']}")
    for row in report.get('items',([report] if 'id' in report else [])):
        lines.append(f"{row['kind']} {row['id']} · {row['state']} · result={row['result_availability']}")
        if row.get('recovery_reason'):lines.append('恢复原因：'+row['recovery_reason'])
    if report.get('next_offset') is not None:lines.append('下一页 offset='+str(report['next_offset']))
    if report.get('saved'):lines.append(f"一致性备份已保存 · {report['bytes']} bytes · SHA-256 {report['sha256']}")
    return [terminal_text(line) for line in lines]


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root',type=Path,required=True)
    parser.add_argument('--local',type=Path,required=True)
    commands=parser.add_subparsers(dest='action',required=True)
    status=commands.add_parser('status')
    recent=commands.add_parser('recent');recent.add_argument('kind',choices=sorted(RuntimeQuery.KINDS))
    recent.add_argument('--limit',type=int,default=50);recent.add_argument('--offset',type=int,default=0)
    show=commands.add_parser('show');show.add_argument('kind',choices=sorted(RuntimeQuery.KINDS));show.add_argument('object_id')
    configure=commands.add_parser('configure');configure.add_argument('patch')
    backup=commands.add_parser('backup');backup.add_argument('destination',type=Path)
    for command in (status,recent,show,configure,backup):command.add_argument('--view',action='store_true')
    args=parser.parse_args(argv)
    try:
        report=(edit(args.project_root,args.local,json.loads(args.patch)) if args.action=='configure' else
            inspect(args.project_root,args.local,args.action,kind=getattr(args,'kind','job'),
                object_id=getattr(args,'object_id',None),limit=getattr(args,'limit',50),offset=getattr(args,'offset',0),
                destination=getattr(args,'destination',None)))
        if args.view:report['display_lines']=display_lines(report)
        print(json.dumps(report,ensure_ascii=True))
    except Exception as exc:
        print(json.dumps({'error':type(exc).__name__,'reason':'任务历史或配置操作失败；未输出原始异常和配置正文。'},ensure_ascii=True))
        raise SystemExit(1)


if __name__=='__main__':main()
