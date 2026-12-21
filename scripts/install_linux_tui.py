"""Upgrade an identified managed tc entry; preserve runtime capabilities and backups.

This installer does not start, stop or restart any service. Every old managed
file must match a separately reviewed SHA256; unrelated commands are refused.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import sys
import uuid


FILES = ('linux_admin.py','linux_tui.py','linux_tunnel_runtime.py','tui/menus.json')
MARKER = '# TianCheng managed tc administrator entry v1'


def sha(raw): return hashlib.sha256(raw).hexdigest()


def upgrade(config_path, manager, prefix, expected, capabilities, *, source=None):
    from tiancheng_mcp.execution_paths import checked_path, validate_private, private_directory, private_open, atomic_json, FileLock
    source = source or Path(__file__).parent
    config_path,manager,prefix = (checked_path(path) for path in (config_path,manager,prefix))
    entry = checked_path(prefix/'tc')
    old_script = checked_path(config_path.parent/'admin-menu/linux_admin.py')
    paths={'config':config_path,'manager':manager,'entry':entry,'script':old_script}
    originals={}
    for name,path in paths.items():
        validate_private(path)
        originals[name]=path.read_bytes()
        if sha(originals[name])!=expected[name]: raise ValueError('managed file changed: '+name)
    if MARKER.encode() not in originals['entry']: raise ValueError('tc is not the managed entry')
    if old_script.parent == prefix or old_script == entry: raise ValueError('invalid installation boundary')
    admin_module=runpy.run_path(str(source/'linux_admin.py'))
    config=admin_module['read_config'](config_path)
    runtime=runpy.run_path(str(source/'linux_tunnel_runtime.py'))
    runtime['_load_config'](config_path)
    runtime['_capabilities']({'capabilities':capabilities})
    if set(capabilities)!=set(runtime['CAPABILITY_FLAGS']): raise ValueError('complete legacy capability baseline required')
    if 'capabilities' in config and config['capabilities']!=capabilities:
        raise ValueError('saved capability baseline differs; review again')
    document={**config,'capabilities':capabilities}
    runtime['_command'](document,'connect')
    raw=(json.dumps(document,ensure_ascii=False,indent=2)+'\n').encode()
    payloads={name:(source/name).read_bytes() for name in FILES}
    bundle_hash=sha(json.dumps({name:sha(value) for name,value in payloads.items()},sort_keys=True).encode())
    bundle=config_path.parent/'admin-menu'/('tui-'+bundle_hash[:16])
    if bundle.exists(): raise FileExistsError('versioned TUI bundle already exists; inspect its receipt before retrying')
    state=private_directory(Path(config['runtime_root']).parent/'tc-admin')
    identity=uuid.uuid4().hex
    backup=state/('install-'+identity)
    private_directory(backup)
    with FileLock(state/'configuration.lock'):
        for name,path in paths.items():
            if path.read_bytes()!=originals[name]: raise RuntimeError('managed file changed during preview')
            with private_open(backup/(name+'.before')) as stream:
                stream.write(originals[name]);stream.flush();os.fsync(stream.fileno())
        receipt={'schema_version':1,'state':'prepared','capabilities':capabilities,
                 'before':expected,'bundle_sha256':bundle_hash,'service_restarted':False}
        encode=lambda value:(json.dumps(value,ensure_ascii=True,indent=2)+'\n').encode()
        atomic_json(backup/'receipt.json',encode(receipt))
        private_directory(bundle)
        for name,payload in payloads.items():
            target=bundle/name;private_directory(target.parent)
            with private_open(target) as stream: stream.write(payload)
        manager_payload=("# Managed Linux TUI runtime adapter\nimport runpy, sys\n"
                         +"sys.argv = ["+repr(str(bundle/'linux_tunnel_runtime.py'))+"] + sys.argv[1:] + ['--config', "+repr(str(config_path))+"]\n"
                         +"runpy.run_path("+repr(str(bundle/'linux_tunnel_runtime.py'))+", run_name='__main__')\n").encode()
        entry_payload=('#!/bin/sh\n'+MARKER+'\nexec /usr/bin/python3 -I '+shlex.quote(str(bundle/'linux_admin.py'))+
                       ' --config '+shlex.quote(str(config_path))+' --manager '+shlex.quote(str(manager))+' "$@"\n').encode()
        changed=[]
        try:
            for name,payload in (('config',raw),('manager',manager_payload),('entry',entry_payload)):
                if paths[name].read_bytes()!=originals[name]: raise RuntimeError('managed file changed: '+name)
                atomic_json(paths[name],payload);changed.append(name)
                if name=='entry': entry.chmod(0o700)
            receipt.update(state='committed',after={name:sha(paths[name].read_bytes()) for name in ('config','manager','entry')})
            atomic_json(backup/'receipt.json',encode(receipt))
        except BaseException:
            failed=[]
            for name in reversed(changed):
                try:
                    atomic_json(paths[name],originals[name])
                    if name=='entry': entry.chmod(0o700)
                except OSError: failed.append(name)
            receipt.update(state='rollback_incomplete' if failed else 'rolled_back',restore_pending=failed)
            atomic_json(backup/'receipt.json',encode(receipt))
            raise
    return {'installed':True,'bundle_sha256':bundle_hash,'receipt':str(backup/'receipt.json'),
            'entry':str(entry),'service_restarted':False,'capabilities_preserved':capabilities}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True,type=Path)
    parser.add_argument('--manager',required=True,type=Path)
    parser.add_argument('--prefix',required=True,type=Path)
    for field in ('config','manager','entry','script'):
        parser.add_argument('--expected-'+field+'-sha256',required=True)
    parser.add_argument('--legacy-capabilities',required=True,help='Reviewed explicit booleans, not inferred from configuration defaults')
    args=parser.parse_args()
    if os.name!='posix': parser.error('requires native Linux')
    try:
        result=upgrade(args.config,args.manager,args.prefix,
                       {name:getattr(args,'expected_'+name+'_sha256') for name in ('config','manager','entry','script')},
                       json.loads(args.legacy_capabilities))
        print(json.dumps(result,ensure_ascii=True))
    except Exception as exc:
        print(json.dumps({'error':type(exc).__name__,'reason':'安装未完成；请核对私有 prepared/rollback 回执。'},ensure_ascii=True))
        return 1
    return 0


if __name__=='__main__': raise SystemExit(main())
