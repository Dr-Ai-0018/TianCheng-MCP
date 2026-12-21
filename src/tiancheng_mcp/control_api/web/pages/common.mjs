// Pieces shared by several pages.

import { act, esc, ic, isReady, resourceState } from '../view.mjs';

export const pageHead = (title, text) => `<header class="page-h"><h1>${esc(title)}</h1><p>${text}</p></header>`;

// Incomplete setup only says the next start may fail: the facts already read
// (a running service, history, definitions) stay on the page under this note.
export const setupNotice = (c) => (c.boot.data.instance.setup_completed ? '' : `<div class="callout callout-warn">${ic('alert')}<div class="grow">
  <b>配置尚未完成</b>：工作区或 tunnel-client 没有配置好，下次启动可能失败。下面是控制面现在读到的状态。</div>
  <button class="btn btn-sm" ${act('openSetup')}>查看环境检查</button></div>`);

// Page head plus the bootstrap state, or null once bootstrap is readable.
export function bootGate(c, title, text) {
  return isReady(c.boot) ? null : pageHead(title, text) + resourceState(c.boot, '实例信息');
}
