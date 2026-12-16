// 启动：登录、导航、按地址切换页面、工作项抽屉、定时刷新。

import {get, remember, token, whenSignedOut} from './api.js';
import {copy, fill, h, keycap} from './ui.js';
import {canWrite, hooks, loadMembers, loadTags, manages, platformName, session} from './parts.js';
import {clearImageCache, itemView} from './item.js';
import * as views from './views.js';
import {icon, shieldDrawing, shieldMark} from './icons.js';
import {applyAppearance, appearanceDialog, readLocalAppearance} from './appearance.js';
import {PAGES, barTools, beat, recentList, resetBar} from './command.js';
import {pendingCount} from './desk.js';
import {issuesPage, openIssueCount} from './issues.js';

const root = document.getElementById('app');
const REFRESH_EVERY = 20000;

let platformLoaded = false;
async function loadPlatform() {
  if (platformLoaded) return;
  platformLoaded = true;
  try {
    const response = await fetch('/health', {cache: 'no-store'});
    if (!response.ok) return;
    const info = await response.json();
    if (info && typeof info === 'object') {
      session.platform = {
        name: String(info.name || '').trim() || 'AIPM 研发平台',
        itemPrefix: String(info.item_prefix || '').trim() || 'TASK',
        vcs: String(info.vcs || '').trim(),
      };
    }
  } catch {
    // 读取失败时保留默认品牌配置，不阻塞登录与渲染。
  }
}

const ROUTES = [
  [/^\/?$/, 'home', () => views.dashboard()],
  [/^\/versions$/, 'versions', () => views.versions()],
  [/^\/versions\/([^/]+)$/, 'versions', id => views.versionView(id)],
  [/^\/items$/, 'items', () => views.items()],
  [/^\/items\/([^/]+)$/, 'items', id => views.itemPage(id)],
  [/^\/issues$/, 'issues', () => issuesPage()],
  [/^\/pipelines(?:\/([^/]+))?$/, 'pipelines', id => views.pipelines(id)],
  [/^\/skills(?:\/([^/]+))?$/, 'skills', name => views.skills(name)],
  [/^\/members$/, 'members', () => views.members()],
  [/^\/connect$/, 'connect', () => views.connect()],
];
const NAV = PAGES.map(([href, label, name]) => [href, label, name]);

let current = null; // 当前页面
let pending = 0; // 等着这位成员处理的工作项有几件：写在导航角标和浏览器标题上
let pulsed = false; // 本次登录是否已至少拉取过一次总览角标
let badge = null;
let issueBadge = null; // 导航「问题」旁边：还没解决的有几个
let drawer = null; // 打开着的工作项抽屉
let main = null;
let links = [];
let rail = null;
let menu = null;
let sectionName = null;

function brand(home = false) {
  const full = platformName();
  let title = 'AIPM Hub';
  let sub = '研发平台';
  if (full !== 'AIPM 研发平台') {
    if (full.endsWith('研发平台') && full.length > 4) {
      title = full.slice(0, -4).trim() || 'AIPM Hub';
      sub = '研发平台';
    } else {
      title = full;
      sub = 'AIPM Hub';
    }
  }
  return h(home ? 'a' : 'div', {
    class: 'shell-brand', href: home ? '#/' : null, 'aria-label': full,
    onclick: home ? () => setMenu(false) : null,
  }, shieldMark(), h('span', {class: 'brand-name'}, h('strong', null, title), h('span', null, sub)));
}

function setMenu(open, restore = false) {
  if (!menu || !rail) return;
  rail.classList.toggle('menu-open', open);
  menu.setAttribute('aria-expanded', String(open));
  if (restore) menu.focus({preventScroll: true});
}

// ---- 抽屉

// 开抽屉时地址栏换成这个工作项的地址（可以直接发给别人），并在历史里多记一步，这样按「后退」是收抽屉。
// 自己关掉抽屉（settle）时把多记的那一步退回去；leaving 记着退回去该到的地址，那次地址变化不用重画页面。
let leaving = null;

function closeDrawer(restore = true, settle = true) {
  if (!drawer) return;
  const {back, opener, pushed, address, under} = drawer;
  back.remove();
  drawer = null;
  if (settle && pushed && location.hash === address) {
    leaving = under;
    history.back();
  }
  root.inert = false;
  document.body.style.overflow = '';
  if (restore) {
    // 背后的工作台可能已静默刷新，回到同一项的新按钮。
    let target = opener;
    if (!target?.isConnected && opener?.dataset.focusKey) {
      target = [...root.querySelectorAll('[data-focus-key]')].find(node => node.dataset.focusKey === opener.dataset.focusKey);
    }
    (target?.isConnected && target !== document.body ? target : main)?.focus({preventScroll: true});
  }
}

// 从清单（待办、表格、看板、执行席）里点开工作项时，记下那份清单在页面上的顺序：
// 抽屉的工具条上可以按它换上一项、下一项，不用关了再点。
let walk = null; // {list: 这一趟的编号, at: 现在看到第几个}
const ITEM_CODE = /^[A-Z]{1,8}-\d+$/;

function listAround(node, id) {
  const place = node?.closest?.('.q-scroll, .items-tbl-wrap, .issue-table, .board, .relay-seats, .tbl-wrap, .list');
  if (!place) return null;
  const prefix = id.split('-')[0] + '-';
  const seen = [];
  for (const cell of place.querySelectorAll('.q-code, .id, .relay-id')) {
    const text = cell.textContent.trim();
    if (ITEM_CODE.test(text) && text.startsWith(prefix) && !seen.includes(text)) seen.push(text);
  }
  return seen.length > 1 && seen.includes(id) ? seen : null;
}

function stepItem(delta) {
  const next = walk && walk.list[walk.at + delta];
  if (next) openItem(next, true);
}

function stepper() {
  if (!walk) return null;
  const {list, at} = walk;
  const go = (delta, label, letter) => h('button', {
    class: delta < 0 ? 'btn ghost drawer-step-go back' : 'btn ghost drawer-step-go', disabled: !list[at + delta],
    title: `${label}（${letter}）`, 'aria-label': list[at + delta] ? `${label} ${list[at + delta]}` : label,
    onclick: () => stepItem(delta),
  }, delta < 0 ? icon('chevron', 14) : null, h('span', null, label), keycap(letter), delta > 0 ? icon('chevron', 14) : null);
  return h('div', {class: 'drawer-step', role: 'group', 'aria-label': '在清单里逐项查看'},
    go(-1, '上一项', 'K'),
    h('span', {class: 'drawer-step-at'}, h('b', null, at + 1), ' / ' + list.length),
    go(1, '下一项', 'J'));
}

function restoreDrawer(frame) {
  if (!drawer) return;
  const {under, pushed} = drawer;
  drawer.back.remove();
  drawer = {...frame, under, pushed};
  if (location.hash !== frame.address) history[pushed ? 'replaceState' : 'pushState'](null, '', frame.address);
  document.body.append(frame.back);
  frame.panel.scrollTop = frame.top;
  const refocus = () => {
    const key = frame.focus?.dataset.focusKey;
    const target = frame.focus?.isConnected ? frame.focus : key && frame.panel.querySelector(`[data-focus-key="${CSS.escape(key)}"]`);
    (target || frame.dismiss).focus({preventScroll: true});
  };
  refocus();
  frame.refresh(true).then(() => {
    if (drawer === frame && document.activeElement === document.body) refocus();
  });
}

function openItem(id, stepping = false) {
  if (drawer?.id === id) return;
  const opener = drawer ? drawer.opener : document.activeElement;
  // 在抽屉里换上一项、下一项，或者点开的另一项也在这份清单里：接着走。从页面上点开的：按它所在的清单重新起头。
  const inside = !!drawer && drawer.back.contains(document.activeElement);
  if (walk && (stepping || inside) && walk.list.includes(id)) {
    walk = {list: walk.list, at: walk.list.indexOf(id)};
  } else {
    const list = drawer ? null : listAround(opener, id);
    walk = list ? {list, at: list.indexOf(id)} : null;
  }
  const previous = (!stepping && drawer) ? drawer : null;
  if (previous) {
    for (let frame = previous.previous; frame; frame = frame.previous) {
      if (frame.id === id) { restoreDrawer(frame); return; }
    }
    previous.top = previous.panel.scrollTop;
    previous.focus = document.activeElement;
  }
  // 抽屉里再点开另一项：底下还是原来那一页，历史里也还是只多那一步。
  const under = drawer ? drawer.under : location.hash;
  let pushed = drawer ? drawer.pushed : false;
  closeDrawer(false, false);
  const view = itemView(id);
  const address = '#/items/' + encodeURIComponent(id);
  if (location.hash !== address) {
    history[pushed ? 'replaceState' : 'pushState'](null, '', address);
    pushed = true;
  }
  const dismiss = h('button', {class: 'drawer-dismiss btn ghost', onclick: () => closeDrawer()},
    icon('close', 16), '关闭');
  const panel = h('aside', {class: 'drawer', role: 'dialog', 'aria-modal': 'true', 'aria-label': '工作项 ' + id},
    h('div', {class: 'drawer-tools'},
      h('div', {class: 'drawer-trail'},
        previous ? h('button', {
          class: 'btn ghost mini drawer-return', title: '返回 ' + previous.id + ' (Alt+←)',
          onclick: () => restoreDrawer(previous),
        }, icon('back', 15), '返回 ' + previous.id) : null,
        h('span', {class: 'id'}, id)),
      stepper(),
      h('div', {class: 'drawer-actions'},
        h('button', {
          class: 'btn ghost mini', 'aria-label': '复制工作项链接', title: '复制工作项链接',
          onclick: () => copy(location.origin + location.pathname + address, '工作项链接'),
        }, icon('link', 15), h('span', null, '复制链接')),
        h('a', {class: 'drawer-open', href: address, title: '单独打开', 'aria-label': '单独打开', onclick: event => {
          if (event.metaKey || event.ctrlKey || event.shiftKey) return; // 开到新标签页的，抽屉留着。
          event.preventDefault();
          closeDrawer(false, false);
          // 地址已经是这一项了，不会再有地址变化的通知，直接换页。
          if (location.hash === address) route();
          else location.hash = address;
        }}, icon('external', 15), h('span', null, '单独打开')),
        dismiss)),
    view.node);
  const back = h('div', {class: stepping ? 'drawer-back stepped' : 'drawer-back', onclick: event => {
    if (event.target === back) closeDrawer();
  }}, panel);
  document.body.append(back);
  root.inert = true;
  document.body.style.overflow = 'hidden';
  drawer = {id, previous, refresh: view.refresh, back, opener, panel, dismiss, address, under, pushed};
  dismiss.focus({preventScroll: true});
  view.refresh();
}

function title() {
  if (!sectionName) return;
  document.title = (pending ? `(${pending}) ` : '') + sectionName.textContent + ' · ' + platformName();
}

function applyOverview(overview) {
  const me = session.me;
  if (!me || !overview) return;
  pulsed = true;
  beat(true);
  try {
    pending = pendingCount(overview, manages(), me.id);
  } catch {
    return; // 总览的样子和预想的不一样时，角标保持原样，不影响页面。
  }
  if (badge) {
    badge.hidden = !pending;
    badge.textContent = pending > 99 ? '99+' : pending;
    const link = badge.parentNode;
    const label = pending ? `工作台，${pending} 件待处理` : '工作台';
    link.title = label;
    link.setAttribute('aria-label', label);
  }
  title();
}

// 每次刷新顺带问一次总览：数出待处理的件数，也借它知道平台还连不连得上。
// 位于工作台页面时直接复用工作台取回的总览数据（hooks.overview），不再并发发第二次 /overview。
async function pulse() {
  const me = session.me;
  if (!me) return;
  let overview;
  try {
    overview = await get('/overview');
  } catch {
    if (session.me === me) beat(false);
    return;
  }
  if (session.me !== me) return;
  applyOverview(overview);
}

function markIssues() {
  openIssueCount().then(amount => {
    if (!issueBadge) return;
    issueBadge.hidden = !amount;
    issueBadge.textContent = amount || '';
    issueBadge.title = amount ? `${amount} 个问题没解决` : '';
  });
}

function refreshAll(quiet = false) {
  const tasks = [current && current.refresh(quiet), drawer && drawer.refresh(quiet)];
  markIssues();
  if (!current?.syncsOverview) tasks.push(pulse());
  return Promise.all(tasks);
}

hooks.open = id => openItem(id);
hooks.changed = () => refreshAll();
hooks.overview = overview => applyOverview(overview);

// ---- 页面切换

// 换页后内容依次落位的动效只在这一小段时间里播；定时刷新重画内容时不再播一遍。
let entering = 0;
function enter() {
  const mark = ++entering;
  main.classList.add('entering');
  return () => setTimeout(() => {
    if (mark === entering) main.classList.remove('entering');
  }, 900);
}

function unescaped(part) {
  try {
    return part === undefined ? part : decodeURIComponent(part);
  } catch {
    return part; // 地址里有残缺的转义，按原样去查，查不到页面会说明。
  }
}

function route() {
  if (!session.me) return;
  const mobileOpen = rail && rail.classList.contains('menu-open');
  const fromDrawer = !!drawer;
  closeDrawer(false, false);
  setMenu(false);
  const [address] = location.hash.replace(/^#/, '').split('?');
  let made = null;
  let section = '';
  for (const [pattern, name, build] of ROUTES) {
    const match = pattern.exec(address);
    if (match) {
      made = build(...match.slice(1).map(unescaped));
      section = name;
      break;
    }
  }
  if (!made) {
    location.hash = '#/';
    return;
  }
  for (const [link, name] of links) {
    if (name === section) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  sectionName.textContent = NAV.find(([, , name]) => name === section)[1];
  title();
  current = made;
  const settle = enter();
  fill(main, made.node);
  if (mobileOpen || fromDrawer) main.focus({preventScroll: true});
  window.scrollTo(0, 0);
  Promise.resolve(made.refresh()).finally(settle);
  if (!pulsed && !made.syncsOverview) pulse();
}

function shell() {
  const me = session.me;
  applyAppearance(canWrite() ? me.appearance : {...me.appearance, ...readLocalAppearance(me.id)});
  root.className = 'platform-shell';
  links = NAV.map(([href, label, name]) => [h('a', {
    class: 'section-link', href, title: label, 'aria-label': label, onclick: () => {
      if (location.hash === href && rail.classList.contains('menu-open')) setMenu(false, true);
    },
  }, icon(name), h('span', null, label)), name]);
  badge = h('b', {class: 'nav-count', hidden: true});
  links[0][0].append(badge);
  issueBadge = h('b', {class: 'nav-count issue-count', hidden: true});
  links.find(([, name]) => name === 'issues')[0].append(issueBadge);
  markIssues();
  const tools = barTools({refresh: () => refreshAll()});
  main = h('main', {id: 'workspace', tabIndex: -1});
  menu = h('button', {
    class: 'rail-toggle', 'aria-controls': 'rail-menu', 'aria-expanded': 'false',
    onclick: () => setMenu(!rail.classList.contains('menu-open')),
  }, icon('menu', 18), '导航');
  rail = h('header', {class: 'side-rail'},
    h('div', {class: 'rail-head'}, brand(true), menu),
    h('div', {class: 'rail-menu', id: 'rail-menu'},
      h('nav', {class: 'rail-nav', 'aria-label': '主导航'},
        h('span', {class: 'rail-label'}, '项目'), links.slice(0, 5).map(([link]) => link),
        h('span', {class: 'rail-label'}, '团队'), links.slice(5).map(([link]) => link),
        recentList()),
      h('div', {class: 'rail-user'},
        h('span', {class: 'user-seal', 'aria-hidden': 'true'}, Array.from(me.name || me.id)[0]),
        h('div', {class: 'user-name', title: me.id}, h('strong', null, me.name), h('span', null, me.role_label)),
        h('button', {class: 'rail-exit', title: '退出登录', 'aria-label': '退出登录', onclick: () => {
          remember('');
          signIn();
        }}, icon('exit', 17)))));
  sectionName = h('strong');
  fill(root,
    h('button', {class: 'skip-nav', onclick: () => main.focus()}, '跳至主要内容'),
    rail, h('div', {class: 'workspace-bar'},
      h('div', {class: 'workspace-crumb'}, '研发平台', h('span', {'aria-hidden': 'true'}, '/'), sectionName),
      tools.search,
      h('div', {class: 'row bar-tools'}, tools.pulse, tools.create, tools.theme,
        h('span', {class: 'signed-role'}, me.role_label),
        h('button', {class: 'settings-open btn ghost', title: '界面设置', onclick: appearanceDialog},
          icon('settings', 16), h('span', null, '设置')))), main);
}

// ---- 登录

function signIn(message = '', retry = false) {
  session.me = null;
  clearImageCache();
  views.clearSkillImageCache();
  document.querySelector('.appearance-dialog[open]')?.close();
  document.querySelector('.saved-views-dialog[open]')?.close();
  applyAppearance();
  current = null;
  pulsed = false;
  closeDrawer(false);
  rail = null;
  menu = null;
  main = null;
  links = [];
  sectionName = null;
  badge = null;
  pending = 0;
  resetBar();
  document.title = '登录 · ' + platformName();
  root.className = '';
  const input = h('input', {
    id: 'access-token', type: 'password', autocomplete: 'off', required: true,
    spellcheck: false, placeholder: '粘贴个人令牌', 'aria-describedby': 'token-error token-hint',
  });
  const error = h('div', {class: 'banner bad', id: 'token-error', role: 'alert', hidden: !message}, message);
  const enter = h('button', {type: 'submit', class: 'btn primary enter-platform'}, '进入平台', icon('arrow', 18));
  const form = h('form', {class: 'signin-form', onsubmit: async event => {
    event.preventDefault();
    const value = input.value.trim();
    if (!/^[\x21-\x7e]+$/.test(value)) {
      error.hidden = false;
      error.textContent = '令牌格式不对，重新复制一次。';
      input.setAttribute('aria-invalid', 'true');
      input.focus();
      return;
    }
    enter.disabled = true;
    remember(value);
    await start();
  }}, h('h1', null, '登录研发平台'),
    h('label', {class: 'token-field', htmlFor: input.id}, '个人令牌', input), error, enter,
    h('p', {class: 'small muted signin-hint', id: 'token-hint'}, '还没有令牌？请联系管理员在「成员」页签发。'),
    retry ? h('button', {class: 'btn', onclick: start}, '重试') : null);
  fill(root, h('main', {class: 'sign-in'},
    h('div', {class: 'signin-cover'}, brand(), shieldDrawing()),
    h('div', {class: 'signin-entry'}, form)));
  input.focus({preventScroll: true});
}

async function start() {
  await loadPlatform();
  if (!token()) {
    signIn();
    return;
  }
  try {
    session.me = await get('/me');
    await Promise.all([loadMembers(), loadTags()]);
  } catch (error) {
    session.me = null;
    // 令牌无效时 whenSignedOut 已经把人带回登录页；其余是平台或数据库暂时不可用，令牌留着重试。
    if (error.status !== 401) signIn(error.message, true);
    return;
  }
  shell();
  route();
}

whenSignedOut(() => {
  remember('');
  signIn('令牌无效或已停用。');
});

window.addEventListener('hashchange', () => {
  if (leaving !== null) {
    const expected = leaving;
    leaving = null;
    if (location.hash === expected) return; // 关抽屉时自己退的那一步：底下的页面原样留着。
  }
  // 抽屉开着时按了「后退」，或点了回到底下这一页的链接：只收抽屉，页面不重画。
  if (drawer && drawer.pushed && location.hash === drawer.under) {
    closeDrawer(true, false);
    return;
  }
  route();
});
window.addEventListener('pointerdown', event => {
  if (rail && !rail.contains(event.target)) setMenu(false);
});
document.addEventListener('focusin', event => {
  if (rail && !rail.contains(event.target)) setMenu(false);
});
window.addEventListener('keydown', event => {
  if (event.defaultPrevented || document.querySelector('dialog[open]')) return;
  if (drawer?.previous && event.altKey && event.key === 'ArrowLeft') {
    event.preventDefault();
    restoreDrawer(drawer.previous);
    return;
  }
  if (event.key === 'Escape') {
    if (drawer) closeDrawer();
    else if (rail && rail.classList.contains('menu-open')) setMenu(false, true);
  }
  // 抽屉开着时 J / K 换下一项、上一项；在抽屉里打字时不管。
  const step = drawer && walk && !event.metaKey && !event.ctrlKey && !event.altKey && !event.shiftKey && !event.isComposing
    ? {j: 1, k: -1}[event.key.toLowerCase()] : 0;
  if (step) {
    const target = event.target;
    if (target instanceof HTMLElement && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return;
    event.preventDefault();
    stepItem(step);
    return;
  }
  if (event.key !== 'Tab' || !drawer) return;
  const selectors = 'button:not(:disabled), a[href], input:not(:disabled), textarea:not(:disabled), select:not(:disabled), summary, [tabindex]';
  const available = [...drawer.back.querySelectorAll(selectors)]
    .filter(node => (node.tabIndex >= 0 || node.matches('summary:not([tabindex])')) && node.getClientRects().length);
  const first = available[0];
  const last = available[available.length - 1];
  if (event.shiftKey && (document.activeElement === first || !drawer.back.contains(document.activeElement))) {
    event.preventDefault();
    last?.focus();
  } else if (!event.shiftKey && (document.activeElement === last || !drawer.back.contains(document.activeElement))) {
    event.preventDefault();
    first?.focus();
  }
});

// 别人和 Agent 的改动靠定时取数看到。正在填表或打字时不动页面。
function idle() {
  if (!session.me || document.hidden || document.querySelector('dialog[open]')) return false;
  const active = document.activeElement;
  if (active && /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName)) return false;
  return window.getSelection().isCollapsed; // 正在选文字准备复制时也不动。
}
setInterval(() => {
  if (idle()) refreshAll(true);
}, REFRESH_EVERY);
document.addEventListener('visibilitychange', () => {
  if (idle()) refreshAll(true);
});

start();
