"""Optional Linux tc administrator menu, compatible with the installed 0.19 API."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import uuid

MARKER = '# TianCheng managed tc administrator entry v1'
STATE_FIELDS = ('runtime_state', 'ready', 'process_running', 'running', 'started', 'stopped')


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def read_config(path: Path) -> dict:
    if not path.is_absolute():
        raise ValueError('配置必须是绝对路径')
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError('配置路径不能经过符号链接')
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
        raise ValueError('配置必须是有界的普通 JSON 文件')
    if os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise PermissionError('配置必须由当前用户持有，且组和其他用户不可访问')
    document = json.loads(path.read_text(encoding='utf-8-sig'))
    for field in ('python', 'workspace', 'access_policy', 'runtime_root', 'launcher_local_config'):
        if not isinstance(document.get(field), str) or not Path(document[field]).is_absolute():
            raise ValueError(f'{field} 必须是绝对路径')
    workspace = Path(document['workspace']).resolve(strict=True)
    for location in (path, *(Path(document[f]) for f in ('access_policy', 'runtime_root', 'launcher_local_config'))):
        resolved = location.resolve()
        if resolved == workspace or workspace in resolved.parents:
            raise ValueError('管理配置和状态必须在业务工作区之外')
    return document


@dataclass(frozen=True)
class PolicyPlan:
    before_sha256: str
    policy: object
    change: dict


class Admin:
    def __init__(self, config: dict, manager: Path, state: Path):
        from tiancheng_mcp.execution_paths import checked_path
        self.config, self.manager = config, checked_path(manager)
        self.workspace = Path(config['workspace'])
        self.path = checked_path(Path(config['access_policy']))
        self.state = checked_path(state)
        workspace = self.workspace.resolve(strict=True)
        if self.state == workspace or workspace in self.state.parents or self.state in workspace.parents:
            raise ValueError('管理状态不能与业务工作区重叠')

    def load(self):
        from tiancheng_mcp.policy import AccessPolicy
        return AccessPolicy.load(self.path, self.workspace)

    def snapshot(self):
        before = digest(self.path.read_bytes())
        policy = self.load()
        if digest(self.path.read_bytes()) != before:
            raise RuntimeError('白名单在读取期间改变，请重新预览')
        return policy, before

    def save(self, plan: PolicyPlan) -> dict:
        from tiancheng_mcp.execution_paths import FileLock, atomic_json, private_directory, private_open
        from tiancheng_mcp.policy import AccessPolicy
        if not isinstance(plan.policy, AccessPolicy) or plan.policy.workspace_root != self.workspace.resolve(strict=True):
            raise ValueError('候选策略与当前工作区不匹配')
        private_directory(self.state)
        lock = FileLock(self.state / 'policy.lock').acquire(timeout=2)
        try:
            previous = self.path.read_bytes()
            if digest(previous) != plan.before_sha256:
                raise RuntimeError('白名单已被其他操作改变，请重新预览；未覆盖当前文件')
            self.load()
            identity = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex
            backup = self.state / (identity + '.before.json')
            with private_open(backup) as stream:
                stream.write(previous); stream.flush(); os.fsync(stream.fileno())
            receipt_path = self.state / (identity + '.receipt.json')
            receipt = {'schema_version': 1, 'state': 'prepared', 'change': plan.change,
                       'before_sha256': plan.before_sha256, 'backup': backup.name}
            encode = lambda value: (json.dumps(value, ensure_ascii=False, indent=2)+'\n').encode('utf-8')
            atomic_json(receipt_path, encode(receipt))
            try:
                plan.policy.save_atomic(self.path)
            except Exception as exc:
                atomic_json(receipt_path, encode({**receipt, 'state': 'failed', 'error_type': type(exc).__name__}))
                raise
            receipt.update(state='committed', after_sha256=digest(self.path.read_bytes()))
            try:
                atomic_json(receipt_path, encode(receipt))
            except OSError:
                raise RuntimeError('策略已保存，但审计回执未完成；请核对 prepared 回执与备份') from None
            return {'saved': True, 'path': str(self.path), 'backup': str(backup),
                    'receipt': str(receipt_path), 'reload_required': True}
        finally:
            lock.release()

    def manager_action(self, action: str) -> dict:
        if action not in ('status', 'connect', 'stop'):
            raise ValueError('不支持的管理动作')
        result = subprocess.run([self.config['python'], str(self.manager), action],
                                capture_output=True, text=True, timeout=130)
        if result.returncode:
            raise RuntimeError(f'管理操作失败（exit {result.returncode}），请检查服务的私有日志')
        report = json.loads(result.stdout)
        return {key: report[key] for key in STATE_FIELDS if key in report}

    def records(self, operation: str = '', cursor: str | None = None):
        from tiancheng_mcp.execution_config import CaptureSettings
        from tiancheng_mcp.execution_query import ExecutionQuery
        local = Path(self.config['launcher_local_config'])
        document = json.loads(local.read_text(encoding='utf-8-sig')) if local.is_file() else {}
        settings = CaptureSettings.parse(document.get('observability'))
        # The formal manager isolates XDG state; SSH's HOME/XDG is not its root.
        root = (Path(settings.storage_root) if settings.storage_root else
                Path(self.config['runtime_root']) / 'state/tiancheng-mcp/execution-records')
        query = ExecutionQuery(root, workspace=self.workspace)
        return (('show', query.show(operation, cursor=cursor)) if operation else
                ('recent', query.recent(limit=20, cursor=cursor)))


def show(document):
    print(json.dumps(document, ensure_ascii=False, indent=2))


def confirm(prompt: str, phrase: str) -> bool:
    return input(f'{prompt}\n输入「{phrase}」继续，其余输入取消：').strip() == phrase


def flag(prompt: str, default: bool) -> bool:
    answer = input(f'{prompt} [{"Y/n" if default else "y/N"}]：').strip().lower()
    if not answer:
        return default
    if answer not in ('y', 'yes', 'n', 'no'):
        raise ValueError('请输入 y 或 n')
    return answer in ('y', 'yes')


def select_rule(policy):
    for number, rule in enumerate(policy.rules, 1):
        print(f'{number}. {json.dumps(str(rule.path), ensure_ascii=False)} '
              f'{rule.mode} exec={rule.allow_exec} approval={rule.require_approval} enabled={rule.enabled}')
    value = input('规则编号（留空取消）：').strip()
    if not value:
        return None
    index = int(value) - 1
    if not 0 <= index < len(policy.rules):
        raise ValueError('规则编号不存在')
    return policy.rules[index]


def edit_policy(admin: Admin, action: str):
    from tiancheng_mcp.policy import AccessPolicy, AccessRule
    policy, before = admin.snapshot()
    old = select_rule(policy) if action != 'add' else None
    if action != 'add' and old is None:
        return
    if action == 'remove':
        candidate = AccessPolicy(admin.workspace, [r for r in policy.rules if r.path != old.path])
        change = {'action': 'remove', 'path': str(old.path)}
    elif action == 'toggle':
        rule = replace(old, enabled=not old.enabled)
        candidate = policy.with_rules([rule])
        change = {'action': 'toggle', 'path': str(rule.path), 'enabled': rule.enabled}
    else:
        path = old.path if old else Path(input('目录绝对路径：').strip())
        if not path.is_absolute():
            raise ValueError('请使用绝对路径')
        default = old.mode if old else 'read'
        print('browse=仅列目录；read=读取；write=读写/删除；full=再允许 Git 写入和永久删除；deny=拒绝')
        mode = input(f'权限模式 [{default}]：').strip() or default
        allow_exec = False if mode == 'browse' else flag('允许普通命令在此目录执行？', old.allow_exec if old else False)
        approval = flag('使用时要求临时授权审批？', old.require_approval if old else False)
        rule = AccessRule(path, mode, require_approval=approval, allow_exec=allow_exec,
                          enabled=old.enabled if old else True, note=old.note if old else '')
        candidate = policy.with_rules([rule])
        change = {'action': action, 'path': str(path), 'mode': mode,
                  'allow_exec': allow_exec, 'require_approval': approval, 'enabled': rule.enabled}
    plan = PolicyPlan(before, candidate, change)
    print('变更预览：')
    show(change)
    if not confirm('保存只修改白名单文件，不会重启或扩大服务开关。', '保存'):
        print('已取消，配置未改动。')
        return
    show(admin.save(plan))
    print('已保存并留备份。运行实例尚未重载；可在聊天请求 access_policy_reload，或确认空闲后用主菜单重启应用。')


def policy_menu(admin: Admin):
    while True:
        print('\n目录白名单：1 查看  2 新增  3 编辑  4 启用/禁用  5 删除  6 测试路径  7 校验  0 返回')
        choice = input('选择：').strip()
        try:
            if choice == '0': return
            if choice == '1': show(admin.load().to_payload())
            elif choice in ('2', '3', '4', '5'):
                edit_policy(admin, {'2':'add','3':'edit','4':'toggle','5':'remove'}[choice])
            elif choice == '6':
                path = input('绝对路径：').strip()
                operation = input('操作 [read]（list/read/write/delete/git_write/exec）：').strip() or 'read'
                show(admin.load().explain(path, operation).as_dict())
            elif choice == '7':
                policy = admin.load(); show({'valid': True, 'rules': len(policy.rules), 'scope': 'saved_file'})
        except (ValueError, OSError, RuntimeError) as exc:
            print(f'未完成：{type(exc).__name__}；{exc}')


def runtime(admin: Admin, action: str):
    if action in ('stop', 'restart'):
        phrase = '确认空闲并' + ('停止' if action == 'stop' else '重启')
        if not confirm('请先确认没有运行中的 job、受管进程或 Agent；此操作会断开当前 MCP。', phrase):
            print('已取消，服务未改动。'); return
    if action == 'restart':
        stopped = admin.manager_action('stop')
        if stopped.get('process_running') is not False:
            raise RuntimeError('原实例未确认停止，不启动第二个实例')
        show(admin.manager_action('connect'))
    else:
        show(admin.manager_action(action))


def menu(admin: Admin):
    while True:
        print('\nTianCheng / tc Linux 管理菜单')
        print('1 服务状态  2 目录白名单  3 执行记录  4 启动/连接  5 停止  6 重启/应用已保存策略  0 退出')
        print('白名单仅授予目录能力；external_* 是否可用取决于现有服务启动开关。')
        choice = input('选择：').strip()
        try:
            if choice == '0': return
            if choice == '1':
                show(admin.manager_action('status'))
                print('以上是本机 manager 状态，不代表已验证 MCP 往返。')
            elif choice == '2': policy_menu(admin)
            elif choice == '3':
                from tiancheng_mcp.execution_view import report_lines
                operation = input('操作 ID（留空查看最近记录）：').strip()
                kind, report = admin.records(operation)
                print('\n'.join(report_lines(kind, report)))
            elif choice in ('4', '5', '6'):
                runtime(admin, {'4':'connect','5':'stop','6':'restart'}[choice])
        except (ValueError, OSError, RuntimeError) as exc:
            print(f'未完成：{type(exc).__name__}；{exc}')


def install(config_path: Path, manager: Path, prefix: Path):
    from tiancheng_mcp.execution_paths import checked_path, private_directory, private_open
    prefix = checked_path(prefix)
    entry = checked_path(prefix / 'tc')
    if entry.exists():
        raise FileExistsError('tc 入口已存在，未覆盖；请先核对现有命令')
    # Kept inside the existing denied formal configuration directory.
    directory = private_directory(config_path.parent / 'admin-menu')
    target = directory / 'linux_admin.py'
    if target.exists():
        raise FileExistsError('管理脚本已存在，未覆盖')
    checked_path(manager)
    if not manager.is_file():
        raise ValueError('manager 不存在')
    companions = {Path('linux_tui.py'): Path(__file__).with_name('linux_tui.py'),
                  Path('linux_tunnel_runtime.py'): Path(__file__).with_name('linux_tunnel_runtime.py'),
                  Path('tui/menus.json'): Path(__file__).with_name('tui')/'menus.json'}
    payloads = {relative: source.read_bytes() for relative, source in companions.items()}
    for relative in payloads:
        if (directory/relative).exists(): raise FileExistsError('界面文件已存在，未覆盖')
    for relative, raw in payloads.items():
        destination = directory/relative
        private_directory(destination.parent)
        with private_open(destination) as stream: stream.write(raw)
    payload = Path(__file__).read_bytes()
    with private_open(target) as stream: stream.write(payload)
    prefix.mkdir(parents=True, exist_ok=True)
    wrapper = ('#!/bin/sh\n' + MARKER + '\nexec /usr/bin/python3 -I ' + shlex.quote(str(target)) +
               ' --config ' + shlex.quote(str(config_path)) + ' --manager ' + shlex.quote(str(manager)) + ' "$@"\n')
    # Exclusive creation also protects a concurrent/new unrelated tc command.
    fd = os.open(entry, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o700)
    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream: stream.write(wrapper)
    return {'installed': True, 'entry': str(entry), 'script': str(target), 'sha256': digest(payload),
            'service_changed': False, 'configuration_changed': False}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path.home()/'.config/tiancheng-mcp/formal/tunnel.json')
    parser.add_argument('--manager', type=Path)
    parser.add_argument('--state', type=Path)
    parser.add_argument('--prefix', type=Path, default=Path.home()/'.local/bin')
    parser.add_argument('--operation', default='read')
    parser.add_argument('--cursor')
    parser.add_argument('--text', action='store_true', help='Explicit compatibility text menu')
    parser.add_argument('action', nargs='?', default='menu', choices=(
        'menu','status','policy','policy-list','validate','explain','records','settings',
        'connect','stop','restart','install'))
    parser.add_argument('path', nargs='?')
    parser.add_argument('argument', nargs='?')
    args = parser.parse_args(argv)
    if os.name != 'posix': parser.error('tc 管理入口需要原生 Linux/POSIX')
    try:
        config = read_config(args.config)
        if os.path.abspath(sys.executable) != os.path.abspath(config['python']):
            os.execv(config['python'], [config['python'], '-I', str(Path(__file__).absolute()), *sys.argv[1:]])
        manager = args.manager or args.config.parent/'manage.py'
        if args.action == 'install':
            show(install(args.config, manager, args.prefix)); return 0
        admin = Admin(config, manager, args.state or Path(config['runtime_root']).parent/'tc-admin')
        if args.action in ('menu','policy','connect','stop','restart') or (args.action == 'settings' and not args.path):
            if not sys.stdin.isatty():
                raise ValueError('交互动作需要终端；只读检查可用 tc settings list/find/explain/diff/validate')
        if args.action in ('menu','policy'):
            import runpy
            frontend = runpy.run_path(str(Path(__file__).with_name('linux_tui.py')))
            frontend['run'](admin, args.config, 'main' if args.action=='menu' else 'policy', text=args.text)
        elif args.action == 'policy-list': show(admin.load().to_payload())
        elif args.action == 'validate': show({'valid': True, 'rules': len(admin.load().rules), 'scope': 'saved_file'})
        elif args.action == 'explain':
            if not args.path: raise ValueError('explain 需要目录绝对路径')
            show(admin.load().explain(args.path, args.operation).as_dict())
        elif args.action == 'records':
            from tiancheng_mcp.execution_view import report_lines
            kind, report = admin.records(args.path or '', args.cursor)
            print('\n'.join(report_lines(kind, report)))
        elif args.action == 'status': show(admin.manager_action('status'))
        elif args.action == 'settings':
            if not args.path:
                import runpy
                frontend = runpy.run_path(str(Path(__file__).with_name('linux_tui.py')))
                frontend['run'](admin, args.config, 'settings', text=args.text)
                return 0
            from tiancheng_mcp.settings_admin import build_catalog, query_catalog
            command = args.path or 'list'
            if command not in ('list', 'find', 'explain', 'diff', 'validate'):
                raise ValueError('settings 只支持 list/find/explain/diff/validate')
            argument = None
            if command in ('find', 'explain'):
                argument = args.argument or (input('关键词或设置 ID：').strip() if sys.stdin.isatty() else None)
                if not argument:
                    raise ValueError('settings find/explain 需要关键词或设置 ID')
            local = Path(config['launcher_local_config'])
            result = query_catalog(build_catalog(local.parent, local), command, argument)
            show(result)
        else: runtime(admin, args.action)
        return 0
    except (EOFError, KeyboardInterrupt):
        print('\n已退出；未确认的操作不会保存。'); return 0
    except Exception as exc:
        print(json.dumps({'error': type(exc).__name__, 'message': str(exc)}, ensure_ascii=True))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
