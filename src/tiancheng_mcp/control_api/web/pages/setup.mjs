// 首次配置 (read only): environment checks and detected locations. Writing the
// configuration stays in tc until the prepare/commit flow is opened.

import {
  ASSESSMENTS, CHECKS, act, actionReason, esc, fmtClock, ic, isReady, pathText, pill, reasonText, stateIc, warningList, withData,
} from '../view.mjs';

const STEPS = ['环境检查', 'Tunnel', 'tunnel-client', '运行密钥', '工作区', '权限预设', '变更预览', '连接验证'];

function candidates(title, list) {
  if (!list.length) return `<div class="field"><span class="field-label">${esc(title)}</span><div class="empty small">没有候选位置。控制面目前不自动搜索磁盘，请在 tc 中填写路径。</div></div>`;
  return `<div class="field"><span class="field-label">${esc(title)}</span><div class="opt-list">${list.map((cand) => {
    const [kind, text] = ASSESSMENTS[cand.assessment] || ['unk', cand.assessment];
    return `<div class="opt opt-static">${stateIc(kind)}<div class="grow"><div class="p">${esc(pathText(cand.path))}</div>
      <div class="s">${esc(cand.origin === 'recent' ? '最近使用' : '自动探测')}${cand.note ? ` · ${esc(cand.note)}` : ''}</div></div>${pill(kind, text)}</div>`;
  }).join('')}</div></div>`;
}

// running: the service is up, so this is reached from the workbench and leads back to it.
export function setup(c, running = false) {
  const env = c.store.ensure('environment');
  const reason = actionReason(c.boot.data.capabilities.settings, 'commit');
  const head = running
    ? `<header class="page-h"><h1>环境检查</h1><p>服务仍在运行，但工作区或 tunnel-client 的配置不可用，下次启动可能失败。下面是本机环境的只读检查结果；请在 tc 中修正配置。</p>
      <button class="btn btn-sm" ${act('closeSetup')}>返回工作台</button></header>`
    : '<header class="page-h"><h1>首次配置</h1><p>工作区或 tunnel-client 还没有配置好。下面是本机环境的只读检查结果；网页暂不写入配置，请先在 tc 中完成配置，完成后这里会自动切换到工作台。</p></header>';
  return `
  ${head}
  ${running ? '' : `<div class="setup-steps">${STEPS.map((s, i) => `<span class="setup-step"><span class="n">${i + 1}</span>${esc(s)}</span>`).join('')}</div>`}
  <div class="callout">${ic('lock')}<div>配置向导的写入步骤尚未开放：${esc(reasonText(reason))}。<span class="code-ref mono">${esc(reason)}</span></div></div>
  <section class="card card-pad">
    <div class="card-h"><h3>环境检查</h3><div class="right">${isReady(env) ? `<span class="small muted">检查于 ${esc(fmtClock(env.data.observed_at))}</span>` : ''}</div></div>
    ${withData(env, '环境检查', (d) => `<div class="check-list">${d.checks.map((chk) => {
      const [kind, text] = CHECKS[chk.state] || ['unk', chk.state];
      return `<div class="check-row">${stateIc(kind)}<span class="name">${esc(chk.label)}${chk.required ? '' : ' <span class="tag">可选</span>'}</span>
        <span class="val">${esc(chk.version || text)}</span><span class="why">${esc(chk.explanation)}${chk.reason_code ? ` · ${esc(reasonText(chk.reason_code))}` : ''}</span></div>`;
    }).join('')}</div>`)}
  </section>
  ${withData(env, '候选位置', (d) => `<section class="card card-pad setup-cands">${candidates('工作区候选', d.workspace_candidates)}${candidates('tunnel-client 候选', d.tunnel_client_candidates)}</section>`)}
  ${warningList([c.boot.envelope, env.envelope])}`;
}
