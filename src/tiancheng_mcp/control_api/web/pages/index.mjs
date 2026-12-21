// The five top-level pages and their actions.

import { actions as connectActions, connect } from './connect.mjs';
import { actions as launchActions } from './launches.mjs';
import { actions as homeActions, home } from './home.mjs';
import { actions as presetActions, presets } from './presets.mjs';
import { actions as requestActions, requests } from './requests.mjs';
import { actions as settingActions, settings } from './settings.mjs';

export const NAV = [
  ['home', 'home', '工作台'], ['connect', 'link', '连接与启动'], ['presets', 'shield', '权限预设'],
  ['requests', 'list', '请求与日志'], ['settings', 'gear', '设置'],
];
export const PAGES = { home, connect, presets, requests, settings };
export const ACTIONS = { ...homeActions, ...connectActions, ...presetActions, ...requestActions, ...launchActions, ...settingActions };
