// 顶栏的搜索入口、命令面板、全局快捷键、最近访问，以及「多久前更新」。

import {get} from './api.js';
import {fill, h, keycap as key, panel, toast} from './ui.js';
import {canWrite, editItem, editVersion, flags, hooks, manages, session, stageTag, statusTag} from './parts.js';
import {icon} from './icons.js';
import {appearanceDialog, isDark, toggleTheme, currentLook, toggleLook} from './appearance.js';

// 地址、名字、图标、先按 G 再按的那个键。导航和命令面板共用这一份。
export const PAGES = [
  ['#/', '工作台', 'home', 'H'], ['#/versions', '版本', 'versions', 'V'], ['#/items', '工作项', 'items', 'I'], ['#/issues', '问题', 'issues', 'B'],
  ['#/pipelines', '管线', 'pipelines', 'P'], ['#/skills', '技能库', 'skills', 'S'], ['#/members', '成员', 'members', 'M'],
  ['#/connect', '接入 Agent', 'connect', 'A'],
];

const mac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
const MOD = mac ? '⌘' : 'Ctrl';
const go = address => () => { location.hash = address; };

// ---- 新建和换深浅

let createButton = null;
let opening = false;

// 新建工作项的表单要先取版本、技能、管线和标签，取齐才弹出来；等的时候让顶栏的按钮显示在忙，取不到就说明原因。
export async function newItem(preset = {}) {
  if (opening) return;
  opening = true;
  createButton?.setAttribute('aria-busy', 'true');
  const ready = () => createButton?.removeAttribute('aria-busy');
  try {
    const made = await editItem(null, {...preset, ready});
    if (made) {
      hooks.changed();
      hooks.open(made.id);
    }
  } catch (error) {
    toast(error.message, true);
  } finally {
    ready();
    opening = false;
  }
}

async function newVersion() {
  const made = await editVersion();
  if (made) location.hash = '#/versions/' + encodeURIComponent(made.version.id);
}

let themeButton = null;

function drawTheme() {
  if (!themeButton) return;
  const dark = isDark();
  const label = dark ? '换成浅色' : '换成深色';
  fill(themeButton, icon(dark ? 'sun' : 'moon', 17));
  themeButton.title = label + '（Shift+D）';
  themeButton.setAttribute('aria-label', label);
}

async function switchTheme() {
  try {
    await toggleTheme();
  } catch (error) {
    toast(error.message, true);
  }
  drawTheme();
}

// 在「设置」里改了主题，或者系统换了深浅，按钮上的图标跟着换。
new MutationObserver(drawTheme).observe(document.documentElement, {attributes: true, attributeFilter: ['data-theme']});
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', drawTheme);

// ---- 最近访问：记在这台浏览器上，每个成员各记各的

const recentKey = () => 'aipm.recent.' + session.me.id;

function recents() {
  try {
    const list = JSON.parse(localStorage.getItem(recentKey()) || '[]');
    return Array.isArray(list) ? list.filter(entry => entry && entry.id && entry.kind) : [];
  } catch {
    return [];
  }
}

const visit = entry => (entry.kind === 'version' ? go('#/versions/' + encodeURIComponent(entry.id)) : () => hooks.open(entry.id));

let recentNode = null;

function drawRecent() {
  if (!recentNode) return;
  const list = recents();
  fill(recentNode, list.length ? [
    h('span', {class: 'rail-label'}, '最近访问'),
    list.map(entry => h('button', {
      class: 'rail-recent-row', title: `${entry.id} ${entry.title}`, 'data-focus-key': `recent-${entry.kind}-${entry.id}`,
      onclick: visit(entry),
    }, h('span', {class: 'rail-recent-id'}, entry.id), h('span', {class: 'rail-recent-title'}, entry.title || entry.id))),
  ] : null);
}

hooks.seen = entry => {
  if (!session.me || !entry.id) return;
  const list = recents();
  const first = list[0];
  if (first && first.kind === entry.kind && first.id === entry.id && first.title === entry.title) return;
  const next = [{kind: entry.kind, id: entry.id, title: entry.title || ''},
    ...list.filter(other => !(other.kind === entry.kind && other.id === entry.id))].slice(0, 5);
  try {
    localStorage.setItem(recentKey(), JSON.stringify(next));
  } catch {
    return; // 浏览器禁用了本地存储时就不记。
  }
  drawRecent();
};

export function recentList() {
  recentNode = h('div', {class: 'rail-recent'});
  drawRecent();
  return recentNode;
}

// ---- 多久前更新：平台连不上或者很久没取到数时，换成琥珀色提醒眼前的内容可能旧了

let pulseNode = null;
let lastOk = 0;
let failing = false;

function drawPulse() {
  if (!pulseNode) return;
  pulseNode.hidden = !lastOk && !failing;
  const seconds = lastOk ? Math.max(0, Math.round((Date.now() - lastOk) / 1000)) : 0;
  const stale = failing || seconds >= 90;
  pulseNode.classList.toggle('stale', stale);
  pulseNode.textContent = stale
    ? (lastOk && seconds >= 60 ? `已 ${Math.floor(seconds / 60)} 分钟没更新` : '没连上平台，稍后重试')
    : seconds < 10 ? '刚刚更新' : seconds < 60 ? `${Math.floor(seconds / 10) * 10} 秒前更新` : '1 分钟前更新';
}

export function beat(ok) {
  if (ok) lastOk = Date.now();
  failing = !ok;
  drawPulse();
}

setInterval(drawPulse, 5000);

// ---- 顶栏上的几样

export function barTools({refresh}) {
  createButton = canWrite()
    ? h('button', {class: 'btn primary bar-create', title: '新建工作项（C）', onclick: () => newItem()},
      icon('plus', 16), h('span', null, '新建工作项'), key('C'))
    : null;
  themeButton = h('button', {class: 'btn bar-icon', onclick: switchTheme});
  drawTheme();
  pulseNode = h('button', {class: 'bar-pulse', title: '点一下立即刷新', onclick: refresh});
  drawPulse();
  const search = h('button', {
    class: 'bar-search', title: `搜索与命令（${MOD}+K）`, 'aria-haspopup': 'dialog', onclick: () => openPalette(),
  }, icon('search', 16), h('span', null, '搜索工作项、成员、版本、技能，或输入命令'), key(MOD + ' K'));
  return {search, pulse: pulseNode, create: createButton, theme: themeButton};
}

// 退出登录时把这一位成员的东西都放下。
export function resetBar() {
  palette?.close();
  createButton = null;
  themeButton = null;
  pulseNode = null;
  recentNode = null;
  lastOk = 0;
  failing = false;
}

// ---- 快捷键一览

function shortcutsHelp() {
  const line = (keys, text) => h('li', null, h('span', {class: 'keys-combo'}, keys.map(key)), h('span', {class: 'grow'}, text));
  panel('快捷键').append(h('ul', {class: 'list keys-list'},
    line([MOD, 'K'], '搜索工作项、成员、版本、技能，或执行命令'),
    line(['/'], '同上'),
    canWrite() ? line(['C'], '新建工作项') : null,
    manages() ? line(['Shift', 'C'], '新建版本') : null,
    PAGES.map(([, label, , letter]) => line(['G', letter], '去' + label)),
    line(['Shift', 'D'], '换深色 / 浅色'),
    line(['Esc'], '关掉抽屉或对话框'),
    line(['?'], '打开这张表')),
    h('div', {class: 'small muted'}, '在输入框里打字时，除了 ' + MOD + '+K 都不生效。'));
}

const commands = () => [
  canWrite() ? {lead: '命令', title: '新建工作项', keys: ['C'], run: () => newItem()} : null,
  manages() ? {lead: '命令', title: '新建版本', keys: ['Shift', 'C'], run: newVersion} : null,
  {lead: '命令', title: '换深色 / 浅色', keys: ['Shift', 'D'], run: switchTheme},
  {lead: '命令', title: currentLook() === 'next' ? '换回经典界面' : '换到新版界面', run: toggleLook},
  {lead: '命令', title: '界面设置', run: appearanceDialog},
  {lead: '命令', title: '查看全部快捷键', keys: ['?'], run: shortcutsHelp},
].filter(Boolean);

// ---- 命令面板

let palette = null;

export function openPalette(text = '') {
  if (palette || !session.me || document.querySelector('dialog[open]')) return;
  let entries = [];
  let active = 0;
  let serial = 0;
  let timer = 0;
  let waiting = false; // 结果还没回来
  let enter = false; // 结果回来之前就按了回车
  const cache = {};

  // 用普通文本框：搜索框按 Esc 会先清空自己，面板却不关。
  const input = h('input', {
    type: 'text', inputMode: 'search', placeholder: '搜索工作项、成员、版本、技能，或输入命令', autocomplete: 'off', value: text,
    role: 'combobox', 'aria-expanded': 'true', 'aria-controls': 'palette-list', 'aria-autocomplete': 'list',
    'aria-label': '搜索或输入命令',
  });
  const list = h('div', {class: 'palette-list', id: 'palette-list', role: 'listbox', 'aria-label': '结果'});
  const state = h('span', {class: 'palette-state'});

  function mark() {
    list.querySelectorAll('[role="option"]').forEach((node, index) => node.setAttribute('aria-selected', String(index === active)));
    const current = list.querySelector('#palette-option-' + active);
    if (current) {
      input.setAttribute('aria-activedescendant', current.id);
      current.scrollIntoView({block: 'nearest'});
    } else {
      input.removeAttribute('aria-activedescendant');
    }
  }

  function run(entry) {
    dialog.close();
    entry.run();
  }

  const option = (entry, index) => h('div', {
    class: 'palette-row', id: 'palette-option-' + index, role: 'option', 'aria-selected': 'false',
    onpointermove: () => {
      if (active === index) return;
      active = index;
      mark();
    },
    onclick: () => run(entry),
  },
    // 等宽字只给编号；「页面」「命令」「技能」这些类别用正文字体。
    h('span', {class: entry.code ? 'palette-lead' : 'palette-lead word'}, entry.lead),
    h('span', {class: 'palette-title'}, entry.title, entry.sub ? h('span', {class: 'palette-sub'}, entry.sub) : null),
    entry.meta ? h('span', {class: 'palette-meta'}, entry.meta) : null,
    entry.keys ? h('span', {class: 'palette-keys'}, entry.keys.map(key)) : null);

  function show(sections) {
    entries = sections.flatMap(section => section.rows);
    active = Math.min(active, Math.max(entries.length - 1, 0));
    let index = 0;
    fill(list, sections.filter(section => section.rows.length).map(section => [
      h('div', {class: 'palette-group', role: 'presentation'}, section.label),
      section.rows.map(entry => option(entry, index++)),
    ]));
    mark();
  }

  const jumps = () => PAGES.map(([address, label, , letter]) => ({lead: '页面', title: label, keys: ['G', letter], run: go(address)}));

  const resting = () => [
    {label: '最近访问', rows: recents().map(entry => ({code: true, lead: entry.id, title: entry.title || entry.id, run: visit(entry)}))},
    {label: '跳转', rows: jumps()},
    {label: '命令', rows: commands()},
  ];

  async function find(wanted) {
    const turn = ++serial;
    const lower = wanted.toLowerCase();
    const hit = value => (value || '').toLowerCase().includes(lower);
    // 版本和技能不多，打开面板后各取一次，之后在这里比对；工作项交给平台按词去找。
    cache.versions ||= get('/versions').catch(() => []);
    cache.skills ||= get('/skills').then(library => library.skills || [], () => []);
    // 人名在已有的成员名单里比对；对上的前两位，再把各自手上没做完的工作项取回来列在下面。
    const people = (session.members || []).filter(member => hit(member.name) || hit(member.id))
      .sort((a, b) => (b.active !== false) - (a.active !== false)).slice(0, 4);
    const inHand = ['todo', 'doing', 'reviewing'];
    const [items, versions, skills, ...theirs] = await Promise.all([
      get('/items', {q: wanted, limit: 8}).catch(() => null), cache.versions, cache.skills,
      ...people.slice(0, 2).map(member => get('/items', {assignee: member.id, status: inHand, limit: 6}).catch(() => [])),
    ]);
    if (turn !== serial || !dialog.open) return;
    const listed = new Set((items || []).map(item => item.id));
    const found = [
      {label: '成员', rows: people.map(member => ({
        lead: '成员', title: member.name, sub: '看这位成员没做完的工作项',
        run: go('#/items?assignee=' + encodeURIComponent(member.id)),
      }))},
      ...people.slice(0, 2).map((member, at) => ({
        label: member.name + ' 手上的工作项',
        rows: theirs[at].filter(item => !listed.has(item.id)).map(item => ({
          code: true, lead: item.id, title: item.title, meta: [statusTag(item), flags(item).slice(0, 1)],
          run: () => hooks.open(item.id),
        })),
      })),
      {label: '工作项', rows: (items || []).map(item => ({
        code: true, lead: item.id, title: item.title, meta: [statusTag(item), flags(item).slice(0, 1)],
        run: () => hooks.open(item.id),
      }))},
      {label: '版本', rows: versions.filter(version => hit(version.label) || hit(version.id)).slice(0, 5).map(version => ({
        code: true, lead: version.id, title: version.label, meta: stageTag(version),
        run: go('#/versions/' + encodeURIComponent(version.id)),
      }))},
      {label: '技能', rows: skills.filter(skill => hit(skill.name) || hit(skill.description)).slice(0, 5).map(skill => ({
        lead: '技能', title: skill.name, sub: skill.description, run: go('#/skills/' + encodeURIComponent(skill.name)),
      }))},
      {label: '跳转', rows: jumps().filter(entry => hit(entry.title))},
    ];
    const total = found.reduce((sum, section) => sum + section.rows.length, 0);
    show([...found, {label: '命令', rows: [
      ...commands().filter(entry => hit(entry.title)),
      {lead: '命令', title: `新建工作项「${wanted}」`, run: () => newItem({title: wanted})},
      {lead: '命令', title: `在工作项页筛选「${wanted}」`, run: go('#/items?q=' + encodeURIComponent(wanted) + '&status=all')},
    ]}]);
    state.textContent = items ? (total ? `${total} 条结果` : `没有找到「${wanted}」`) : '工作项没搜成，稍后再试';
    waiting = false;
    if (enter && entries[active]) run(entries[active]);
  }

  function ask() {
    clearTimeout(timer);
    const wanted = input.value.trim();
    active = 0;
    enter = false;
    if (!wanted) {
      serial++;
      waiting = false;
      state.textContent = '';
      show(resting());
      return;
    }
    waiting = true;
    state.textContent = '搜索中…';
    timer = setTimeout(() => find(wanted), 160);
  }

  // 用输入法打中文时，拼音还没选成字之前不搜、也不拿回车当确认。
  input.addEventListener('input', event => {
    if (!event.isComposing) ask();
  });
  input.addEventListener('compositionend', ask);
  input.addEventListener('keydown', event => {
    if (event.isComposing || event.keyCode === 229) return;
    const step = {ArrowDown: 1, ArrowUp: -1}[event.key];
    if (step && entries.length) {
      event.preventDefault();
      active = (active + step + entries.length) % entries.length;
      mark();
    } else if (event.key === 'Enter') {
      event.preventDefault();
      if (waiting) enter = true;
      else if (entries[active]) run(entries[active]);
    }
  });

  const dialog = h('dialog', {
    class: 'palette', 'aria-label': '搜索与命令',
    onclose: () => {
      clearTimeout(timer);
      serial++;
      dialog.remove();
      palette = null;
    },
    onclick: event => {
      if (event.target === dialog) dialog.close(); // 点在面板外面
    },
  },
    h('label', {class: 'palette-input'}, icon('search', 18), input, key('Esc')),
    list,
    h('div', {class: 'palette-foot'},
      h('span', null, key('↑'), key('↓'), '选择'), h('span', null, key('Enter'), '打开'),
      h('span', null, key('?'), '全部快捷键'), state));
  palette = dialog;
  document.body.append(dialog);
  dialog.showModal();
  ask();
}

// ---- 全局快捷键

const typing = target => target instanceof HTMLElement
  && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName));
let chord = 0; // 按下 G 的时刻；接着的那个键在一秒多之内才算数

window.addEventListener('keydown', event => {
  if (!session.me || event.defaultPrevented || event.isComposing) return;
  const mod = event.metaKey || event.ctrlKey;
  if (mod && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    if (palette) palette.close();
    else openPalette();
    return;
  }
  if (mod || event.altKey || typing(event.target) || document.querySelector('dialog[open]')) return;
  const pressed = event.key.toLowerCase();
  if (chord && Date.now() - chord < 1200) {
    chord = 0;
    const target = PAGES.find(([, , , letter]) => letter.toLowerCase() === pressed);
    if (target) {
      event.preventDefault();
      location.hash = target[0];
    }
    return;
  }
  chord = 0;
  const action = event.shiftKey
    // 问号在多数键盘上是 Shift+/；有的环境报上来的是「/」加 Shift，有的不带 Shift 直接报「?」，全部兼容。
    ? {c: manages() ? newVersion : null, d: switchTheme, '?': shortcutsHelp, '/': shortcutsHelp}[pressed]
    : {g: () => { chord = Date.now(); }, '/': () => openPalette(), c: canWrite() ? () => newItem() : null, '?': shortcutsHelp}[pressed];
  if (!action) return;
  event.preventDefault();
  action();
});
