"""Linux terminal frontend for the shared TianCheng administration menu contract.

Only terminal IO lives here. Existing administration APIs perform business work.
Curses is loaded lazily: pure layout and adapters can also be tested on Windows.
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import getpass
import hashlib
import json
import os
from pathlib import Path
import sys
import unicodedata


class TuiError(RuntimeError):
    """Fixed administrator hint, safe to display without private input."""


def clean(value):
    from tiancheng_mcp.execution_view import terminal_text
    return terminal_text(value)


def width(text):
    return sum(0 if unicodedata.combining(c) else
               2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1 for c in clean(text))


def clip(text, columns):
    result, used = [], 0
    for character in clean(text):
        count = 0 if unicodedata.combining(character) else 2 if unicodedata.east_asian_width(character) in ('W', 'F') else 1
        if used + count > columns:
            break
        result.append(character); used += count
    return ''.join(result)


def wrap(text, columns):
    lines, current = [], ''
    for c in clean(text):
        if width(current + c) > columns:
            lines.append(current); current = ''
        current += c
    return [*lines, current]


def contract(path=None):
    path = path or Path(__file__).with_name('tui') / 'menus.json'
    return json.loads(path.read_text(encoding='utf-8-sig'))


def page_items(document, page):
    items = copy.deepcopy(document[page]['items'])
    # Platform equivalents keep the same keys and operation identities.
    labels = {'1': ('启动 MCP + Tunnel', '先检查配置，再启动 Linux 受管 runtime；退出菜单不停止服务。'),
              '2': ('启动受管后台实例', '由 Linux runtime 管理后台实例；SSH 退出不停止服务。'),
              '9': ('Tunnel 管理 UI 访问说明', 'SSH 环境使用本地端口转发；不在服务器启动图形浏览器。'),
              'A': ('启动设置', '配置 Linux Python 和客户端路径；运行生命周期由官方 runtime 管理。'),
              'B': ('检查 tc 入口', '检查当前短命令与正式界面安装；升级安装器另行核对哈希并保留备份。')}
    if page == 'main':
        for item in items:
            if item['Key'] in labels:
                item['Label'], item['Help'] = labels[item['Key']]
    if page == 'key':
        # Linux uses a private credential file, never Windows user environment.
        items = [{'Key': '1', 'Group': '运行 Key', 'Label': '检查 Key 配置', 'Help': '仅检查私有 Key 文件格式和权限，不显示值。'},
                 {'Key': '2', 'Group': '运行 Key', 'Label': '保存 Key', 'Help': '隐藏输入，保存到已配置的工作区外私有 Key 文件。'},
                 {'Key': '4', 'Group': '移除 Key', 'Label': '清空已保存 Key', 'Help': '输入 DELETE 后清空；运行实例仍需重启。'}]
    if page == 'proxy':
        for item in items:
            item['Help'] = item['Help'].replace('选 0 保存', '确认保存后生效于下次启动')
            item['Help'] = item['Help'].replace('选 0 保存', '逐项确认保存')
            if item['Key']=='8':
                item['Label']='检测已保存的代理出口'
                item['Help']='明确确认后主动访问 api.ipify.org 检查出口；不修改代理配置。'
    if page == 'profile':
        for item in items:
            if item['Key'] in ('1','2','3'):
                item['Label'] = {'1':'配置已有 Tunnel 与 Profile','2':'设置此实例的 Profile','3':'编辑此实例的连接配置'}[item['Key']]
                item['Help']='管理当前 Linux runtime 的配置；使用已有 Tunnel ID，不创建云端 Tunnel；重启后生效。'
    return items


def frame(items, selected, status, title, columns, rows):
    """Pure bounded viewport; selection is visible even on a small terminal."""
    columns = max(1, columns); rows = max(1, rows)
    if columns < 60 or rows < 20:
        return [('normal', clip('请扩大终端至至少 60×20；Esc / 0 退出，缩放后自动恢复。', columns))]
    result = [('title', clip('天澄 Local MCP / ' + title, columns)), ('dim', '─' * columns)]
    result += [('dim', clip(line, columns)) for line in status[:3]]
    while len(result) < 6:
        result.append(('normal', ''))
    entries, selected_row, group = [], 0, None
    for index, item in enumerate(items):
        if item['Group'] != group:
            group = item['Group']; entries.append(('group', group))
        if index == selected:
            selected_row = len(entries)
        entries.append(('selected' if index == selected else 'normal',
                        ('› ' if index == selected else '  ') + item['Key'] + '  ' + item['Label']))
    available = rows - 11
    offset = max(0, min(selected_row - available + 1, len(entries) - available))
    result.extend((style, clip(text, columns)) for style, text in entries[offset:offset + available])
    while len(result) < rows - 5:
        result.append(('normal', ''))
    result += [('dim', '─' * columns)]
    help_lines = wrap(items[selected]['Help'], columns)
    result += [('dim', clip(line, columns)) for line in help_lines[:2]]
    while len(result) < rows - 2:
        result.append(('normal', ''))
    result += [('dim', clip('↑↓ 选择  Enter 执行  H 帮助  V 详情  R 刷新', columns)),
               ('dim', clip('Home / End 首尾   Esc / 0 返回；退出界面不停止服务。', columns))]
    return result[:rows]


class Terminal:
    def __init__(self, screen, curses):
        self.screen, self.c = screen, curses
        self.selection = {}
        screen.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if hasattr(curses, 'set_escdelay'):
            curses.set_escdelay(35)
        self.styles = {'normal': 0, 'title': curses.A_BOLD, 'dim': curses.A_DIM,
                       'group': curses.A_BOLD, 'selected': curses.A_REVERSE}
        if curses.has_colors():
            try:
                curses.start_color(); curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_CYAN, -1)
                curses.init_pair(2, curses.COLOR_WHITE, curses.COLOR_BLUE)
                self.styles['group'] |= curses.color_pair(1)
                self.styles['selected'] = curses.color_pair(2) | curses.A_BOLD
            except curses.error:
                pass

    def draw(self, lines):
        self.screen.erase()
        rows, columns = self.screen.getmaxyx()
        for index, (style, line) in enumerate(lines[:rows]):
            try:
                visible=clip(line,columns-1)
                if style=='selected': visible+=' '*max(0,columns-1-width(visible))
                self.screen.addstr(index, 0, visible, self.styles[style])
            except self.c.error:
                # Lower-right cell and a concurrent resize are expected errors.
                pass
        self.screen.refresh()

    def choose(self, page, items, title, status):
        selected = min(self.selection.get(page, 0), len(items) - 1)
        snapshot = status()
        while True:
            rows, columns = self.screen.getmaxyx()
            self.draw(frame(items, selected, snapshot, title, columns, rows))
            key = self.screen.get_wch()
            if key in ('0', '\x1b'):
                self.selection[page] = selected; return '0'
            if key == self.c.KEY_RESIZE:
                continue
            if columns < 60 or rows < 20:
                continue
            if key == self.c.KEY_UP: selected = (selected - 1) % len(items)
            elif key == self.c.KEY_DOWN: selected = (selected + 1) % len(items)
            elif key == self.c.KEY_HOME: selected = 0
            elif key == self.c.KEY_END: selected = len(items) - 1
            elif key in ('h', 'H'):
                self.view('帮助 / ' + title, [f"{i['Key']}  {i['Label']}：{i['Help']}" for i in items])
            elif key in ('v', 'V'):
                self.view('状态详情', snapshot)
            elif key in ('r', 'R'):
                snapshot = status()
            else:
                action = items[selected]['Key'] if key in ('\n', '\r', self.c.KEY_ENTER) else str(key).upper()
                if any(item['Key'] == action for item in items):
                    self.selection[page] = selected; return action

    def view(self, title, lines):
        offset = 0
        while True:
            rows, columns = self.screen.getmaxyx()
            body = [part for line in lines for part in wrap(line, max(1, columns - 2))] or ['没有可显示内容。']
            count = max(1, rows - 3)
            offset = max(0, min(offset, max(0, len(body) - count)))
            self.draw([('title', title), *[('normal', l) for l in body[offset:offset+count]],
                       ('dim', f'{offset+1}/{len(body)}  ↑↓ / PgUp / PgDn / Home / End；Enter / Esc 返回')])
            key = self.screen.get_wch()
            if key in ('\n', '\r', '\x1b', '0', self.c.KEY_ENTER): return
            if key == self.c.KEY_UP: offset -= 1
            elif key == self.c.KEY_DOWN: offset += 1
            elif key == self.c.KEY_PPAGE: offset -= count
            elif key == self.c.KEY_NPAGE: offset += count
            elif key == self.c.KEY_HOME: offset = 0
            elif key == self.c.KEY_END: offset = len(body) - count

    @contextmanager
    def plain(self):
        self.c.def_prog_mode(); self.c.endwin()
        try:
            yield
        finally:
            self.c.reset_prog_mode(); self.screen.keypad(True); self.screen.clear()


class TextTerminal:
    """Explicit compatibility path for TERM=dumb and non-curses terminals."""
    def choose(self, page, items, title, status):
        print('\n' + clean(title))
        for line in status(): print(clean(line))
        for item in items: print(clean(f"{item['Key']}  {item['Label']} — {item['Help']}"))
        key = input('选择（0 返回，H 帮助，R 刷新）：').strip().upper()
        return key

    def view(self, title, lines):
        print(clean(title)); print('\n'.join(clean(line) for line in lines))
        input('Enter 返回：')

    @contextmanager
    def plain(self):
        yield


class Controller:
    def __init__(self, admin, config_path, terminal, document=None):
        self.admin, self.config_path, self.terminal = admin, config_path, terminal
        self.document = document or contract()
        self.cache = {}

    def show(self, title, result):
        lines = result if isinstance(result, list) else json.dumps(result, ensure_ascii=False, indent=2).splitlines()
        self.terminal.view(title, lines)

    def status(self, page):
        # Only explicit page entry/action/R gets here, never cursor movement.
        if page == 'main':
            try:
                current = self.admin.manager_action('status')
                return [f"Profile {clean(self.admin.config.get('profile', 'formal'))} · Linux",
                        '本机运行 ' + clean(json.dumps(current, ensure_ascii=False)),
                        '云端 MCP 往返：未检测；配置保存后需明确重载或重启。']
            except Exception as exc:
                return ['本机运行：未知 / ' + type(exc).__name__, '云端连接：未检测；R 重新读取。']
        from tiancheng_mcp.environment_admin import read_local
        local = read_local(Path(self.admin.config['launcher_local_config']))
        summary=''
        if page=='profile': summary='保存的能力开关 '+json.dumps(self.admin.config.get('capabilities',{}))
        elif page=='key': summary='Key 私有文件 '+('存在，执行检查以验证格式/权限' if Path(self.admin.config['key_file']).is_file() else '未配置')
        elif page=='environment':
            from tiancheng_mcp.execution_environment import EnvironmentPolicy
            from tiancheng_mcp.environment_routing import RoutingPolicy
            summary=json.dumps({'commands':EnvironmentPolicy.parse(local.get('executionEnvironment')).document(),
                                'routing':RoutingPolicy.parse(local.get('environmentRouting')).document()},ensure_ascii=False)
        elif page=='media':
            from tiancheng_mcp.media_config import MediaSettings
            summary=json.dumps(MediaSettings.parse(local.get('media')).document(),ensure_ascii=False)
        elif page=='persistence':
            from tiancheng_mcp.runtime_state import PersistenceSettings
            summary=json.dumps(PersistenceSettings.parse(local.get('persistence')).document(),ensure_ascii=False)
        elif page=='proxy':
            proxy=local.get('proxy',{})
            summary='代理 '+json.dumps({k:bool(proxy.get(k)) for k in ('http','https','noProxy')})+' · Agent '+str(proxy.get('agent','off'))
        elif page=='policy': summary=f'保存的路径规则 {len(self.admin.load().rules)} 条；校验页可查看全部。'
        elif page=='commands': summary='命令规则保存后重启应用；不自动开启 Exec。'
        elif page=='agents': summary='8 管理 Agent profile；历史仅索引显式批准来源的 metadata。'
        elif page=='agent_profiles':
            try:
                state=self.profile_admin().status()
                enabled=sum(p['profile']['enabled'] for p in state['profiles'])
                summary=f"已注册 {len(state['profiles'])} 个，启用 {enabled} 个；1 查看列表，2 新增。"
                if state['unregistered_agent_profiles']:
                    summary+='；未注册目标：'+','.join(state['unregistered_agent_profiles'])
            except Exception:
                summary='配置状态未知；如有中断保存，请选择 6 恢复后检查。'
        return ['Linux · 配置为 next_start，运行实例当前值未离线确认。', summary,
                '未确认的编辑不保存；退出界面不停止服务。']

    def run(self, page='main'):
        while True:
            key = self.terminal.choose(page, page_items(self.document, page),
                                       self.document[page]['info']['Title'], lambda: self.status(page))
            if key == '0': return
            if key in ('H','V','R'):
                if key == 'H': self.show('帮助', [f"{i['Key']} {i['Label']}：{i['Help']}" for i in page_items(self.document,page)])
                elif key == 'V': self.show('状态详情', self.status(page))
                continue
            try:
                self.dispatch(page, key)
            except (EOFError, KeyboardInterrupt):
                return
            except Exception as exc:
                # Raw exceptions can contain fixed argv, proxy URLs and keys.
                self.show('操作未完成', [str(exc)] if isinstance(exc,TuiError) else
                          [type(exc).__name__, '未输出原始异常或敏感配置；请检查私有诊断记录。'])

    def interact(self, function):
        with self.terminal.plain():
            function()
            input('Enter 返回界面：')

    def dispatch(self, page, key):
        if page == 'agents' and key == '8':
            return self.run('agent_profiles')
        if page == 'agent_profiles':
            from tiancheng_mcp.agent_profile_form import interactive
            from tiancheng_mcp.agent_profile_admin import ProfileAdminError
            actions={'1':'list','2':'add','3':'edit','4':'toggle','5':'delete','6':'recover'}
            if key in actions:
                def edit_profile():
                    try:
                        interactive(self.profile_admin(),actions[key])
                    except ProfileAdminError as exc:
                        raise TuiError(str(exc)) from None
                return self.interact(edit_profile)
            return
        if page == 'settings':
            from tiancheng_mcp.settings_admin import build_catalog, query_catalog
            local = Path(self.admin.config['launcher_local_config'])
            catalog = build_catalog(local.parent, local)
            if key == '1':
                return self.show('统一设置目录', [
                    f"运行值：{catalog['runtime']['status']} · 设置项：{catalog['status']['descriptor_count']}",
                    *[f"{item['id']}  {item['label']} = {item['value']} · {item['apply_mode']} · 风险 {item['risk']}"
                      for item in catalog['settings']],
                ])
            if key == '2':
                with self.terminal.plain():
                    query = input('搜索关键词或设置 ID：').strip()
                if query:
                    result = query_catalog(catalog, 'find', query)
                    return self.show('搜索结果', [f"{item['id']}  {item['label']} = {item['value']}" for item in result['settings']])
            if key == '3':
                with self.terminal.plain():
                    identity = input('设置 ID（如 media.exports）：').strip()
                if identity:
                    item = query_catalog(catalog, 'explain', identity)
                    return self.show(item['label'], [
                        f"ID：{item['id']}", f"当前值：{item['value']}", f"下次启动：{item['next_start']}",
                        f"来源：{item['source']}", f"作用域：{item['scope']}", f"生效：{item['apply_mode']}",
                        f"重启：{item['restart_required']} · 风险：{item['risk']}", f"说明：{item['explanation']}",
                    ])
            if key == '4':
                result = query_catalog(catalog, 'diff')
                return self.show('active / next_start 差异', [result['reason'], f"待重启：{result['pending_restart']}"])
            if key == '5':
                result = query_catalog(catalog, 'validate')
                return self.show('设置校验', [f"结果：{result['valid']}", f"检查项：{result['settings_checked']}"])
            return
        if page == 'main':
            child = {'6':'profile', '7':'key', 'P':'proxy', 'C':'commands', 'N':'environment',
                     'F':'media', 'D':'policy', 'E':'agents', 'O':'records', 'S':'persistence'}
            if key in child: return self.run(child[key])
            if key == 'G': return self.run('settings')
            if key in ('1','2','3','4'):
                if key in ('1','2'):
                    checks=self.doctor()
                    if not all(checks['local_checks'].values()): return self.show('准备检查未通过；未启动服务',checks)
                from_module = self.admin_module()
                return self.interact(lambda: from_module['runtime'](self.admin, {'1':'connect','2':'connect','3':'stop','4':'restart'}[key]))
            if key == '8': return self.show('状态', self.admin.manager_action('status'))
            if key == '5': return self.show('连接准备检查', self.doctor())
            if key == '9': return self.show('SSH 管理 UI', ['Tunnel 浏览器界面需通过 SSH 端口转发访问。',
                '请以客户端实际监听地址为准；本项不会在服务器启动图形浏览器或新增监听端口。'])
            if key == 'A': return self.interact(self.settings)
            if key == 'B': return self.show('tc 安装', self.entry_status())
        elif page == 'policy':
            module = self.admin_module()
            if key in ('1','2'): return self.interact(lambda: module['edit_policy'](self.admin, 'add' if key=='1' else 'remove'))
            if key == '3':
                def edit():
                    action = input('edit 编辑 / toggle 启用禁用 [edit]：').strip() or 'edit'
                    if action not in ('edit','toggle'): raise ValueError('invalid action')
                    module['edit_policy'](self.admin, action)
                return self.interact(edit)
            if key == '4': return self.interact(self.explain)
            if key == '5': return self.show('保存的路径规则', {'valid':True, **self.admin.load().to_payload()})
        elif page == 'records': return self.records(key)
        elif page == 'persistence': return self.persistence(key)
        else:
            return self.interact(lambda: self.configure(page, key))

    @staticmethod
    def admin_module():
        # No source imports via cwd or PYTHONPATH; works with python -I.
        import runpy
        return runpy.run_path(str(Path(__file__).with_name('linux_admin.py')))

    def profile_admin(self):
        from tiancheng_mcp.agent_profile_admin import ProfileAdmin
        config=self.admin.config
        return ProfileAdmin(Path(__file__).resolve().parents[1],Path(config['launcher_local_config']),
            profiles=Path(config['agent_profiles']),env_file=Path(config['agent_env_file']),
            workspace=self.admin.workspace)

    def doctor(self):
        from tiancheng_mcp.execution_paths import validate_private
        checks = {}
        for field in ('python','client','workspace','access_policy','agent_profiles','agent_sources'):
            path = Path(self.admin.config[field])
            checks[field] = path.is_dir() if field == 'workspace' else path.is_file()
        try:
            validate_private(Path(self.admin.config['key_file']))
            checks['private_key_file'] = True
        except (OSError, ValueError):
            checks['private_key_file'] = False
        self.admin.load()
        return {'local_checks':checks, 'mcp_roundtrip':'not_tested', 'no_service_started':True}

    def entry_status(self):
        import shutil
        return {'tc':shutil.which('tc'), 'frontend':str(Path(__file__)),
                'menu_contract':'shared_with_windows', 'service_changed':False}

    def explain(self):
        path = input('绝对路径：').strip()
        operation = input('操作 [read]：').strip() or 'read'
        print(json.dumps(self.admin.load().explain(path, operation).as_dict(), ensure_ascii=True, indent=2))

    def query(self):
        from tiancheng_mcp.execution_config import CaptureSettings
        from tiancheng_mcp.execution_query import ExecutionQuery
        from tiancheng_mcp.environment_admin import read_local
        settings = CaptureSettings.parse(read_local(Path(self.admin.config['launcher_local_config'])).get('observability'))
        root = Path(settings.storage_root) if settings.storage_root else Path(self.admin.config['runtime_root'])/'state/tiancheng-mcp/execution-records'
        return ExecutionQuery(root, workspace=self.admin.workspace)

    def records(self, key):
        from tiancheng_mcp.execution_view import report_lines, event_lines
        query = self.query()
        if key == '1': return self.show('记录状态', query.status())
        if key in ('2','3','4'):
            with self.terminal.plain():
                if key == '4':
                    identity = input('operation 或关联资源 ID：').strip()
                    detail = input('显示已捕获详情？[y/N]：').strip().lower() == 'y'
                    request = ('show', {'operation':identity, 'detail':detail})
                else:
                    filters = {k:v for k in ('tool','provider','status','since')
                               if (v := input(k+'（留空忽略）：').strip())} if key == '3' else {}
                    request = ('recent', {'limit':20, 'filters':filters})
            self.cache['records_request'] = request
        elif key == '5':
            if not self.cache.get('records_cursor'): return self.show('下一页', ['当前没有下一页游标。'])
            request = self.cache['records_request']
        elif key in ('6','7'):
            return self.interact(lambda: self.record_stream_or_export(query, key, event_lines))
        else: return
        action, kwargs = request
        if key == '5': kwargs = {**kwargs, 'cursor': self.cache['records_cursor']}
        report = getattr(query, action)(**kwargs)
        self.cache['records_cursor'] = report.get('next_cursor')
        self.show('执行记录', report_lines(action, report))

    def persistence(self,key):
        from tiancheng_mcp.runtime_admin import inspect, display_lines
        from tiancheng_mcp.runtime_state import PersistenceSettings, RuntimeStore
        local=Path(self.admin.config['launcher_local_config'])
        if key in ('5','6'):
            def change(current):
                document=PersistenceSettings.parse(current).document()
                if key=='5':
                    value=input('持久化 on/off（保存后下次启动生效）：').strip()
                    if value not in ('on','off'):raise ValueError('invalid switch')
                    document['enabled']=value=='on'
                else:
                    field=input('预算项 metadata_seconds/result_seconds/idempotency_seconds/tombstone_seconds/max_records/result_bytes/database_bytes：').strip()
                    if field not in document or field=='enabled':raise ValueError('invalid field')
                    document[field]=json.loads(input('新的正整数：'))
                return PersistenceSettings.parse(document).document()
            return self.interact(lambda:self.local_edit('persistence',change,PersistenceSettings.parse))
        request={'action':'status'}
        if key=='7':
            with self.terminal.plain():
                destination=Path(input('备份新文件绝对路径（父目录须私有）：').strip())
                if not destination.is_absolute():raise ValueError('absolute path required')
                if not self.confirm('保存一致性备份','BACKUP'):return
            request={'action':'backup','destination':destination}
        elif key in ('2','3'):
            with self.terminal.plain():
                kind=input('对象种类 session/run/job/process/media/artifact [job]：').strip() or 'job'
                if kind not in RuntimeStore.KINDS:raise ValueError('invalid kind')
                request={'action':'recent','kind':kind}
                if key=='3':request.update(action='show',object_id=input('原 ID：').strip())
            self.cache['persistence_request']=request
        elif key=='4':
            if self.cache.get('persistence_offset') is None:return self.show('下一页',['当前没有下一页。'])
            request={**self.cache['persistence_request'],'offset':self.cache['persistence_offset']}
        elif key!='1':return
        report=inspect(Path(__file__).resolve().parents[1],local,workspace_override=self.admin.workspace,**request)
        self.cache['persistence_offset']=report.get('next_offset')
        self.show('任务持久化',display_lines(report))

    def record_stream_or_export(self, query, key, event_lines):
        identity = input('操作 ID：').strip()
        detail = input('包含已捕获详情？[y/N]：').strip().lower() == 'y'
        if key == '7':
            print(json.dumps(query.preview_export(identity, detail=detail), ensure_ascii=True, indent=2))
            destination = Path(input('导出到工作区外私有目录中的新文件绝对路径：').strip())
            if self.confirm('保存诊断导出', 'EXPORT'):
                print(json.dumps(query.export(identity, destination, detail=detail), ensure_ascii=True))
            return
        import time
        seen, cursor = {}, None
        print('Ctrl+C 结束查看，不取消业务任务。')
        try:
            while True:
                report = query.show(identity, detail=detail, cursor=cursor)
                for event in report['items']:
                    channel = (event['producer_id'], event['channel'])
                    if event['seq'] > seen.get(channel, 0):
                        print('\n'.join(event_lines(event))); seen[channel] = event['seq']
                if report['quality'] or report['cursor_gap']:
                    print(clean(json.dumps({'quality':report['quality'],'cursor_gap':report['cursor_gap']})))
                if len(seen) > 4096: seen.pop(next(iter(seen)))
                cursor = report['next_cursor']; time.sleep(.25)
        except KeyboardInterrupt:
            print('已结束查看。')

    @staticmethod
    def confirm(message, phrase='保存'):
        print(clean(message))
        return input(f'输入「{phrase}」继续，其余输入取消：').strip() == phrase

    def save_document(self, path, before, document, action, validator):
        """Preview + CAS + backup + receipt, using existing private file APIs."""
        raw = (json.dumps(document, ensure_ascii=False, indent=2)+'\n').encode()
        validator(document)
        return self.save_bytes(path,before,raw,action)

    def save_bytes(self,path,before,raw,action,phrase='保存'):
        from tiancheng_mcp.execution_paths import FileLock, private_directory, private_open, atomic_json, checked_path
        import uuid
        path = checked_path(path)
        if path == self.admin.workspace or self.admin.workspace in path.parents:
            raise ValueError('configuration must be outside workspace')
        if len(raw) > 1024*1024: raise ValueError('configuration too large')
        print('原配置摘要 SHA256：'+hashlib.sha256(before or b'').hexdigest())
        if not self.confirm(f'预览：{action}；保存后需明确重启应用。',phrase): return False
        private_directory(self.admin.state)
        private_directory(path.parent)
        is_launcher=path == Path(self.admin.config['launcher_local_config'])
        history=private_directory(path.parent/'.runtime-config-history') if is_launcher else None
        lock = FileLock(history/'config.lock' if is_launcher else self.admin.state/'configuration.lock').acquire(timeout=5)
        identity = uuid.uuid4().hex
        try:
            if is_launcher and (history/'agent-profile.pending.json').exists():
                raise TuiError('请先在 Agent profile 管理中恢复未完成保存。')
            actual = path.read_bytes() if path.exists() else None
            if actual != before: raise TuiError('configuration changed：配置在预览后改变；请重新预览，未覆盖当前文件。')
            backup = self.admin.state/(identity+'.before.json')
            if actual is not None:
                with private_open(backup) as stream:
                    stream.write(actual); stream.flush(); os.fsync(stream.fileno())
            receipt_path = self.admin.state/(identity+'.receipt.json')
            receipt = {'schema_version':1,'state':'prepared','action':action,
                       'before_sha256':hashlib.sha256(actual or b'').hexdigest(),'candidate_sha256':hashlib.sha256(raw).hexdigest(),
                       'backup':backup.name if actual is not None else None}
            encode = lambda d:(json.dumps(d,ensure_ascii=True)+'\n').encode()
            atomic_json(receipt_path, encode(receipt))
            atomic_json(path, raw)
            try:
                atomic_json(receipt_path, encode({**receipt,'state':'committed','after_sha256':hashlib.sha256(raw).hexdigest()}))
            except OSError:
                raise TuiError('配置已保存，但审计回执未完成；请核对 prepared 回执与私有备份。') from None
        finally:
            lock.release()
        print('已保存，原文备份和审计回执已落盘；运行实例尚未改变。')
        return True

    def local_edit(self, section, transform, validator):
        from tiancheng_mcp.environment_admin import read_local
        path = Path(self.admin.config['launcher_local_config'])
        before = path.read_bytes() if path.exists() else None
        document = read_local(path, self.admin.workspace)
        current = copy.deepcopy(document.get(section, {}))
        candidate = transform(current)
        if candidate is None:
            print('已取消，配置未保存。'); return False
        document[section] = candidate
        return self.save_document(path,before,document,section,lambda d:validator(d[section]))

    def configure(self, page, key):
        if page == 'environment': return self.environment(key)
        if page == 'media': return self.media(key)
        if page == 'commands': return self.commands(key)
        if page == 'agents': return self.agents(key)
        if page == 'proxy': return self.proxy(key)
        if page == 'profile': return self.profile(key)
        if page == 'key': return self.key(key)

    def environment(self, key):
        from tiancheng_mcp.execution_environment import EnvironmentPolicy, validate_names, normalize_name
        from tiancheng_mcp.environment_routing import RoutingPolicy, source_names
        if key in ('6','7','9'):
            def routing_change(current):
                doc=RoutingPolicy.parse(current).document()
                if key=='9':
                    doc['credential_sources']=list(source_names([s.strip() for s in input(
                        '凭据来源顺序（process,dotenv,windows_user；逗号分隔）：').split(',')]))
                else:
                    name=validate_names([input('变量名（仅名称）：').strip()])[0]
                    doc['rules']=[r for r in doc['rules'] if normalize_name(r['name'])!=normalize_name(name)]
                    if key=='6':
                        sources=[s.strip() for s in input('取值来源顺序，逗号分隔：').split(',')]
                        mcp=input('进入 MCP 环境？yes / no：').strip()
                        if mcp not in ('yes','no'): raise ValueError('MCP 目标必须为 yes 或 no')
                        from tiancheng_mcp.agent_profile_admin import declared_names
                        _,_,registered,_,_=self.profile_admin()._state()
                        names=declared_names(registered)
                        print('已注册 Agent profile：'+', '.join(sorted(names))+'；新增请到 E → 8。')
                        profiles=[p.strip() for p in input('Agent profile，逗号分隔，留空不注入 Agent：').split(',') if p.strip()]
                        if set(profiles)-names: raise TuiError('目标未注册；请先到 E → 8 新增 Agent profile。')
                        doc['rules'].append({'name':name,'sources':sources,
                            'targets':{'mcp':mcp=='yes','agent_profiles':profiles}})
                return RoutingPolicy.parse(doc).document()
            self.local_edit('environmentRouting',routing_change,RoutingPolicy.parse)
            return
        def change(current):
            doc = EnvironmentPolicy.parse(current).document()
            if key == '1':
                doc['mode'] = input('minimal / basic / inherit：').strip()
                if doc['mode']=='inherit' and not self.confirm('继承宿主环境需要额外确认。','INHERIT'): return None
            elif key == '8':
                if not self.confirm('恢复基础环境。','RESET'): return None
                doc = {'mode':'basic','allow':[],'deny':[]}
            else:
                name = validate_names([input('变量名（仅名称）：').strip()])[0]
                field = 'allow' if key in ('2','3') else 'deny'
                doc[field] = [v for v in doc[field] if normalize_name(v)!=normalize_name(name)]
                if key in ('2','4'): doc[field].append(name)
            return EnvironmentPolicy.parse(doc).document()
        self.local_edit('executionEnvironment', change, EnvironmentPolicy.parse)

    def media(self, key):
        from tiancheng_mcp.media_config import MediaSettings
        def change(current):
            doc = MediaSettings.parse(current).document()
            if key in ('1','2'):
                value = input('on / off：').strip()
                if value not in ('on','off'): raise ValueError('on/off required')
                doc['images' if key=='1' else 'exports'] = value=='on'
            elif key == '4':
                group = input('defaults 默认值 / maximum 部署上限：').strip()
                field = input('seconds/source_bytes/pixels/preview_bytes/original_bytes/edge：').strip()
                if group not in ('defaults','maximum') or field not in doc['image_limits']['defaults']:
                    raise ValueError('Unknown image budget field')
                doc['image_limits'][group][field] = json.loads(input('新的正数值（字节单位 bytes）：'))
            else:
                mode = input('off / direct（Linux 附件下载）：').strip()
                if mode not in ('off','direct'): raise ValueError('Linux supports off/direct')
                hosts = input('精确允许主机，逗号分隔（留空保留现值）：').strip()
                doc['attachments'] = {'mode':mode,'hosts': [v.strip() for v in hosts.split(',') if v.strip()]
                                      if hosts else doc['attachments']['hosts']}
            return MediaSettings.parse(doc).document()
        self.local_edit('media', change, MediaSettings.parse)

    def proxy(self, key):
        from tiancheng_mcp.proxy import ProxySettings
        # ProxySettings validates from a file, so validate a private temporary
        # candidate without writing the live launcher document.
        def validate(document):
            import tempfile
            from tiancheng_mcp.execution_paths import private_directory
            private_directory(self.admin.state)
            fd, name = tempfile.mkstemp(dir=self.admin.state, suffix='.json')
            try:
                with os.fdopen(fd,'w') as stream: json.dump({'proxy':document},stream)
                ProxySettings.load(Path(name),Path(name),{})
            finally: Path(name).unlink(missing_ok=True)
        if key == '8':
            if not self.confirm('主动访问 api.ipify.org 检测出口。','CHECK'): return
            import httpx2
            settings = ProxySettings.load(Path(self.admin.config['launcher_local_config']),Path(self.admin.config['launcher_local_config']))
            proxy = settings.values.get('https')
            with httpx2.Client(proxy=proxy or None, timeout=8, trust_env=False) as client:
                response = client.get('https://api.ipify.org?format=json'); response.raise_for_status()
                print(clean(response.text[:200]))
            return
        def change(doc):
            field = {'1':'http','2':'https','3':'noProxy','4':'agent','5':'http','6':'https','7':'noProxy'}[key]
            doc[field] = '' if key in ('5','6','7') else (getpass.getpass('代理 URL（隐藏）：') if key in ('1','2') else input('off/selective/always：' if key=='4' else 'NO_PROXY：').strip())
            return doc
        self.local_edit('proxy', change, validate)

    def profile(self, key):
        # One managed runtime per configuration; profile selection must not
        # silently switch an unrelated runtime or drop capability flags.
        before = self.config_path.read_bytes()
        doc = json.loads(before.decode('utf-8-sig'))
        if key in ('1','2','3'):
            print('当前配置管理一个 Linux runtime；修改 Profile 和 Tunnel ID 不创建云端 Tunnel。')
            doc['profile'] = input(f"Profile [{doc.get('profile','formal')}]：").strip() or doc.get('profile','formal')
            if key in ('1','3'):
                doc['tunnel_id'] = input('已有 Tunnel ID：').strip()
        else:
            caps = copy.deepcopy(doc.get('capabilities', {}))
            if not caps:
                raise TuiError('先完成管理器迁移，明确原能力；禁止猜测或清空现有模式')
            if key in ('4','5','6','7'):
                caps.update(allow_exec=key in ('5','7'),allow_external_grants=key in ('6','7'))
            elif key in ('8','9'): caps['allow_policy_hot_reload'] = key=='8'
            else: return
            print(json.dumps(caps,ensure_ascii=True,indent=2))
            if any(caps.values()) and not self.confirm('权限模式变化需要明确确认。','ALLOW'): return
            doc['capabilities'] = caps
        if self.save_document(self.config_path,before,doc,'profile / capabilities',self.validate_runtime):
            self.admin.config = doc

    def validate_runtime(self, doc):
        for field in ('python','client'):
            executable=Path(doc[field])
            if not executable.is_file() or not os.access(executable,os.X_OK):
                raise TuiError('程序路径必须指向可执行的原生文件；未保存。')
        import runpy
        module = runpy.run_path(str(Path(__file__).with_name('linux_tunnel_runtime.py')))
        import tempfile
        fd, name = tempfile.mkstemp(dir=self.config_path.parent,suffix='.json')
        try:
            with os.fdopen(fd,'w') as stream: json.dump(doc,stream)
            module['_load_config'](Path(name))
            module['_command'](doc,'connect')
        finally: Path(name).unlink(missing_ok=True)

    def settings(self):
        before = self.config_path.read_bytes(); doc = json.loads(before.decode('utf-8-sig'))
        print('保持不变请留空；不会改工作区、白名单或服务开关。')
        for field in ('python','client'):
            value = input(field+' 绝对路径（留空保留）：').strip()
            if value: doc[field]=value
        if self.save_document(self.config_path,before,doc,'runtime executable paths',self.validate_runtime):
            self.admin.config=doc

    def key(self, key):
        from tiancheng_mcp.execution_paths import checked_path, private_directory, private_open, validate_private
        path = checked_path(Path(self.admin.config['key_file']))
        if key == '1':
            validate_private(path)
            import runpy
            module = runpy.run_path(str(Path(__file__).with_name('linux_tunnel_runtime.py')))
            module['_load_key'](path)
            print('Key 文件格式和私有权限有效；未显示值。'); return
        before = path.read_bytes() if path.exists() else None
        value = getpass.getpass('新的运行 Key（隐藏）：') if key == '2' else ''
        if key not in ('2','4'): return
        if key=='2' and (not value or any(c.isspace() for c in value)): raise ValueError('invalid key')
        # A private temporary file is atomically replaced. Credential values
        # never enter receipts, argv, displayed summaries or exception output.
        if path.exists(): validate_private(path)
        self.save_bytes(path,before,('CONTROL_PLANE_API_KEY='+value+'\n').encode() if value else b'',
                        'save private key' if value else 'clear private key','SAVE KEY' if value else 'DELETE')

    def commands(self, key):
        from tiancheng_mcp.command_policy import CommandPolicy
        from tiancheng_mcp.command_policy_admin import read_document, command_name, disabled_name
        from tiancheng_mcp.command_policy import _unique_pairs
        from tiancheng_mcp.command_discovery import discover_exec_commands
        from tiancheng_mcp.environment_admin import read_local
        local = read_local(Path(self.admin.config['launcher_local_config']))
        path = Path(local.get('commandPolicyPath',Path(self.admin.config['runtime_root'])/'config/tiancheng-mcp/command-policy.local.json'))
        if not path.is_absolute(): raise ValueError('command policy must be absolute')
        before = path.read_bytes() if path.exists() else None
        policy = CommandPolicy.load(path,self.admin.workspace)
        doc = read_document(path,self.admin.workspace,optional=True)
        if key=='1': doc['preset']=input('minimal / balanced / elevated / unrestricted：').strip()
        elif key in ('2','3'):
            alias = command_name(input('命令别名：').strip())
            rule = {'builtin':input('内置命令：').strip(),'arguments':'any'} if key=='2' else json.loads(getpass.getpass('规则 JSON（隐藏）：'),object_pairs_hook=_unique_pairs)
            doc.setdefault('add',{})[alias]=rule
        elif key in ('4','5'):
            alias = disabled_name(input('命令名：').strip())
            doc['disable']=[v for v in doc.get('disable',[]) if disabled_name(v)!=alias]
            if key=='4': doc['disable'].append(alias)
        elif key=='6':
            alias = command_name(input('本机添加的命令名：').strip())
            doc['add']={k:v for k,v in doc.get('add',{}).items() if command_name(k)!=alias}
        elif key=='8':
            if not self.confirm('恢复默认命令策略。','RESET'): return
            doc={'schema_version':1}
        else: return
        def validate(candidate):
            import tempfile
            fd,name=tempfile.mkstemp(dir=self.config_path.parent,suffix='.json')
            try:
                with os.fdopen(fd,'w') as stream: json.dump(candidate,stream)
                CommandPolicy.load(Path(name),self.admin.workspace).resolve(discover_exec_commands(self.admin.workspace),self.admin.workspace)
            finally: Path(name).unlink(missing_ok=True)
        self.save_document(path,before,doc,'command policy',validate)

    def agents(self, key):
        from tiancheng_mcp.agent_sources import AgentSourcePolicy
        from tiancheng_mcp import agent_admin
        path = Path(self.admin.config['agent_sources'])
        catalog = Path(self.admin.config['agent_catalog'])
        before = path.read_bytes() if path.exists() else None
        doc = AgentSourcePolicy.load(path).to_payload()
        if key=='1':
            doc['sources'].append({'source_id':input('来源 ID：').strip(),'provider':input('provider：').strip(),
                'root':input('原生来源绝对路径：').strip(),'enabled':True,'mode':'catalog-read'})
        elif key in ('2','3'):
            for source in doc['sources']: print(clean(source['source_id']))
            identity = input('来源 ID：').strip()
            source = next(s for s in doc['sources'] if s['source_id']==identity)
            if key=='2': source['enabled']=not source['enabled']
            else: doc['sources'].remove(source)
        elif key=='4':
            print(json.dumps(AgentSourcePolicy.load(path).summary(),ensure_ascii=True)); return
        elif key=='5':
            if self.confirm('仅刷新已批准来源的 metadata。','REFRESH'):
                print(clean(json.dumps(agent_admin.refresh_source(path,catalog,self.admin.workspace,input('来源 ID：').strip()))))
            return
        elif key=='6':
            state=self.admin.manager_action('status')
            if state.get('process_running') is not False: raise RuntimeError('先确认实例已停止再重建')
            if self.confirm('重建索引并保留旧库备份。','REBUILD'):
                print(clean(json.dumps(agent_admin.rebuild_catalog(path,catalog,self.admin.workspace))))
            return
        elif key=='7':
            if self.confirm('真实 smoke 会调用原生 Agent 并消耗模型额度。','SMOKE'):
                print(clean(json.dumps(agent_admin.run_agent_smoke(self.admin.workspace,profile=input('smoke profile：').strip()))))
            return
        else: return
        self.save_document(path,before,doc,'agent source metadata',lambda candidate:AgentSourcePolicy.from_payload(candidate,config_path=path))


def run(admin, config_path, page='main', *, text=False):
    import locale
    locale.setlocale(locale.LC_ALL, '')
    if text or os.environ.get('TERM') in (None, '', 'dumb'):
        return Controller(admin, config_path, TextTerminal()).run(page)
    try:
        import curses
        screen = curses.initscr()
    except Exception as exc:
        # Initialization only; never rerun a business action after an error.
        print('终端不支持全屏界面（'+type(exc).__name__+'），使用兼容文本模式。')
        return Controller(admin, config_path, TextTerminal()).run(page)
    try:
        curses.noecho(); curses.cbreak()
        return Controller(admin, config_path, Terminal(screen,curses)).run(page)
    finally:
        screen.keypad(False); curses.nocbreak(); curses.echo(); curses.endwin()
