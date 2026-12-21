"""Runtime persistence projections and current-authority checks, separate from audit."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import re
import time
from datetime import datetime, timezone
from contextvars import ContextVar
from urllib.parse import urlsplit, urlunsplit

from .agent_adapters import redact_text
from .runtime_state import RuntimeStore, PersistenceSettings, encode
from .agents import AgentSessionState, AgentRunState
from .agent_adapters import NormalizedEvent, RestoredRunParser
from .process_manager import process_status
from .providers import profile_rules

_RESULT_SOURCE_SCOPE = ContextVar('runtime_result_source_scope',default=None)


# Session records written before AG5c named the run-option defaults after one
# provider and kept frozen profile settings as top-level keys.
_LEGACY_DEFAULTS_KEY = 'codex_defaults'  # deprecated-alias


def _upgrade_session_metadata(metadata):
    if 'default_options' in metadata:
        return metadata
    upgraded = dict(metadata)
    upgraded['default_options'] = upgraded.pop(_LEGACY_DEFAULTS_KEY, None) or {}
    keys = profile_rules(upgraded.get('provider')).session_option_keys
    upgraded['profile_options'] = {key: upgraded.pop(key) for key in keys if key in upgraded}
    return upgraded


def _canonical_default(value):
    if isinstance(value,(set,frozenset)):return sorted(value)
    if isinstance(value,Path):return str(value)
    raise TypeError('Unsupported authority fingerprint value')


class RuntimeAuthorityError(PermissionError):
    """A stored result no longer matches the authority it was produced under."""

    def __init__(self, reason, message):
        super().__init__(f'{message} [reason={reason}]')
        self.reason=reason


class DurableRuntime:
    def _init_durability(self, document=None, directory=None):
        self.persistence_settings=PersistenceSettings.parse(document)
        self.runtime_store=None
        self._persistence_error=None
        names=getattr(self,'_environment_credential_names',())
        values={*getattr(self,'_agent_credentials',{}).values(),
                *(os.environ.get(name,'') for name in names)}
        routing = getattr(self, 'environment_runtime', None)
        if routing is not None:
            values.update(routing.secret_values)
        self._persistence_secrets=tuple(sorted((v for v in values if v),key=len,reverse=True))
        if self.persistence_settings.enabled:
            if directory is None:
                raise ValueError('Enabled persistence requires a server-owned runtime state directory')
            self.runtime_store=RuntimeStore(Path(directory),self.jail.root,self.persistence_settings)

    def _runtime_rules_fingerprint(self, target=None, *, descendants=True):
        """Hash only the access rules that govern ``target``.

        A rule is relevant when it is the target, an ancestor of it, or (for tree
        reads) below it.  ``target=None`` keeps the conservative all-rules scope.
        Unrelated rules and profiles never revoke an otherwise unchanged result.
        """
        anchor=None if target is None else Path(os.path.normcase(os.path.abspath(str(target))))
        rules=[]
        for rule in sorted(self.access_policy.rules,key=lambda item: str(item.path)):
            if anchor is not None:
                candidate=Path(os.path.normcase(str(rule.path)))
                related=(candidate==anchor or anchor.is_relative_to(candidate) or
                         (descendants and candidate.is_relative_to(anchor)))
                if not related:continue
            try:
                info=rule.path.lstat()
                identity=[info.st_dev,info.st_ino,info.st_mode,getattr(info,'st_file_attributes',0)]
            except OSError:
                identity=[None]
            # Human-facing notes are deliberately excluded: changing a label
            # must not revoke access to an otherwise unchanged historical result.
            rules.append({'path':str(rule.path),'identity':identity,'mode':rule.mode,
                          'require_approval':rule.require_approval,'enabled':rule.enabled,
                          'allow_exec':rule.allow_exec})
        return self._runtime_hash(rules)

    @staticmethod
    def _runtime_hash(value):
        return hashlib.sha256(json.dumps(value,sort_keys=True,default=_canonical_default).encode()).hexdigest()

    def _runtime_command_fingerprint(self, command=None):
        policy=self.command_policy
        rule=policy.rules.get(command) if command else None
        return self._runtime_hash({'preset':policy.preset,'command':command,
            'disabled':policy.is_disabled(command) if command else sorted(policy.disabled),
            'rule':asdict(rule) if rule is not None else None})

    def _runtime_fingerprint(self, target=None, *, descendants=True):
        """Component fingerprints; each result stores only the components it uses."""
        return {'rules':self._runtime_rules_fingerprint(target,descendants=descendants),
                'exec':bool(self.allow_exec),'commands':self._runtime_command_fingerprint()}

    def _runtime_scope(self, path=None, metadata=None, *, operation=None, target=None,
                       command=None, profile=None, descendants=True):
        if self.runtime_store is None:return {}
        label=path if path and not path.startswith('<') else None
        grant_bound=bool((metadata or {}).get('grant_id'))
        if target is None and label is not None and not grant_bound:
            target=Path(label) if Path(label).is_absolute() else self.jail.root/label
        scope={'authority_version':2,'generation':self.runtime_store.generation,
                'grant_bound':grant_bound,'path':label,'sources':{},'source_capture':{},
                'target':str(target) if target is not None else None,'descendants':descendants,
                'rules':self._runtime_rules_fingerprint(target,descendants=descendants)}
        if command is not None:
            scope['exec']=bool(self.allow_exec)
            scope['commands']=self._runtime_command_fingerprint(command)
            scope['command']=command
        if profile is not None:
            scope['profile']=profile;scope['profile_signature']=self._runtime_profile_signature(profile)
        reads={'list_dir','glob','search_text','read_image','export_file','hash_file',
               'git_status','git_diff','git_log','git_show','git_branches','git_remotes','process_output'}
        if scope['path'] and (operation is None or operation.removeprefix('external_') in reads):
            try:
                checked=self.jail.resolve(scope['path'],must_exist=True)
                if checked.is_dir():
                    info=checked.lstat()
                    scope['directory_identity']=[info.st_dev,info.st_ino]
            except (OSError,ValueError):pass
        return scope

    def _run_runtime_operation(self,scope,callback):
        if self.runtime_store is None:return callback()
        token=_RESULT_SOURCE_SCOPE.set(scope)
        try:return callback()
        finally:_RESULT_SOURCE_SCOPE.reset(token)

    def _capture_runtime_sources(self,paths):
        scope=_RESULT_SOURCE_SCOPE.get()
        if scope is None:return
        sources=scope.setdefault('sources',{})
        capture=scope.setdefault('source_capture',{})
        for path in paths:
            if capture.get('error'):break
            key=str(path)
            if key in sources:continue
            if len(sources)>=128:
                capture['error']='source_count_budget';break
            try:
                sources[key]={'root':str(self.jail.root),'relative':self.jail.relative(path),
                              'identity':self._runtime_file_identity(path)}
            except (OSError,ValueError):capture['error']='source_identity_unavailable'
            if len(encode(sources))>64*1024:
                sources.pop(key,None);capture['error']='source_metadata_budget'

    def _authorize_runtime_result(self, scope):
        if self.runtime_store is None:return
        if not scope or scope.get('authority_version')!=2:
            raise RuntimeAuthorityError('legacy_authority','Historical result predates the current authority format')
        if scope['rules']!=self._runtime_rules_fingerprint(scope.get('target'),descendants=scope.get('descendants',True)):
            raise RuntimeAuthorityError('authority_rule_changed',
                'Historical result authority changed: an access rule covering its directory was changed')
        if scope.get('exec') and not self.allow_exec:
            raise RuntimeAuthorityError('exec_disabled','Historical result authority changed: command execution is disabled')
        if 'commands' in scope and scope['commands']!=self._runtime_command_fingerprint(scope.get('command')):
            raise RuntimeAuthorityError('command_policy_changed',
                'Historical result authority changed: the command policy for this command changed')
        if scope.get('profile') is not None:
            try:current=self._runtime_profile_signature(scope['profile'])
            except Exception:current=None
            if current!=scope.get('profile_signature'):
                raise RuntimeAuthorityError('profile_changed',
                    'Historical result authority changed: its agent profile or home changed')
        if scope.get('grant_bound') and scope.get('generation')!=self.runtime_store.generation:
            raise RuntimeAuthorityError('grant_expired','Historical result used an expired instance-local grant')
        if scope.get('path'):
            checked=self.jail.resolve(scope['path'],must_exist=False,operation='read')
            if scope.get('directory_identity'):
                info=checked.lstat()
                if [info.st_dev,info.st_ino]!=scope['directory_identity']:
                    raise RuntimeAuthorityError('directory_replaced','Historical result directory identity changed')
        for source in tuple(scope.get('sources',{}).values()):
            if Path(source['root'])==self.jail.root:
                checked=self.jail.resolve(source['relative'],must_exist=True,expect='file',operation='read')
            else:
                checked=self._resolve_media_path(str(Path(source['root'])/source['relative']),external=True)
            if self._runtime_file_identity(checked)!=source['identity']:
                raise RuntimeAuthorityError('source_changed','Historical result source changed')

    def _runtime_projection(self, value):
        changed=False
        protected={'prompt','reasoning','download_url','download_link','api_key','authorization',
                   'access_token','refresh_token','password','secret','challenge','grant_id','raw_protocol'}
        def clean(item,depth=0):
            nonlocal changed
            if depth>24:raise ValueError('Runtime result nesting exceeds safe depth')
            if isinstance(item,dict):
                out={}
                for key,value in item.items():
                    if not isinstance(key,str):raise ValueError('Runtime result keys must be strings')
                    if key.casefold() in protected or re.search(r'(?:api[_-]?key|password|secret|token|authorization)$',key,re.I):
                        out[key]='[not persisted]';changed=True
                    else:out[key]=clean(value,depth+1)
                return out
            if isinstance(item,(list,tuple)):return [clean(v,depth+1) for v in item]
            if isinstance(item,str):
                original=item
                for secret in self._persistence_secrets:item=item.replace(secret,'[REDACTED]')
                item,_=redact_text(item,self.persistence_settings.result_bytes)
                def url(match):
                    raw=match.group(0)
                    try:
                        p=urlsplit(raw)
                        if p.query or p.fragment or p.username:
                            host=p.hostname or ''
                            return urlunsplit((p.scheme,host,p.path,'',''))+'?[not persisted]'
                    except ValueError:return '[invalid URL not persisted]'
                    return raw
                item=re.sub(r'https?://[^\s<>"\']+',url,item)
                changed=changed or item!=original
                return item
            if item is None or isinstance(item,(int,float,bool)):return item
            raise ValueError('Runtime result has no JSON persistence adapter')
        return clean(value),changed

    def _runtime_job_snapshot(self, record):
        status,changed=self._runtime_projection(record.status())
        metadata={'operation':record.operation,'state':record.state,'status':status,
                  'authority':record.result_scope,'result_projection':{'redacted':changed}}
        body=None
        if record.state=='succeeded':
            try:
                value,changed=self._runtime_projection(record.result)
                body={'result':value}
                if len(encode(body))>self.persistence_settings.result_bytes:
                    body=None;metadata['result_unavailable_reason']='persistent_byte_budget'
                metadata['result_projection']['redacted'] |= changed
            except (ValueError,TypeError):metadata['result_unavailable_reason']='unsupported_result_adapter'
            if record.result_scope.get('source_capture',{}).get('error'):
                body=None;metadata['result_unavailable_reason']=record.result_scope['source_capture']['error']
        return metadata,body

    def _runtime_try(self, callback):
        try:return callback()
        except Exception as exc:
            self._persistence_error=type(exc).__name__
            return None

    def runtime_state_health(self):
        return ({**self.runtime_store.health(),'service_error_type':self._persistence_error}
                if self.runtime_store else {'enabled':False,'available':False})

    def _runtime_profile_signature(self, profile_name):
        profile=self.agent_profiles.get(profile_name)
        root=Path(profile_rules(profile.provider).signature_home(profile))
        try:
            info=root.lstat();identity=[str(root.absolute()),info.st_dev,info.st_ino,info.st_mode,
                                      getattr(info,'st_file_attributes',0)]
        except OSError:identity=[str(root.absolute()),None]
        return hashlib.sha256(json.dumps([profile.signature_fields(),identity],sort_keys=True,default=_canonical_default).encode()).hexdigest()

    def _save_runtime_session(self, session):
        if self.runtime_store is None:return
        fields=('session_id','profile','cwd','sandbox','proxy_enabled','provider',
            'runtime_home_isolated','policy_root','created_epoch','native_session_id','conversation_ref',
            'source_id','default_options','profile_options','conversation_mark')
        raw={key:getattr(session,key) for key in fields}
        metadata,changed=self._runtime_projection(raw)
        if not getattr(session,'_native_profile_frozen',False):
            session._durable_profile_signature=self._runtime_profile_signature(session.profile)
            session._native_profile_frozen=session.native_session_id is not None
        metadata.update(closed=session.logical_closed,run_count=max(len(session.runs),session.historical_run_count),
            profile_signature=session._durable_profile_signature,defaults_restorable=not changed)
        if not hasattr(session,'_durable_cwd_identity'):
            info=self._agent_working_directory(session).lstat()
            session._durable_cwd_identity=[info.st_dev,info.st_ino]
        metadata['cwd_identity']=session._durable_cwd_identity
        self.runtime_store.put('session',session.session_id,metadata,
            state='closed' if session.logical_closed else 'active')

    def _load_runtime_session(self, session_id):
        saved=self.runtime_store.get('session',session_id,body=False)
        if saved['state']=='expired':raise FileNotFoundError('Agent session history expired')
        metadata=saved['metadata']
        if metadata['profile_signature']!=self._runtime_profile_signature(metadata['profile']):
            raise RuntimeAuthorityError('profile_changed','Agent historical profile/home identity changed')
        metadata=_upgrade_session_metadata(metadata)
        fields=AgentSessionState.__dataclass_fields__
        session=AgentSessionState(**{k:v for k,v in metadata.items() if k in fields and k not in {'runs','lock'}})
        session.historical=True;session.logical_closed=session.closed
        session.historical_run_count=metadata.get('run_count',0)
        session._defaults_restorable=metadata.get('defaults_restorable',False)
        session._durable_profile_signature=metadata['profile_signature']
        session._native_profile_frozen=session.native_session_id is not None
        session._durable_cwd_identity=metadata.get('cwd_identity')
        self._check_runtime_session_directory(session,self._agent_working_directory(session))
        return session

    def _check_runtime_session_directory(self,session,directory):
        if self.runtime_store is None:return
        info=directory.lstat()
        identity=getattr(session,'_durable_cwd_identity',None)
        if identity is None or identity!=[info.st_dev,info.st_ino]:
            raise RuntimeAuthorityError('directory_replaced','Agent session working directory identity changed')

    def _save_runtime_run(self, session, run, status):
        if self.runtime_store is None or run.historical:return
        signature=(run.parser.next_seq,run.state,session.native_session_id,run.parser.final_message,
                   bool(run.final_process_status),repr(run.usage))
        if getattr(run,'_saved_signature',None)==signature:return
        self._save_runtime_session(session)
        fields=('session_id','process_id','state','created_epoch','ended_epoch','cancelled','action',
                'native_session_id','conversation_changed_outside',
                'commands_observed','command_failures','commands_unknown','provider_errors_observed',
                'output_gap_observed','error_summary','invocation_summary','runtime_context','usage')
        metadata,_=self._runtime_projection({key:getattr(run,key) for key in fields})
        metadata.update(next_seq=run.parser.next_seq,process_status=status,
                        authority=run.historical_authority)
        events=[]
        for event in run.events:
            data=asdict(event)
            if 'reasoning' in event.type or event.type=='approval_requested':
                data.update(summary='Historical event content not captured',data={},truncated=True)
            events.append(data)
        body,changed=self._runtime_projection({'message':run.parser.final_message,'events':events})
        while len(encode(body))>self.persistence_settings.result_bytes and body['events']:
            body['events']=body['events'][max(1,len(body['events'])//4):]
        metadata['result_projection']={'redacted':changed,'events_truncated':len(body['events'])!=len(events)}
        if len(encode(body))>self.persistence_settings.result_bytes:
            body=None;metadata['result_unavailable_reason']='persistent_byte_budget'
        self.runtime_store.put('run',run.run_id,metadata,body,parent=session.session_id,state=run.state)
        run._saved_signature=signature

    def _load_runtime_run(self, session, run_id):
        saved=self.runtime_store.get('run',run_id,body=False)
        metadata=saved['metadata']
        if saved['parent']!=session.session_id:raise FileNotFoundError('Agent run does not belong to this session')
        self._authorize_runtime_result(metadata.get('authority',{}))
        saved=self.runtime_store.get('run',run_id)
        parser=RestoredRunParser()
        parser.next_seq=metadata.get('next_seq',0)
        parser.native_session_id=metadata.get('native_session_id',session.native_session_id)
        body=saved['body'] or {}
        parser.final_message=body.get('message')
        fields=AgentRunState.__dataclass_fields__
        values={k:v for k,v in metadata.items() if k in fields and k not in {'run_id','parser','events','lock','observation'}}
        values.setdefault('session_id',session.session_id);values.setdefault('process_id','')
        run=AgentRunState(run_id,parser=parser,**values)
        run.state=saved['state'];run.historical=True;run.historical_authority=metadata.get('authority',{})
        run.result_availability=saved['availability'];run.result_projection=metadata.get('result_projection',{})
        run.events=[NormalizedEvent(**event) for event in body.get('events',[])]
        status=dict(metadata.get('process_status',{}))
        status.update(state=run.state,running=False,live_control_available=False,
            runtime_seconds=status.get('runtime_seconds',0),max_runtime_seconds=status.get('max_runtime_seconds',0),
            stdout_truncated=bool(status.get('stdout_truncated') or run.result_projection.get('events_truncated')))
        run.final_process_status=status
        return run

    def _runtime_launch_failed(self, kind, object_id, error_type):
        if self.runtime_store is None:return
        def save():
            metadata=self.runtime_store.get(kind,object_id,body=False)['metadata']
            metadata.update(error_type=error_type,recovery_reason='launch_outcome_unconfirmed')
            self.runtime_store.put(kind,object_id,metadata,state='outcome_unknown',parent=metadata.get('session_id'))
        self._runtime_try(save)

    def _runtime_process_intent(self, process_id, command, cwd, runtime, owner='process', authority=None):
        return {'operation':'process_start','owner':owner,'authority':authority if authority is not None else self._runtime_scope(),
                'status':{'process_id':process_id,'command':command,'cwd':cwd,'state':'starting',
                    'pid':None,'started_at':datetime.now(timezone.utc).isoformat(), 'ended_at':None,
                    'runtime_seconds':0,'max_runtime_seconds':runtime,'resources_released':False}}

    def _save_runtime_process(self, record, *, force=False):
        if self.runtime_store is None or record.owner!='process':return
        with record.persistence_lock:
            now=time.monotonic()
            if not force and now-record.persistence_updated<.5:return
            status=process_status(record)
            metadata={'owner':record.owner,'status':status,'authority':record.runtime_authority}
            body=None
            if record.owner=='process':
                with record.lock:
                    stdout=bytes(record.stdout);stderr=bytes(record.stderr)
                    metadata['offsets']={'stdout':max(0,record.stdout_total-len(stdout)),
                                         'stderr':max(0,record.stderr_total-len(stderr))}
                    metadata['source_totals']={'stdout':record.stdout_total,'stderr':record.stderr_total}
                body,changed=self._runtime_projection({'stdout':stdout.decode('utf-8',errors='replace'),
                                                       'stderr':stderr.decode('utf-8',errors='replace')})
                metadata['result_projection']={'redacted':changed,'cursor_scope':'persistent_projection'}
                if len(encode(body))>self.persistence_settings.result_bytes:
                    body=None;metadata['result_unavailable_reason']='persistent_byte_budget'
            self.runtime_store.put('process',record.process_id,metadata,body,
                state='running' if status['running'] else status['state'])
            record.persistence_updated=now

    def _runtime_process_saved(self, process_id, *, body=False):
        if self.runtime_store is None:raise FileNotFoundError('Managed process was not found')
        saved=self.runtime_store.get('process',process_id,body=False)
        metadata=saved['metadata']
        if metadata.get('owner')!='process':
            raise PermissionError('Agent process history is accessed through agent_run')
        self._authorize_runtime_result(metadata.get('authority',{}))
        return self.runtime_store.get('process',process_id,body=body)

    def _runtime_process_status(self, process_id):
        saved=self._runtime_process_saved(process_id)
        status=dict(saved['metadata']['status'])
        unknown=saved['state'] in {'queued','starting','running'}
        status.update(state='outcome_unknown' if unknown else saved['state'],running=False,pid=None,historical_pid=status.get('pid'),
            historical=True,live_control_available=False,result_availability=saved['availability'],
            result_unavailable_reason=saved['metadata'].get('result_unavailable_reason'),
            recovery_reason=saved['metadata'].get('recovery_reason') or ('runtime_record_unavailable' if unknown else None))
        return status

    def _runtime_process_output(self,process_id,stream,maximum,after):
        saved=self._runtime_process_saved(process_id,body=True)
        metadata=saved['metadata'];body=saved['body'] or {}
        result=self._runtime_process_status(process_id)
        result.update(stream=stream,max_bytes=maximum,after_bytes=after,
                      result_projection=metadata.get('result_projection',{}))
        for name in ('stdout','stderr'):
            if stream not in (name,'both'):continue
            data=body.get(name,'').encode('utf-8')
            base=metadata.get('offsets',{}).get(name,0)
            start=max(base,after);relative=start-base
            chunk=data[relative:relative+maximum]
            result.update({name:chunk.decode('utf-8',errors='replace'),name+'_offset_bytes':start,
                name+'_next_offset_bytes':start+len(chunk),name+'_bytes_total':base+len(data),
                name+'_source_bytes_total':metadata.get('source_totals',{}).get(name,0),
                name+'_cursor_gap':after<base or saved['availability']!='available',
                name+'_truncated':after<base or start+len(chunk)<base+len(data)})
        return result

    def _deny_historical_process_control(self,process_id):
        if self.runtime_store is not None and process_id not in self.processes.records:
            try:self._runtime_process_saved(process_id)
            except FileNotFoundError:return
            raise PermissionError('Historical process has no live control; old PIDs are never adopted')

    @staticmethod
    def _runtime_file_identity(path):
        info=path.lstat()
        return [info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_mode,
                getattr(info,'st_file_attributes',0)]

    def _runtime_source_descriptor(self,path,checked,external,grant_id):
        if self.runtime_store is None:return None
        return {'path':path,'external':external,'grant_bound':grant_id is not None,
                'identity':self._runtime_file_identity(checked),'authority':self._runtime_scope(target=checked,descendants=False)}

    def _runtime_source_authorizer(self,descriptor,kind):
        def authorize():
            if kind=='media' and not self.media_settings.images:
                raise PermissionError('Image reads are disabled')
            if kind=='artifact' and not self.media_settings.exports:
                raise PermissionError('File exports are disabled')
            self._authorize_runtime_result(descriptor['authority'])
            if descriptor['grant_bound']:
                raise PermissionError('Temporary grants are never restored from history')
            path=self._resolve_media_path(descriptor['path'],external=descriptor['external'])
            if self._runtime_file_identity(path)!=descriptor['identity']:
                raise ValueError('Historical media source changed; request a new result')
            return path
        return authorize

    def _save_runtime_media(self,key,payload,limits,descriptor,ttl):
        # Pixel/base64 data is binary content, not a text projection. Do not
        # redact arbitrary substrings and silently damage an encoded image.
        metadata={'source':descriptor,'limits':asdict(limits)}
        body={'payload':payload}
        if len(encode(body))>self.persistence_settings.result_bytes:
            body=None;metadata['result_unavailable_reason']='persistent_byte_budget'
        self.runtime_store.put('media',key,metadata,body,ttl=ttl)

    def _runtime_file_saved(self,kind,key):
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_-]{32}',key):
            raise ValueError('Invalid historical file handle')
        saved=self.runtime_store.get(kind,key,body=False)
        if saved['state']=='expired':raise ValueError('Historical file handle expired')
        authorize=self._runtime_source_authorizer(saved['metadata']['source'],kind)
        authorize()
        return saved,authorize

    def _load_runtime_media(self,key):
        from .image_io import ImageLimits
        saved,authorize=self._runtime_file_saved('media',key)
        limits=ImageLimits(**saved['metadata']['limits'])
        budget=self.media_settings.image_limits
        if limits.json_bytes>budget.response_bytes or any(value>getattr(budget.maximum,name)
            for name,value in budget.values(limits).items()):
            raise PermissionError('Historical image exceeds current deployment budget')
        saved=self.runtime_store.get('media',key)
        if saved['availability']!='available':
            raise ValueError('Historical image result is '+saved['availability']+': '+
                             saved['metadata'].get('result_unavailable_reason','retention_or_capture_policy'))
        payload=saved['body']['payload']
        payload['metadata'].update(historical=True,source_revalidated=True)
        size=len(json.dumps(payload).encode('utf-8'))
        expiry=min(saved['expires'],saved['result_expires'])
        return (time.monotonic()+max(0,expiry-self.runtime_store.now()),size,payload,authorize,limits)

    def _save_runtime_artifact(self,key,entry,descriptor,ttl):
        self.runtime_store.put('artifact',key,{'source':descriptor,'name':entry.name,
            'size':entry.size,'sha256':entry.sha256},ttl=ttl)

    def _load_runtime_artifact(self,key):
        from .artifacts import Artifact
        saved,authorize=self._runtime_file_saved('artifact',key)
        meta=saved['metadata']
        return Artifact(time.monotonic()+max(0,saved['expires']-self.runtime_store.now()),
            meta['name'],meta['size'],meta['sha256'],authorize,historical=True)
