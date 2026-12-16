// 各页面共用的部件：登录者和成员名单、人与 Agent 的标记、状态标签、动态时间线、版本和工作项的表单。

import {del, get, getBlob, patch, path, post} from './api.js';
import {diffViewer} from './diff.js';
import {icon} from './icons.js';
import {markdown} from './md.js';
import {ask, copy, failed, fill, fromLocalInput, fullTime, h, loading, select, since, stamp, toast, toLocalInput} from './ui.js';

export const session = {
  me: null,
  members: [],
  tags: [],
  platform: {name: 'AIPM 研发平台', itemPrefix: 'TASK', vcs: ''},
};
export const platformName = () => session.platform?.name || 'AIPM 研发平台';
export const itemPrefix = () => session.platform?.itemPrefix || 'TASK';
export const exampleItem = (n = 12) => `${itemPrefix()}-${n}`;
export const isGitSha = value => {
  const raw = String(value ?? '').trim();
  if (!/^[0-9a-fA-F]{7,64}$/.test(raw)) return false;
  return raw.length === 40 || raw.length === 64 || /[a-fA-F]/.test(raw) || raw.startsWith('0');
};
export const formatRevision = (value, {short = true} = {}) => {
  const raw = String(value ?? '').trim();
  if (isGitSha(raw)) {
    const lower = raw.toLowerCase();
    return short && lower.length > 8 ? lower.slice(0, 8) : lower;
  }
  return 'r' + raw;
};
// open 打开一个工作项；changed 在数据改动后让当前页面和抽屉重新取数；overview 共享工作台已取回的总览数据避免重复请求。由 app.js 接上。
// seen 记下刚看过的工作项或版本（{kind, id, title}），给「最近访问」用。由 command.js 接上。
export const hooks = {open() {}, changed() {}, seen() {}, overview() {}};

// 各人选的看法（卡片还是看板）记在浏览器里，下次打开还是它。记不了也照常用。
export function kept(name, fallback) {
  try {
    return localStorage.getItem('aipm.view.' + name) || fallback;
  } catch {
    return fallback;
  }
}
export function keep(name, value) {
  try {
    localStorage.setItem('aipm.view.' + name, value);
  } catch {
    // 浏览器禁用了本地存储时，这一次照常切换，只是下次不记得。
  }
}

export const manages = () => !!session.me && (session.me.role === 'admin' || session.me.role === 'manager');
export const isAdmin = () => !!session.me && session.me.role === 'admin';
export const canWrite = () => !!session.me && session.me.role !== 'viewer';

// 执行者只能改自己建的、还没交付、也没派给别人的工作项；管理者都能改。只读角色不可写。平台按同样的规则把关。
export function canEdit(item) {
  if (!canWrite() || item.status === 'live') return false;
  if (manages()) return true;
  const me = session.me.id;
  const own = item.created_by && item.created_by.id === me;
  const free = !item.assignee || item.assignee.id === me;
  return !!own && ['draft', 'todo', 'doing'].includes(item.status) && (item.status === 'draft' || free);
}

// 套用了管线的上级工作项：活都在它的步骤里，它的状态跟着步骤走，本身不认领、不勾选发布。
export const isContainer = item => !!item.pipeline_id && item.pipeline_step == null;

// 一个页面：load 取数，draw 把数据画成节点。redraw 用手上的数据重画，切页签时不必再取一次。
export function page(load, draw, paint = fill) {
  const node = h('div', {class: 'page'}, loading(6, true));
  let serial = 0;
  let data;
  let shown = '';
  const redraw = () => paint(node, draw(data, redraw));
  async function refresh(quiet = false) {
    const turn = ++serial;
    try {
      const fresh = await load();
      const text = JSON.stringify(fresh);
      if (turn !== serial || (quiet && text === shown)) return; // 没有变化就不重画，滚动位置和选中的文字都留着。
      shown = text;
      data = fresh;
      redraw();
    } catch (error) {
      if (turn === serial && !(quiet && data !== undefined)) fill(node, failed(error, () => refresh()));
    }
  }
  return {node, refresh};
}

export const table = (headings, rows) => h('div', {class: 'tbl-wrap'}, h('table', {class: 'tbl'},
  h('thead', null, h('tr', null, headings.map(heading => h('th', null, heading)))),
  h('tbody', null, rows)));

// 直接执行的动作：做完说一声，成败都让页面重新取数。
export async function act(request, done) {
  try {
    await request();
    if (done) toast(done);
  } catch (error) {
    toast(error.message, true);
  }
  hooks.changed();
}

export async function loadMembers() {
  session.members = await get('/members');
  return session.members;
}

export async function loadTags() {
  session.tags = await get('/tags');
  return session.tags;
}

export const TAG_COLORS = [
  ['red', '红'], ['amber', '琥珀'], ['blue', '蓝'], ['violet', '紫'],
  ['teal', '青'], ['green', '绿'], ['slate', '灰'],
];
export const TAG_CATEGORIES = ['类型', '模块', '端侧', '自定义'];

export const tagMeta = name => session.tags.find(entry => entry.name === name) || {name, color: 'slate', category: ''};

export function tagBadge(name, {onclick, active = false, compact = false, title} = {}) {
  const meta = tagMeta(name);
  const cls = `wtag c-${meta.color}${active ? ' on' : ''}${compact ? ' compact' : ''}`;
  const tip = title || (meta.category ? `${meta.category} · ${name}` : name);
  if (onclick) {
    return h('button', {
      type: 'button', class: cls, title: tip, 'aria-pressed': String(active),
      onclick: event => {
        event.stopPropagation();
        onclick(name, event);
      },
    }, h('i', {class: 'wtag-dot', 'aria-hidden': 'true'}), name);
  }
  return h('span', {class: cls, title: tip}, h('i', {class: 'wtag-dot', 'aria-hidden': 'true'}), name);
}

export function tagPills(tags, {max = 2, onclick, empty = false} = {}) {
  const list = tags || [];
  if (!list.length) return empty ? h('span', {class: 'faint'}, '—') : null;
  const shown = list.slice(0, max);
  const rest = list.slice(max);
  return h('div', {class: 'wtag-row'},
    shown.map(name => tagBadge(name, {onclick, compact: true})),
    rest.length ? h('span', {class: 'wtag-more', title: list.join(' · ')}, `+${rest.length}`) : null);
}

export const ITEM_STATUSES = [
  ['draft', '草案'], ['todo', '待认领'], ['doing', '进行中'], ['reviewing', '待审核'],
  ['done', '已完成'], ['live', '已上线'], ['shelved', '已搁置'], ['dropped', '已放弃'],
];
export const STAGES = [
  ['planning', '规划中'], ['developing', '开发中'], ['frozen', '冻结'],
  ['accepting', '验收中'], ['released', '已发布'], ['reviewed', '已复盘'],
];
export const PAUSED_STAGES = [
  ['blocked', '阻塞中'], ['shelved', '已搁置'], ['dropped', '已取消'],
];
export const ALL_STAGES = [...STAGES, ...PAUSED_STAGES];
export const KINDS = [['release', '版更'], ['hotfix', '热更'], ['test', '测试'], ['unversioned', '非版本内容']];
export const BEFORE_RELEASE = ['planning', 'developing', 'frozen', 'accepting'];
export const PAUSED_VERSIONS = ['blocked', 'shelved', 'dropped'];
export const ACTIVE_VERSIONS = [...BEFORE_RELEASE, 'blocked'];
export const OPEN_SCOPE = ['planning', 'developing'];
export const CRAFTS = ['产品', '前端', '后端', '设计', '测试', '运维'];

const named = (pairs, key) => (pairs.find(([value]) => value === key) || [key, key])[1];

// 颜色的意思：紫是 Agent 手上的事，琥珀是等人决定，青绿是做完，月光金是已随版本上线。
// 每个状态另有自己的形状（st-状态名，见 signals.css）：草案是虚线圈，待认领是空心圈，进行中是实心菱形，待审核是空心菱形。
const STATUS_STYLE = {doing: 'ai', checking: 'warn', reviewing: 'warn', done: 'ok', live: 'live'};
const STAGE_STYLE = {
  frozen: 'warn', accepting: 'warn', released: 'live', reviewed: 'ok',
  blocked: 'bad', shelved: 'warn', dropped: '',
};

// 按管线分步的工作项没有自己的活，状态后面跟着步骤做完了几步。
export const statusTag = item => {
  const label = item.status_label || named(ITEM_STATUSES, item.status);
  return h('span', {class: `tag st-${item.status} ${STATUS_STYLE[item.status] || ''}`},
    item.steps ? `${label} ${item.steps.finished}/${item.steps.total}` : label);
};
export const stageTag = version => h('span', {
  class: `tag ${STAGE_STYLE[version.status] || ''}`,
  title: version.status_reason || null,
}, version.status_label || named(ALL_STAGES, version.status));
export const kindTag = version => h('span', {class: 'tag'}, version.kind_label);
export const versionTag = version =>
  version ? h('a', {class: 'tag', href: '#/versions/' + encodeURIComponent(version.id)}, version.label) : null;

// 标记里的字放不下时截短，完整的在悬停里。
const chipText = text => h('span', {class: 'chip-text'}, text);
// 首字和色相给新版界面画头像用：同一个人在哪里都是同一个颜色。
const hueOf = text => Array.from(String(text)).reduce((sum, char) => (sum * 31 + char.codePointAt(0)) % 360, 7);
export const personChip = person =>
  person
    ? h('span', {class: 'chip who', title: person.id, 'data-initial': Array.from(person.name || person.id)[0] || '',
      style: `--who: ${hueOf(person.id || person.name)}`}, chipText(person.name))
    : h('span', {class: 'chip none'}, '未指派');
// Agent 报上来的是程序名，常带版本号（codex-mcp-client/0.173.0）：认得出的换成大家叫的名字，版本号淡一些。
const AGENT_NAMES = {
  'claude-code': 'Claude Code', 'codex-mcp-client': 'Codex', codex: 'Codex', 'antigravity-client': 'Antigravity',
  cli: '命令行',
};
// 接入程序的命令行（aipm call）记成 cli 或 cli/名字：是人或脚本敲的，不是哪个 Agent。
export const fromCli = name => /^cli(\/|$)/i.test(name || '');
export const agentName = name => {
  const cut = (name || '').indexOf('/');
  const [base, version] = cut > 0 ? [name.slice(0, cut), name.slice(cut + 1)] : [name || 'Agent', ''];
  return [AGENT_NAMES[base.toLowerCase()] || base, version];
};
export const agentChip = name => {
  const [base, version] = agentName(name);
  return h('span', {class: 'chip agent', title: name || null},
    // 版本号前带一个空格：看上去没有区别，复制和读屏时名字和版本号不会连成一串。
    chipText(base), version ? h('span', {class: 'chip-ver'}, ' ' + version) : null);
};
export const machineChip = name => (name ? h('span', {class: 'chip machine', title: name}, chipText(name)) : null);

// 这项工作现在在谁手上：执行者，以及认领它的 Agent 和机器。
export function hands(item) {
  const claim = item.claim;
  if (!claim) return [personChip(item.assignee)];
  return [
    personChip(claim.member),
    claim.agent ? agentChip(claim.agent) : h('span', {class: 'chip none'}, '手工'),
    machineChip(claim.machine),
  ];
}

export function flags(item) {
  const waiting = item.waiting_on || [];
  // 按轻重排：越急的越靠前，颜色也越实。阻塞是实心红，被退回是红框，该开工是琥珀，等前置只是灰框。
  return [
    item.blocker ? h('span', {class: 'tag bad sig-block', title: item.blocker}, '阻塞') : null,
    item.returned ? h('span', {class: 'tag bad sig-back', title: item.returned}, '↩ 被退回') : null,
    // 到了开始日期还没人开工。
    item.start_due ? h('span', {class: 'tag warn', title: `开始日期 ${item.starts_on}`}, '该开工') : null,
    waiting.length
      ? h('span', {class: 'tag sig-wait', title: waiting.map(other => `${other.id} ${other.title}`).join('\n')},
        '等 ' + waiting.map(other => other.id).join('、'))
      : null,
    item.selected && item.status !== 'live' ? h('span', {class: 'tag info'}, '✓ 发布清单') : null,
  ].filter(Boolean);
}

export const itemButton = (item, text = item.title) =>
  h('button', {class: 'linklike', 'data-focus-key': 'open-item-' + item.id, onclick: () => hooks.open(item.id)}, text);

export const itemLine = (item, ...tail) =>
  h('li', null, h('span', {class: 'id'}, item.id), h('span', {class: 'title grow'}, itemButton(item)), flags(item), tail);

export const card = (title, ...children) =>
  h('section', {class: 'card'}, title ? h('div', {class: 'card-title'}, title) : null, children);

export const count = number => h('span', {class: 'count'}, number);
export const revisionList = revisions => revisions.map(revision => formatRevision(revision)).join(' ');

function openRevisionsDialog(revisions) {
  const joined = revisions.map(r => formatRevision(r)).join(' ');
  const csv = revisions.map(r => formatRevision(r)).join(',');
  const box = h('dialog', {class: 'rev-dialog', onclick: event => {
    if (event.target === box) box.close();
  }},
    h('div', {class: 'panel'},
      h('div', {class: 'head'},
        h('h2', {class: 'grow'}, `提交修订号（共 ${revisions.length} 个）`),
        h('button', {type: 'button', class: 'btn mini', onclick: () => copy(joined, '修订号列表')}, '空格复制'),
        h('button', {type: 'button', class: 'btn mini', onclick: () => copy(csv, '合并格式')}, '逗号复制'),
        h('button', {type: 'button', class: 'btn mini ghost', onclick: () => box.close()}, '关闭')),
      h('div', {class: 'rev-dialog-grid'}, revisions.map(r => {
        const label = formatRevision(r);
        const full = formatRevision(r, {short: false});
        return h('button', {
          type: 'button', class: 'rev-chip click', title: `复制 ${full}`,
          onclick: () => copy(full, label),
        }, label);
      }))));
  box.addEventListener('close', () => box.remove());
  document.body.append(box);
  box.showModal();
}

// 表格和卡片里保持单行等高：0 个画横杠，1-2 个直接横排，3 个及以上缩略成区间 + 数量，悬停看全量，点击弹窗查看/复制。
// 卡片本身是 <button> 时传 interactive: false，避免按钮嵌套。
export function revisionCell(revisions, {empty = true, interactive = true} = {}) {
  const list = revisions || [];
  if (!list.length) return empty ? h('span', {class: 'faint'}, '—') : null;
  const full = list.map(r => formatRevision(r, {short: false})).join(' ');
  if (list.length <= 2) {
    return h('span', {class: 'rev-cell', title: full}, list.map(r => h('span', {class: 'rev-chip'}, formatRevision(r))));
  }
  const span = `${formatRevision(list[0])}…${formatRevision(list[list.length - 1])}`;
  if (!interactive) {
    return h('span', {
      class: 'rev-cell rev-summary',
      title: `共 ${list.length} 个提交：\n${full}`,
    }, h('span', {class: 'rev-chip'}, span), h('span', {class: 'rev-count'}, String(list.length)));
  }
  return h('button', {
    type: 'button', class: 'rev-cell rev-summary',
    title: `共 ${list.length} 个提交（点击查看/复制全部）：\n${full}`,
    onclick: event => {
      event.stopPropagation();
      event.preventDefault();
      openRevisionsDialog(list);
    },
  }, h('span', {class: 'rev-chip'}, span), h('span', {class: 'rev-count'}, String(list.length)));
}

// 分母沿用版本的正式范围。尚在草案里或已经放弃的工作不占进度条。
const spreadOrder = ['live', 'done', 'reviewing', 'checking', 'doing', 'todo', 'shelved'];
export function spread(progress) {
  const by = progress.by_status;
  const keys = spreadOrder.filter(key => by[key]);
  const description = keys.map(key => (key === 'checking' ? '待检查' : named(ITEM_STATUSES, key)) + ' ' + by[key]).join(' · ');
  return h('span', {class: 'spread', role: 'img', 'aria-label': description || '暂无工作项', title: description || null},
    progress.total ? keys.map(key => h('i', {class: 's-' + key, style: `width:${by[key] / progress.total * 100}%`})) : null);
}
// 技能库里某个文件的某一版：读取记录点过去，看到的就是当时读的那份。
export const skillLink = read =>
  `#/skills/${encodeURIComponent(read.skill)}?${new URLSearchParams({file: read.file, version: read.version})}`;

// ---- 流程节点：一步工作画成一个圆角块，颜色就是它的状态，点开是这项工作。

// 按管线生成的子项标题是「上级标题 · 步骤名」，节点上只写步骤名。
export function stepLabel(item, parentTitle = '') {
  const prefix = parentTitle + ' · ';
  return parentTitle && item.title.startsWith(prefix) ? item.title.slice(prefix.length) : item.title;
}

export function stepNode(item, label = item.title) {
  const who = item.claim ? item.claim.member : item.assignee;
  const state = item.status_label || named(ITEM_STATUSES, item.status);
  const waiting = (item.waiting_on || []).map(other => other.id).join('、');
  return h('button', {
    class: `node s-${item.status}${item.blocker ? ' blocked' : ''}`,
    title: [`${item.id} ${item.title}`, `${state}${who ? ' · ' + who.name : ''}`,
      item.blocker ? '阻塞：' + item.blocker : '', waiting ? '等 ' + waiting : ''].filter(Boolean).join('\n'),
    onclick: () => hooks.open(item.id),
  }, h('span', {class: 'node-name'}, label), who ? h('span', {class: 'node-who'}, who.name) : null);
}

// ---- 流程图：谁等谁
//
// 把有先后的一组节点排成几列：谁也不等的在第一列，等着前面的排到它等的那些后面。同一列的互不相等，
// 可以同时做。连线从被等的那一步画到等它的那一步，所以分叉、汇合一眼看得出，不用去读「等第几步」。
// entries: [{key, after: [要等的 key…], node, met}]。met 是这一步已经做完，从它出去的线画成绿色。
// captions 为真时，能同时做的那一列上面写一句「同时 N 步」。
const SVG = 'http://www.w3.org/2000/svg';

export function waves(entries) {
  const byKey = new Map(entries.map(entry => [entry.key, entry]));
  const depth = new Map();
  const level = (entry, seen = new Set()) => {
    if (depth.has(entry.key)) return depth.get(entry.key);
    if (seen.has(entry.key)) return 0; // 互相等成了一圈：当它不等，别把页面绕死。
    seen.add(entry.key);
    const before = entry.after.filter(key => byKey.has(key));
    const value = before.length ? 1 + Math.max(...before.map(key => level(byKey.get(key), seen))) : 0;
    depth.set(entry.key, value);
    return value;
  };
  const columns = [];
  for (const entry of entries) (columns[level(entry)] ||= []).push(entry);
  return columns.filter(Boolean);
}

export function flowGraph(entries, {captions = false} = {}) {
  const byKey = new Map(entries.map(entry => [entry.key, entry]));
  const columns = waves(entries);
  const lines = document.createElementNS(SVG, 'svg');
  lines.setAttribute('class', 'graph-lines');
  lines.setAttribute('aria-hidden', 'true');
  const inner = h('div', {class: 'graph-inner'}, lines, columns.map(column => h('div', {class: 'graph-wave'},
    captions ? h('span', {class: 'graph-cap'}, column.length > 1 ? `同时 ${column.length} 步` : ' ') : null,
    column.map(entry => entry.node))));
  const node = h('div', {class: 'graph'}, inner);
  const edges = entries.flatMap(entry => entry.after.filter(key => byKey.has(key)).map(key => [byKey.get(key), entry]));

  // 节点摆好以后才知道线从哪画到哪：第一次显示、容器变宽变窄时都重画。
  function draw() {
    const box = inner.getBoundingClientRect();
    if (!box.width || !box.height) return;
    lines.setAttribute('viewBox', `0 0 ${box.width} ${box.height}`);
    const drawn = edges.flatMap(([from, to]) => {
      const start = from.node.getBoundingClientRect();
      const end = to.node.getBoundingClientRect();
      const [x1, y1] = [start.right - box.left, start.top + start.height / 2 - box.top];
      const [x2, y2] = [end.left - box.left - 5, end.top + end.height / 2 - box.top];
      const bend = Math.max(10, (x2 - x1) / 2);
      const look = `graph-edge${from.met ? ' met' : ''}`;
      const path = document.createElementNS(SVG, 'path');
      path.setAttribute('d', `M${x1},${y1} C${x1 + bend},${y1} ${x2 - bend},${y2} ${x2},${y2}`);
      path.setAttribute('class', look);
      const tip = document.createElementNS(SVG, 'path');
      tip.setAttribute('d', `M${x2 + 5},${y2} l-6,-3.5 v7 z`);
      tip.setAttribute('class', look + ' tip');
      for (const part of [path, tip]) {
        part.dataset.from = from.key;
        part.dataset.to = to.key;
      }
      return [path, tip];
    });
    lines.replaceChildren(...drawn);
  }
  let frame = 0;
  const ro = new ResizeObserver(() => {
    if (!inner.isConnected) {
      ro.disconnect();
      return;
    }
    if (frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      if (!inner.isConnected) {
        ro.disconnect();
        return;
      }
      draw();
    });
  });
  ro.observe(inner);

  // 指着一步：它要等的和等它的留着，其余淡下去，长流程里也能顺着一条线看。
  const related = start => {
    const keep = new Set([start]);
    const walk = (key, forward) => {
      for (const [from, to] of edges) {
        const [here, next] = forward ? [from.key, to.key] : [to.key, from.key];
        if (here === key && !keep.has(next)) {
          keep.add(next);
          walk(next, forward);
        }
      }
    };
    walk(start, true);
    const reached = new Set(keep);
    keep.clear();
    keep.add(start);
    walk(start, false);
    return new Set([...reached, ...keep]);
  };
  const focus = key => {
    const keep = key == null ? null : related(key);
    node.classList.toggle('focused', !!keep);
    for (const entry of entries) entry.node.classList.toggle('dim', !!keep && !keep.has(entry.key));
    for (const part of lines.children) {
      part.classList.toggle('dim', !!keep && !(keep.has(part.dataset.from) && keep.has(part.dataset.to)));
    }
  };
  if (edges.length) {
    for (const entry of entries) {
      entry.node.addEventListener('mouseenter', () => focus(entry.key));
      entry.node.addEventListener('mouseleave', () => focus(null));
      entry.node.addEventListener('focus', () => focus(entry.key));
      entry.node.addEventListener('blur', () => focus(null));
    }
  }
  return node;
}

// 一组工作项的流程图：互相等的画连线；谁也不等谁的（手工拆的子项）不硬排先后，摆成一排。
export function chain(items, parentTitle = '') {
  const ids = new Set(items.map(item => item.id));
  const number = item => Number(item.id.replace(/\D+/g, '')) || 0;
  const place = item => (item.pipeline_step != null ? item.pipeline_step : Infinity);
  const sorted = [...items].sort((left, right) => place(left) - place(right) || number(left) - number(right));
  const entries = sorted.map(item => ({
    key: item.id, after: (item.depends_on_ids || []).filter(id => ids.has(id)),
    node: stepNode(item, stepLabel(item, parentTitle)), met: item.status === 'done' || item.status === 'live',
  }));
  if (!entries.some(entry => entry.after.length)) return h('div', {class: 'chain loose'}, entries.map(entry => entry.node));
  return flowGraph(entries);
}

export const LEGEND = ['todo', 'doing', 'reviewing', 'done', 'live'];
export const legend = () => h('div', {class: 'legend'}, LEGEND.map(status =>
  h('span', null, h('i', {class: `s-${status}`}), named(ITEM_STATUSES, status))));

// ---- 动态

const FIELD_NAMES = {
  title: '标题', kind: '工种', tags: '标签', goal: '目标', inputs: '输入', deliverables: '交付物', acceptance: '验收标准',
  pipeline: '流程说明', pipeline_notes: '流程说明', skills: '技能', checks: '检查项', version_id: '版本',
  parent_id: '上级工作项',
  assignee: '执行者', reviewers: '审核员', depends_on: '依赖', label: '名称', batch: '批次', notes: '备注', planned_on: '计划日期',
  starts_on: '开始日期', freezes_at: '预期封版时间', status_reason: '状态原因', scheduled: '排期显示',
};
const fieldNames = keys => keys.map(key => FIELD_NAMES[key] || key).join('、');
// 这些动态的正文就是它说的对象，已经写进句子里，不再单独显示。
const SUBJECT_IN_SENTENCE = new Set([
  'created', 'drafted', 'skill.read', 'version.created', 'member.added', 'member.changed', 'token.issued',
  'token.revoked', 'pipeline.created', 'pipeline.edited', 'pipeline.archived', 'pipeline.restored',
  'pipeline.defaulted', 'pipeline.undefaulted', 'pipeline.applied',
  'commit.ignored', 'commit.restored', 'skill.proposed', 'skill.changed', 'skill.dismissed', 'skill.restored',
  'tag.created', 'tag.edited', 'tag.deleted',
]);

export function sentence(event) {
  const data = event.data || {};
  const added = data.revisions && data.revisions.length ? revisionList(data.revisions) : '';
  switch (event.kind) {
    case 'created': return data.parent ? `在 ${data.parent} 下新建子项` : '新建了工作项';
    case 'drafted': return data.parent ? `在 ${data.parent} 下提出子项草案` : '提出了草案';
    case 'pipeline.created': return `新建了管线「${event.body}」`;
    case 'pipeline.edited': return `修改了管线「${event.body}」`;
    case 'pipeline.archived': return `归档了管线「${event.body}」`;
    case 'pipeline.restored': return `恢复了管线「${event.body}」`;
    case 'pipeline.defaulted': return `将管线「${event.body}」设为默认`;
    case 'pipeline.undefaulted': return `取消了管线「${event.body}」的默认标记`;
    case 'pipeline.applied': return `套用管线「${event.body}」，生成 ${(data.items || []).length} 个子项`;
    case 'confirmed': return '确认了草案';
    case 'followed':
      return `步骤有进展，状态随之改为「${data.to === 'todo' ? '未开始' : named(ITEM_STATUSES, data.to)}」`;
    case 'edited': {
      const fields = data.fields || {};
      const others = Object.keys(fields).filter(key => key !== 'assignee');
      const parts = [];
      if (fields.assignee) {
        const to = fields.assignee[1];
        const member = session.members.find(entry => entry.id === to);
        parts.push(to ? `改派给 ${member ? member.name : to}` : '取消了指派');
      }
      if (others.length) parts.push(`修改了${fieldNames(others)}`);
      const said = parts.join('，') || '修改了内容';
      return data.with ? `随 ${data.with} ${said}` : said; // 上级改了版本或标题，步骤跟着改。
    }
    // data.pack 是认领时平台按标签替它挂上的技能包：它原来没列技能，又正好只有这一个包贴合。
    case 'claimed': return data.pack ? `认领，平台按标签挂上技能包 ${data.pack}` : '认领';
    case 'resumed': return '换会话继续';
    case 'progress': return added ? `上报进度，登记 ${added}` : '上报进度';
    case 'blocked': return '上报阻塞';
    case 'unblocked': return '阻塞解除';
    case 'unclaimed': return '释放了认领';
    case 'handed': {
      // 管理者代别人转的，写出是谁的活。
      const name = id => (session.members.find(entry => entry.id === id) || {name: id}).name;
      const own = !data.from || (event.actor && event.actor.id === data.from);
      return own ? `转交给 ${name(data.to)}` : `把 ${name(data.from)} 的活转交给 ${name(data.to)}`;
    }
    case 'submitted': return added ? `交付（${added}）` : '交付';
    case 'diff.uploaded': {
      const stats = data.diff_stats || {};
      const name = data.filename ? ` ${data.filename}` : '';
      const summary = stats.file_count ? `（${stats.file_count} 文件，+${stats.additions || 0}/-${stats.deletions || 0}）` : '';
      return `上传了代码补丁${name}${summary}`;
    }
    case 'attachment.uploaded': {
      const kindMap = {diff: '.diff 补丁', markdown: 'Markdown 文档', text: '文本', image: '图片', binary: '文件'};
      const kind = kindMap[data.kind] || '附件';
      const kb = data.size_bytes ? `${Math.max(0.1, data.size_bytes / 1024).toFixed(1)} KB` : '';
      const stats = data.diff_stats || {};
      const extra = stats.file_count
        ? `，${stats.file_count} 文件 +${stats.additions || 0}/-${stats.deletions || 0}`
        : (kb ? `，${kb}` : '');
      return `上传了附件 ${data.filename || ''}（${kind}${extra}）`;
    }
    case 'attachment.deleted':
      return `删除了附件 ${data.filename || ''}`;
    case 'revisions':
      if (data.removed) return `移除修订号 ${revisionList(data.removed)}`;
      // 提交说明里写了这个工作项的编号，平台读到后自己登记的。
      return event.via === 'svn' ? `提交了 ${added}，自动登记` : `登记修订号 ${added}`;
    case 'commit.ignored': return `忽略了提交 ${event.body}`;
    case 'commit.restored': return `恢复了提交 ${event.body}`;
    // 只有一位管理者时，审的是自己交付的。
    // 点了审核员的交付由管理员代审时，写出来。
    case 'approved': return '审核通过' + (data.self ? '（自审）' : data.proxy ? '（管理员代审）' : '');
    case 'rejected': return '退回返工' + (data.self ? '（自审）' : data.proxy ? '（管理员代审）' : '');
    case 'selected': return '勾进发布清单';
    case 'unselected': return '移出发布清单';
    // data.with 是带着它一起变的上级工作项。
    case 'shelved': return data.with ? `随 ${data.with} 一起搁置` : '搁置';
    case 'dropped': return data.with ? `随 ${data.with} 一起放弃` : '放弃';
    case 'reopened': return data.with ? `随 ${data.with} 重新打开` : '重新打开';
    case 'live': return '随版本上线';
    case 'comment': return '留言';
    // 别的工作项的留言或进度里写到了这一项的编号。
    case 'mentioned': return `在 ${data.from} 的${data.where === 'progress' ? '进度' : '留言'}里提到了这一项`;
    case 'lesson.added': return '记了一条经验';
    case 'lesson.adopted': return '采纳了一条经验';
    case 'lesson.dismissed': return '没有采纳一条经验';
    case 'lesson.reopened': return '把一条经验改回待处理';
    case 'breakdown': return `拆出 ${(data.drafts || []).length} 个子项草案`;
    case 'skill.read': return `读了技能 ${event.body}（${data.file} @${data.version}）`;
    case 'skill.proposed': return `提了技能改动 ${event.body}（${data.file}）`;
    case 'skill.changed': return `采纳了技能改动 ${event.body}（${data.file} @${data.to}）`;
    case 'skill.dismissed': return `没有采纳技能改动 ${event.body || ''}`.trim();
    case 'skill.restored': return `把技能 ${event.body} 的 ${data.file} 退回 @${data.to}`;
    case 'version.created': return `新建了版本「${event.body}」`;
    case 'version.edited': return `修改了版本的${fieldNames(data.fields || [])}`;
    case 'version.stage': {
      const from = named(ALL_STAGES, data.from);
      const to = named(ALL_STAGES, data.to);
      return data.resumed ? `恢复版本「${from}」→「${to}」` : `版本状态「${from}」→「${to}」`;
    }
    case 'version.released': return `发布了版本，${(data.items || []).length} 项上线`;
    case 'member.added': return `添加了成员 ${event.body}`;
    case 'member.changed': return `修改了成员 ${event.body}`;
    case 'token.issued': return `给 ${event.body} 签发了令牌`;
    case 'token.revoked': return `吊销了 ${event.body} 的令牌`;
    case 'tag.created': return `新建了标签「${event.body}」`;
    case 'tag.edited': return data.from ? `将标签「${data.from}」改名为「${event.body}」` : `修改了标签「${event.body}」`;
    case 'tag.deleted': return `删除了标签「${event.body}」`;
    default: return event.kind;
  }
}

function remark(event) {
  if (SUBJECT_IN_SENTENCE.has(event.kind)) return '';
  const data = event.data || {};
  if (data.with) return ''; // 跟着上级一起变的，原因写在上级那一条里。
  const parts = [];
  if (event.kind === 'blocked' && data.blocker) parts.push('卡在：' + data.blocker);
  if (event.body) parts.push(event.body);
  return parts.join('\n');
}

// 看着像 Markdown 的：有标题、列表、引用、代码块，或者粗体、行内代码。
const MARKED = /(^|\n)\s*(#{1,6}\s|[-*•]\s|\d+[.、)]\s|>|```)|\*\*[^*\n]+\*\*|`[^`\n]+`/;
// 摘要里不留 Markdown 记号：标题的 #、粗体的 **、代码的反引号、引用的 > 都去掉，列表的 - 换成间隔号，只剩字。
const plainText = text => text.replace(/\r\n?/g, '\n').split('\n')
  .filter(line => !/^\s*```/.test(line))
  .map(line => line.replace(/^\s*#{1,6}\s+/, '').replace(/^\s*>\s?/, '').replace(/^(\s*)[-*•]\s+/, '$1· ')
    .replace(/\*\*([^*\n]+)\*\*/g, '$1').replace(/`([^`\n]+)`/g, '$1'))
  .join('\n').replace(/\n{3,}/g, '\n\n').trim();

// Agent 写的进度和交付常常很长：先收起到几行，点一下展开。写成 Markdown 的，收着只显示去掉记号的字，展开了排好版。
function note(text) {
  const long = text.length > 160 || text.split('\n').length > 4;
  const rich = MARKED.test(text);
  const full = () => (rich ? markdown(text) : text);
  const node = h('div', {class: `body${long ? ' fold folded' : ''}${rich && !long ? ' rich' : ''}`}, long ? plainText(text) : full());
  if (long) {
    node.title = '点一下展开或收起';
    node.setAttribute('role', 'button');
    node.tabIndex = 0;
    node.setAttribute('aria-expanded', 'false');
    const toggle = () => {
      const folded = node.classList.toggle('folded');
      node.classList.toggle('rich', rich && !folded);
      fill(node, folded ? plainText(text) : full());
      node.setAttribute('aria-expanded', String(!folded));
    };
    node.addEventListener('click', event => {
      // 展开后里面的按钮、链接和折叠块照常用，不顺手把整段收起来。
      if (event.target.closest('button, a, summary, input, select')) return;
      if (window.getSelection().isCollapsed) toggle();
    });
    node.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        toggle();
      }
    });
  }
  return node;
}

export function timeline(events, {withItem = true} = {}) {
  if (!events.length) return h('div', {class: 'empty'}, '暂无');
  return h('ul', {class: 'tl'}, events.map(event => {
    const data = event.data || {};
    const opening = event.kind === 'claimed' || event.kind === 'resumed';
    const agent = event.agent || (opening ? data.agent : '');
    const body = remark(event);
    return h('li', null,
      h('time', {title: fullTime(event.at)}, stamp(event.at)),
      h('div', null,
        h('div', {class: 'say row'},
          // 平台自己从 Git 或 SVN 读来的事没有操作者，写提交人。
          event.actor ? personChip(event.actor)
            : h('span', {class: 'chip machine'},
              [event.via === 'git' ? 'Git' : 'SVN', data.author].filter(Boolean).join(' · ')),
          event.via === 'mcp' || agent ? agentChip(agent) : null,
          opening ? machineChip(data.machine) : null,
          h('span', null, sentence(event)),
          withItem && event.item_id
            ? itemButton({id: event.item_id}, `${event.item_id} ${event.item_title || ''}`)
            : null,
          withItem && !event.item_id && event.version_id
            ? h('a', {class: 'id', href: '#/versions/' + encodeURIComponent(event.version_id)}, event.version_id)
            : null,
          withItem && !event.item_id && data.pipeline
            ? h('a', {class: 'id', href: '#/pipelines/' + encodeURIComponent(data.pipeline)}, data.pipeline)
            : null),
        body ? note(body) : null,
        data.diff ? h('details', {class: 'tl-diff'},
          h('summary', {class: 'small muted'},
            `查看 .diff 补丁` + ((data.diff_stats && data.diff_stats.file_count)
              ? `（${data.diff_stats.file_count} 个文件，+${data.diff_stats.additions || 0} / -${data.diff_stats.deletions || 0}）` : '')),
          diffViewer(data.diff, {filename: data.filename || `${event.item_id || 'patch'}-${event.id}.diff`, compact: true, defaultOpen: false}))
          : null));
  }));
}

// ---- 经验

// 做完一步留下的话。管线上的经验由管理者决定去留：采纳的以后每次做这一步都带上，不采纳的不再给人看。
// 没套管线的工作项上的经验只留在那一项上，没有去留可定。withItem 写出它是哪个工作项留下的。
export function lessonList(lessons, {withItem = true} = {}) {
  const boss = manages();
  const decide = (lesson, status) => h('button', {
    class: 'btn mini', onclick: () => act(() => patch(path('lessons', lesson.id), {status})),
  }, {adopted: '采纳', dismissed: '不采纳', open: '撤回'}[status]);
  return h('ul', {class: 'list lessons'}, lessons.map(lesson => h('li', {class: lesson.status},
    h('div', {class: 'stack tight grow'},
      h('div', {class: 'pre'}, lesson.body),
      h('div', {class: 'row small'},
        withItem ? itemButton(lesson.item, lesson.item.id) : null,
        personChip(lesson.by),
        lesson.via === 'mcp' || lesson.agent ? agentChip(lesson.agent) : null,
        since(lesson.at))),
    lesson.pipeline_id ? h('div', {class: 'row'},
      boss && lesson.status === 'open'
        ? [decide(lesson, 'adopted'), decide(lesson, 'dismissed')]
        : h('span', {class: lesson.status === 'adopted' ? 'tag ok' : 'tag'}, lesson.status_label),
      boss && lesson.status !== 'open' ? decide(lesson, 'open') : null) : null)));
}

// ---- 技能改动提议和过程统计

// 一份改动的前后对比：专业多文件 Diff 视图。
export function diffBlock(text, filename = 'skill.diff') {
  return diffViewer(text, {filename, compact: true, defaultOpen: true});
}

const CHANGE_KINDS = {'new-skill': '新技能', 'new-file': '新文件'};

// 提上来的技能改动。Agent 提一个技能往往是一批文件，所以按「技能 + 提议人 + 工作项」并成一包来看：
// 一包可以整包采纳，也可以勾几个文件一起处理。withItem 写出它挂在哪个工作项上。
// 勾选和展开的状态记在这里：页面定时重画时不丢。
const reviewState = {picked: new Set(), opened: new Set(), closed: new Set()};
const proposedPictures = new Map(); // 提议编号 → 取回来的图片地址。一场会话里看过的图片不多，不清理。
const VIA_LABELS = {mcp: 'Agent', cli: '命令行', web: '网页', client: '客户端'};
const kb = bytes => (bytes >= 1024 * 1024 ? (bytes / 1024 / 1024).toFixed(1) + ' MB' : Math.max(1, Math.round(bytes / 1024)) + ' KB');

// 一份提议是从哪个入口来的：Agent 写出是哪个 Agent，命令行写出是哪个程序。
export const viaChip = (via, agent) => (via === 'mcp' || (agent && via !== 'cli') ? agentChip(agent)
  : h('span', {class: 'chip via', title: agent || null}, VIA_LABELS[via] || via || '网页'));

function proposedPicture(change) {
  const frame = (label, loading) => {
    const box = h('div', {class: 'skill-pic', title: change.file}, h('span', {class: 'small faint'}, '图片加载中…'));
    loading.then(url => fill(box, h('img', {src: url, alt: label + '：' + change.file})),
      () => fill(box, h('span', {class: 'small faint'}, '图片没取到')));
    return h('figure', {class: 'skill-figure'}, box, h('figcaption', {class: 'small muted'}, label));
  };
  if (!proposedPictures.has(change.id)) {
    const loading = getBlob(path('skill-changes', change.id) + '/raw').then(blob => URL.createObjectURL(blob));
    loading.catch(() => proposedPictures.delete(change.id));
    proposedPictures.set(change.id, loading);
  }
  const size = change.image.size ? kb(change.image.size) : '';
  // 换掉已有的图片时，把现在的那张摆在旁边。采纳之后技能库里的就是新图，不再对比。
  const before = change.kind === 'edit' && change.status === 'open'
    ? frame('现在的', getBlob(path('skills', change.skill) + '/raw', {file: change.file}).then(blob => URL.createObjectURL(blob))) : null;
  return h('div', {class: 'review-pictures'}, before, frame(before ? `改成（${size}）` : `提议的图片（${size}）`, proposedPictures.get(change.id)));
}

// 一次处理几项改动：一项一项交给平台，哪项没成写出原因。新技能的 SKILL.md 先写，它没成附件就不试了。
async function decideChanges(changes, verb) {
  const adopting = verb === 'adopt';
  const stale = adopting ? changes.filter(change => change.stale) : [];
  const going = changes.filter(change => !stale.includes(change))
    .sort((a, b) => (a.file !== 'SKILL.md') - (b.file !== 'SKILL.md') || a.id - b.id);
  if (!going.length) {
    toast('选中的改动都已过期：技能在提议之后改过，要请提议人按现在的内容重新起草', true);
    return;
  }
  const names = [...new Set(going.map(change => change.skill))];
  const lines = names.flatMap(name => {
    const files = going.filter(change => change.skill === name);
    return [name + (files.some(change => change.kind === 'new-skill') ? '（新技能）' : ''), ...files.map(change => '  ' + change.file)];
  });
  const outcome = await ask({
    title: going.length === 1 ? `${adopting ? '采纳' : '不采纳'} ${going[0].skill} / ${going[0].file}`
      : `${adopting ? '采纳' : '不采纳'} ${going.length} 项改动`,
    intro: [...lines, stale.length ? `\n另有 ${stale.length} 项已过期，不会采纳。` : null,
      adopting ? '\n采纳后立刻写进技能库，之前的一版留底。' : null].filter(Boolean).join('\n'),
    fields: [{name: 'note', label: adopting ? '说明（可不填）' : '说明：为什么不采纳（可不填）', kind: 'area', rows: 2}],
    submitLabel: adopting ? '采纳并写入技能库' : '不采纳',
    submit: async values => {
      const done = [];
      const failed = [];
      const blocked = new Set();
      for (const change of going) {
        if (blocked.has(change.skill)) {
          failed.push(`${change.skill} / ${change.file}（它的 SKILL.md 没有采纳成）`);
          continue;
        }
        try {
          await post(path('skill-changes', change.id) + '/' + verb, {note: values.note || ''});
          done.push(change);
        } catch (error) {
          failed.push(`${change.skill} / ${change.file}（${error.message}）`);
          if (adopting && change.kind === 'new-skill') blocked.add(change.skill);
        }
      }
      return {done, failed};
    },
  });
  if (!outcome) return;
  for (const change of outcome.done) reviewState.picked.delete(change.id);
  const verbDone = adopting ? '已采纳' : '已标为不采纳';
  if (outcome.failed.length) toast(`${verbDone} ${outcome.done.length} 项，${outcome.failed.length} 项没成：${outcome.failed.join('；')}`, true);
  else {
    // 提议采纳的新技能直接启用，但还没定档位和领域：顺手带过去整理。
    const fresh = adopting ? outcome.done.find(change => change.kind === 'new-skill') : null;
    toast(`${verbDone} ${outcome.done.length} 项` + (adopting ? '，已写入技能库' : ''), false, fresh ? {
      label: `去整理 ${fresh.skill}`, run: () => { location.hash = '#/skills/' + encodeURIComponent(fresh.skill); },
    } : null);
  }
  hooks.changed();
}

export function skillChangeList(changes, {withItem = true} = {}) {
  const boss = manages();
  // 只有看得到前后对比（或图片）的地方才摆采纳和不采纳。
  const reviewable = change => boss && change.status === 'open' && (change.diff !== undefined || !!change.image);
  const open = changes.filter(reviewable);
  for (const id of [...reviewState.picked]) if (!open.some(change => change.id === id)) reviewState.picked.delete(id);
  const bundles = new Map();
  for (const change of changes) {
    const key = [change.skill, change.by ? change.by.id : '', change.item ? change.item.id : ''].join('\n');
    if (!bundles.has(key)) bundles.set(key, []);
    bundles.get(key).push(change);
  }
  const syncs = [];
  const sync = () => syncs.forEach(run => run());
  // 一个带「部分选中」的勾选框，管着一组改动。
  const groupBox = (group, label) => {
    const box = h('input', {type: 'checkbox', 'aria-label': label, onchange: () => {
      for (const change of group) {
        if (box.checked) reviewState.picked.add(change.id);
        else reviewState.picked.delete(change.id);
      }
      sync();
    }});
    syncs.push(() => {
      const chosen = group.filter(change => reviewState.picked.has(change.id)).length;
      box.checked = chosen > 0 && chosen === group.length;
      box.indeterminate = chosen > 0 && chosen < group.length;
    });
    return box;
  };
  const tally = h('span', {class: 'small muted grow'});
  const adoptPicked = h('button', {class: 'btn mini primary', onclick: () =>
    decideChanges(open.filter(change => reviewState.picked.has(change.id)), 'adopt')}, '采纳所选');
  const dismissPicked = h('button', {class: 'btn mini', onclick: () =>
    decideChanges(open.filter(change => reviewState.picked.has(change.id)), 'dismiss')}, '不采纳所选');
  syncs.push(() => {
    const chosen = reviewState.picked.size;
    tally.textContent = chosen ? `已选 ${chosen} / ${open.length} 项` : `共 ${open.length} 项待处理，勾选后一起处理，或者按技能整包采纳`;
    adoptPicked.disabled = dismissPicked.disabled = !chosen;
  });
  const toolbar = open.length > 1 ? h('div', {class: 'review-bar'},
    h('label', {class: 'row tight small'}, groupBox(open, '全选'), '全选'), tally, dismissPicked, adoptPicked) : null;

  const fileRow = (change, first) => {
    const can = reviewable(change);
    const undecided = change.status === 'open';
    const body = h('div', {class: 'review-body'});
    const shows = () => (reviewState.opened.has(change.id) || (first && undecided && !reviewState.closed.has(change.id)))
      && (change.diff !== undefined || !!change.image);
    const toggle = h('button', {class: 'review-file-name', title: change.file, onclick: () => {
      const next = !shows();
      reviewState.opened[next ? 'add' : 'delete'](change.id);
      reviewState.closed[next ? 'delete' : 'add'](change.id);
      paint();
    }}, icon('chevron', 12), h('span', {class: 'id'}, change.file));
    const paint = () => {
      const on = shows();
      toggle.classList.toggle('open', on);
      toggle.setAttribute('aria-expanded', String(on));
      body.hidden = !on;
      if (on && !body.firstChild) {
        fill(body, change.image ? proposedPicture(change) : diffViewer(change.diff, {compact: true, bare: true}),
          change.diff_truncated ? h('div', {class: 'small faint'}, '太长，只显示前一部分') : null);
      }
    };
    paint();
    // 只有一项可处理时没有工具条，勾选框也就不摆了。
    const box = can && toolbar ? h('input', {type: 'checkbox', 'aria-label': `选中 ${change.skill} / ${change.file}`, onchange: () => {
      reviewState.picked[box.checked ? 'add' : 'delete'](change.id);
      sync();
    }}) : null;
    if (box) syncs.push(() => { box.checked = reviewState.picked.has(change.id); });
    return h('li', {class: 'review-file ' + change.status},
      h('div', {class: 'review-file-head'},
        box, change.diff !== undefined || change.image ? toggle : h('span', {class: 'id review-file-name'}, change.file),
        change.image ? h('span', {class: 'tag'}, '图片') : null,
        CHANGE_KINDS[change.kind] && change.kind !== 'new-skill' ? h('span', {class: 'tag'}, CHANGE_KINDS[change.kind]) : null,
        change.added || change.removed ? h('span', {class: 'review-nums'},
          h('span', {class: 'diff-stat-add'}, '+' + (change.added || 0)), h('span', {class: 'diff-stat-del'}, '−' + (change.removed || 0))) : null,
        undecided && change.stale ? h('span', {class: 'tag warn', title: '技能在提议之后改过，要重新起草'}, '已过期') : null,
        undecided ? null : h('span', {class: change.status === 'adopted' ? 'tag ok' : 'tag',
          title: change.decided_by ? change.decided_by.name + ' · ' + stamp(change.decided_at) : null}, change.status_label),
        change.note ? h('span', {class: 'small muted grow review-note', title: change.note}, change.note) : null),
      body);
  };

  const bundleCard = group => {
    const head = group[0];
    const files = [...group].sort((a, b) => (a.file !== 'SKILL.md') - (b.file !== 'SKILL.md') || a.file.localeCompare(b.file));
    const mine = files.filter(reviewable);
    const fresh = files.some(change => change.kind === 'new-skill' && change.status !== 'adopted');
    const pictures = files.filter(change => change.image).length;
    const added = files.reduce((sum, change) => sum + (change.added || 0), 0);
    const removed = files.reduce((sum, change) => sum + (change.removed || 0), 0);
    const reasons = [...new Set(files.map(change => change.reason))];
    const latest = files.reduce((moment, change) => (change.at > moment ? change.at : moment), head.at);
    return h('section', {class: 'review-bundle'},
      h('div', {class: 'review-head'},
        mine.length > 1 || (mine.length && toolbar) ? groupBox(mine, `选中 ${head.skill} 的全部改动`) : null,
        // 还没采纳的新技能在技能库里没有页面，不做成链接。
        fresh ? h('span', {class: 'chip platform'}, head.skill)
          : h('a', {class: 'chip platform', href: '#/skills/' + encodeURIComponent(head.skill)}, head.skill),
        files.some(change => change.kind === 'new-skill') ? h('span', {class: 'tag info'}, '新技能') : null,
        h('span', {class: 'small muted'}, `${files.length} 个文件` + (pictures ? `，含 ${pictures} 张图片` : '')),
        added || removed ? h('span', {class: 'review-nums'},
          h('span', {class: 'diff-stat-add'}, '+' + added), h('span', {class: 'diff-stat-del'}, '−' + removed)) : null,
        h('span', {class: 'grow'}),
        mine.length ? [
          h('button', {class: 'btn mini', onclick: () => decideChanges(mine, 'dismiss')}, mine.length > 1 ? '整包不采纳' : '不采纳'),
          mine.some(change => !change.stale) ? h('button', {class: 'btn mini primary', onclick: () => decideChanges(mine, 'adopt')},
            mine.length > 1 ? `采纳这 ${mine.length} 项` : '采纳') : null,
        ] : null),
      h('div', {class: 'row small review-from'},
        personChip(head.by), viaChip(head.via, head.agent), h('span', {class: 'muted'}, '提议'), since(latest),
        // 不挂工作项直接提上来的，没有工作项可点。
        withItem && head.item ? [h('span', {class: 'muted'}, '随交付'), itemButton(head.item, head.item.id)] : null),
      reasons.length === 1 ? h('div', {class: 'pre review-reason'}, reasons[0])
        : h('ul', {class: 'review-reasons'}, reasons.map(reason => h('li', {class: 'pre'}, reason))),
      h('ul', {class: 'review-files'}, files.map((change, index) => fileRow(change, index === 0))));
  };

  const root = h('div', {class: 'review'}, toolbar, [...bundles.values()].map(bundleCard));
  sync();
  return root;
}

// 客户端在本机数出来的过程：用了多少次工具、出错多少次、改了哪些文件。
export function processLine(process) {
  if (!process || !process.tool_calls) return null;
  const facts = [`工具 ${process.tool_calls} 次`];
  if (process.errors) facts.push(`出错 ${process.errors} 次`);
  if (process.retries) facts.push(`重试 ${process.retries} 次`);
  if ((process.files || []).length) facts.push(`改了 ${process.files.length} 个文件`);
  const tools = process.tools || [];
  const files = process.files || [];
  return h('details', {class: 'process'},
    h('summary', {class: 'small muted'}, '过程 · ' + facts.join(' · ')),
    h('div', {class: 'stack tight small'},
      tools.length ? h('div', {class: 'row'}, tools.map(tool =>
        h('span', {class: 'tag', title: tool.errors ? `出错 ${tool.errors} 次` : null},
          `${tool.name} ${tool.calls}` + (tool.errors ? ` · 错 ${tool.errors}` : '')))) : null,
      files.length ? h('ul', {class: 'files'}, files.map(file => h('li', {class: 'id'}, file))) : null));
}

// ---- 表单

const PROSE = ['kind', 'goal', 'inputs', 'deliverables', 'acceptance'];
const same = (left, right) => left.length === right.length && left.every((value, index) => value === right[index]);

// 这份交付眼下的人能不能审：点了审核员的，由其中一位审，管理员可以代审；没点的，任何管理者都能审。
export const reviewerIds = item => (item.reviewers || []).map(person => person.id);
export function canReview(item) {
  const named = reviewerIds(item);
  return named.length ? named.includes(session.me.id) || isAdmin() : manages();
}
// 选审核员用的清单。名单里已经停用的人也留着，免得一保存就悄悄去掉。
// 只读身份（答疑机器人）不干活也不审核，不进这两个清单。
export const reviewerOptions = (keep = []) => session.members
  .filter(member => (member.active && member.role !== 'viewer') || keep.includes(member.id))
  .map(member => ({value: member.id, label: member.name, hint: member.role_label}));

export const memberOptions = (keep = '') =>
  session.members.filter(member => (member.active && member.role !== 'viewer') || member.id === keep).map(member => [member.id, member.name]);

// 选一条管线，再给它的每一步选人。read() 给出 {pipeline, assignees}；没选管线时 pipeline 是空的。
export function pipelineField(pipelines, {optional = true} = {}) {
  const people = memberOptions();
  const steps = h('div', {class: 'steps-who'});
  let selects = [];
  const draw = () => {
    const chosen = pipelines.find(entry => entry.id === pick.value);
    selects = chosen ? chosen.steps.map(step => [step, select([['', '未指派'], ...people], '')]) : [];
    fill(steps, selects.map(([step, node]) => h('label', {class: 'field'},
      h('span', null, `${step.number} ${step.name}`, step.kind ? h('span', {class: 'hint'}, '　' + step.kind) : null),
      node)));
    steps.hidden = !selects.length;
  };
  const options = pipelines.map(entry => {
    const tag = entry.is_default && !entry.name.includes('默认') ? '默认 · ' : '';
    return [entry.id, `${entry.name}（${tag}${entry.steps.length} 步）`];
  });
  const pick = select(optional ? [['', '不套用'], ...options] : options, optional ? '' : pipelines[0].id, {onchange: draw});
  draw();
  return {
    node: h('div', {class: 'field'}, h('span', null, '管线'), pick, steps),
    read: () => ({
      pipeline: pick.value,
      assignees: Object.fromEntries(
        selects.filter(([, node]) => node.value).map(([step, node]) => [step.number, node.value])),
    }),
  };
}

export function editVersion(existing) {
  const current = existing || {kind: 'release'};
  return ask({
    title: existing ? `编辑 ${existing.label}` : '新建版本',
    submitLabel: existing ? '保存' : '创建',
    fields: [
      {name: 'label', label: '名称', value: current.label, required: true, placeholder: '1.8.0 冬季版本'},
      [
        {name: 'kind', label: '类型', kind: 'select', value: current.kind, options: KINDS},
        {name: 'batch', label: '批次或包号', value: current.batch},
      ],
      [
        {name: 'starts_on', label: '开始日期', kind: 'date', value: current.starts_on || ''},
        {name: 'planned_on', label: '计划日期', kind: 'date', value: current.planned_on || ''},
      ],
      // 打算几点进入冻结：落在开始日期和计划日期之间。
      {name: 'freezes_at', label: '预期封版时间', kind: 'moment', value: toLocalInput(current.freezes_at)},
      {name: 'notes', label: '备注', kind: 'area', value: current.notes},
      // 编辑时只有后端给了这一项才显示，免得网页先于后端更新时改了也存不下。
      !existing || 'scheduled' in existing
        ? {name: 'scheduled', label: '显示在版本排期里', kind: 'check', value: current.scheduled !== false} : null,
    ],
    submit: values => {
      const listed = values.scheduled !== false;
      const wanted = {
        label: values.label, kind: values.kind, batch: values.batch, notes: values.notes,
        starts_on: values.starts_on || null, freezes_at: fromLocalInput(values.freezes_at),
        planned_on: values.planned_on || null,
      };
      // 没填的预期封版时间新建时不带上，免得网页先于后端更新时被拒。
      if (!existing) return post('/versions', {...Object.fromEntries(
        Object.entries(wanted).filter(([key, value]) => key !== 'freezes_at' || value !== null)),
        ...(listed ? {} : {scheduled: false})});
      // 时刻两边写法不同（一边带时区偏移，一边是 UTC），按同一刻比。
      const same = (key, value) => (key === 'freezes_at'
        ? (value ? Date.parse(value) : null) === (existing[key] ? Date.parse(existing[key]) : null)
        : value === (existing[key] ?? null));
      const changes = Object.fromEntries(Object.entries(wanted).filter(([key, value]) => !same(key, value)));
      if ('scheduled' in existing && listed !== existing.scheduled) changes.scheduled = listed;
      return Object.keys(changes).length ? patch(path('versions', existing.id), changes) : existing;
    },
  });
}

// 技能库排成可以勾选的清单。
export const skillOptions = library =>
  library.skills.map(skill => ({value: skill.name, label: skill.name, hint: skill.description, tags: skill.tags}));

// 可多选并支持随手新建的标签选择器。
export function tagInputField(catalog = session.tags, initial = []) {
  let chosen = [...initial];
  const known = new Map(catalog.map(entry => [entry.name, entry]));
  const selectedBox = h('div', {class: 'tag-picker-chosen'});
  const poolBox = h('div', {class: 'tag-picker-pool'});
  const customInput = h('input', {
    type: 'text', placeholder: '输入新标签名后回车添加…', maxLength: 30, autocomplete: 'off',
  });
  const addCustom = () => {
    const clean = customInput.value.trim().replace(/\s+/g, ' ');
    if (!clean) return;
    if (!chosen.includes(clean)) {
      if (chosen.length >= 15) {
        toast('单个工作项最多绑定 15 个标签', true);
        return;
      }
      chosen.push(clean);
      if (!known.has(clean)) known.set(clean, {name: clean, color: 'slate', category: '自定义'});
    }
    customInput.value = '';
    draw();
  };
  customInput.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      addCustom();
    }
  });
  const toggle = name => {
    if (chosen.includes(name)) chosen = chosen.filter(entry => entry !== name);
    else if (chosen.length >= 15) {
      toast('单个工作项最多绑定 15 个标签', true);
      return;
    } else chosen = [...chosen, name];
    draw();
  };
  const draw = () => {
    fill(selectedBox, chosen.length
      ? chosen.map(name => {
        const meta = known.get(name) || {name, color: 'slate'};
        return h('span', {class: `wtag c-${meta.color} on`},
          h('i', {class: 'wtag-dot', 'aria-hidden': 'true'}), name,
          h('button', {type: 'button', class: 'wtag-x', title: '移除', onclick: () => toggle(name)}, '×'));
      })
      : h('span', {class: 'small faint'}, '未绑定标签，点下方标签选择或直接输入新建'));
    const groups = new Map();
    for (const entry of known.values()) {
      const cat = entry.category || '其他';
      if (!groups.has(cat)) groups.set(cat, []);
      groups.get(cat).push(entry);
    }
    fill(poolBox, [...groups.entries()].map(([cat, list]) => h('div', {class: 'tag-picker-group'},
      h('span', {class: 'small faint tag-picker-cat'}, cat),
      h('div', {class: 'row'}, list.map(entry => {
        const on = chosen.includes(entry.name);
        return h('button', {
          type: 'button', class: `wtag c-${entry.color}${on ? ' on' : ''}`,
          'aria-pressed': String(on), onclick: () => toggle(entry.name),
        }, h('i', {class: 'wtag-dot', 'aria-hidden': 'true'}), entry.name);
      })))));
  };
  draw();
  const node = h('div', {class: 'field'},
    h('span', null, '标签', h('span', {class: 'hint'}, '　可多选，也可输入新标签')),
    h('div', {class: 'tag-picker'},
      selectedBox,
      h('div', {class: 'row tag-picker-add'}, customInput,
        h('button', {type: 'button', class: 'btn mini', onclick: addCustom}, '添加')),
      poolBox));
  return {node, read: () => [...chosen]};
}

// 管理者维护标签库：新建、改名/改色/改分组、删除。
export async function manageTagsDialog() {
  const listNode = h('div', {class: 'stack'});
  const nameInput = h('input', {type: 'text', placeholder: '新标签名，如 性能 / 新手引导', maxLength: 30, autocomplete: 'off'});
  // 颜色只有名字看不出样子，旁边放一个同色的圆点。
  const colorSwatch = h('span', {class: 'wtag c-blue tag-manage-swatch', 'aria-hidden': 'true'}, h('i', {class: 'wtag-dot'}));
  const colorSelect = select(TAG_COLORS, 'blue', {
    'aria-label': '颜色', onchange: () => { colorSwatch.className = `wtag c-${colorSelect.value} tag-manage-swatch`; },
  });
  const catSelect = select(TAG_CATEGORIES.map(c => [c, c]), '模块', {'aria-label': '分组'});
  const errorNode = h('span', {class: 'error'});

  const redraw = async () => {
    const list = await loadTags();
    // 按分组摆：先是固定的那几组，再是自己起名的，最后是没分组的。
    const groups = new Map();
    for (const tag of list) {
      const key = tag.category || '未分组';
      groups.set(key, [...(groups.get(key) || []), tag]);
    }
    const order = [...new Set([...TAG_CATEGORIES, ...groups.keys()])].filter(key => groups.has(key) && key !== '未分组');
    if (groups.has('未分组')) order.push('未分组');
    const row = tag => h('li', null,
        tagBadge(tag.name),
        h('span', {class: 'small muted num grow'}, tag.count ? `${tag.count} 项在用` : h('span', {class: 'faint'}, '没有工作项在用')),
        h('button', {type: 'button', class: 'btn mini', onclick: async () => {
          const edited = await ask({
            title: `编辑标签「${tag.name}」`, submitLabel: '保存',
            fields: [
              {name: 'name', label: '标签名', value: tag.name, required: true},
              [
                {name: 'color', label: '颜色', kind: 'select', value: tag.color, options: TAG_COLORS},
                {name: 'category', label: '分组', value: tag.category || '', suggest: TAG_CATEGORIES},
              ],
            ],
            submit: values => patch(path('tags', tag.name), {
              name: values.name, color: values.color, category: values.category,
            }),
          });
          if (edited) {
            toast('标签已更新');
            await redraw();
            hooks.changed();
          }
        }}, '编辑'),
        h('button', {type: 'button', class: 'btn mini ghost danger', onclick: async () => {
          const confirmed = await ask({
            title: `删除标签「${tag.name}」`,
            intro: tag.count ? `当前有 ${tag.count} 个工作项绑定了此标签，删除后会一并解绑。` : '当前没有工作项使用此标签。',
            submitLabel: '确认删除', danger: true,
            submit: () => del(path('tags', tag.name)),
          });
          if (confirmed) {
            toast(`已删除标签「${tag.name}」`);
            await redraw();
            hooks.changed();
          }
        }}, '删除'));
    fill(listNode, list.length
      ? h('div', {class: 'tag-manage-list'}, order.map(key => h('section', {class: 'tag-manage-group'},
        h('div', {class: 'tag-manage-cat'}, key, h('span', {class: 'count'}, groups.get(key).length)),
        h('ul', {class: 'list'}, groups.get(key).map(row)))))
      : h('div', {class: 'empty'}, '暂无标签'));
  };

  const create = async () => {
    errorNode.textContent = '';
    const clean = nameInput.value.trim();
    if (!clean) {
      errorNode.textContent = '请填写标签名';
      return;
    }
    try {
      await post('/tags', {name: clean, color: colorSelect.value, category: catSelect.value});
      nameInput.value = '';
      toast(`已创建标签「${clean}」`);
      await redraw();
      hooks.changed();
    } catch (err) {
      errorNode.textContent = err.message;
    }
  };
  nameInput.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      create();
    }
  });

  const box = h('dialog', {class: 'wide', onclick: event => {
    if (event.target === box) box.close();
  }},
    h('div', {class: 'panel'},
      h('div', {class: 'head'},
        h('h2', {class: 'grow'}, '标签管理'),
        h('button', {type: 'button', class: 'btn mini ghost', onclick: () => box.close()}, '关闭')),
      h('div', {class: 'tag-manage-new'},
        nameInput, colorSwatch, colorSelect, catSelect,
        h('button', {type: 'button', class: 'btn primary', onclick: create}, '新建标签')),
      errorNode,
      listNode));
  box.addEventListener('close', () => box.remove());
  document.body.append(box);
  box.showModal();
  await redraw();
}

// 新建或编辑工作项。preset 可带 version（预选版本）和 parent（作为谁的子项）。
export async function editItem(existing, preset = {}) {
  const [versions, library, pipelines, tagsCatalog] = await Promise.all([
    get('/versions'), get('/skills'), existing ? [] : get('/pipelines'), loadTags(),
  ]);
  const current = existing || {};
  const boss = manages();
  const me = session.me.id;
  const versionId = existing ? (existing.version ? existing.version.id : '') : preset.version || '';
  // 执行者新建时默认给自己。
  const assigneeId = existing ? (current.assignee ? current.assignee.id : '') : boss ? '' : me;
  // 执行者只能在草案上建议别人来做；其余时候只能选自己或不指派。
  const anyone = boss || !existing || existing.status === 'draft';
  const people = memberOptions(assigneeId).filter(([id]) => anyone || id === me || id === assigneeId);
  const waits = (current.depends_on || []).map(other => other.id);
  const reviewers = reviewerIds(current);
  const skillNames = (current.skills || []).map(skill => skill.name);
  const tagNames = [...(current.tags || [])];
  const catalog = skillOptions(library);
  // 只有规划中、开发中的版本还收新内容；已经排进的版本即使冻结了也要能显示出来。
  const scopes = versions
    .filter(version => OPEN_SCOPE.includes(version.status) || version.id === versionId)
    .map(version => [version.id, `${version.label}（${version.kind_label}）`]);
  const flow = pipelines.length ? pipelineField(pipelines) : null;
  const tagsControl = tagInputField(tagsCatalog, tagNames);
  preset.ready?.(); // 表单要用的名单取齐了，马上弹出来：让等着的入口收起「打开中」。
  return ask({
    title: existing ? `编辑 ${existing.id}` : preset.parent ? `在 ${preset.parent} 下添加子项` : '新建工作项',
    submitLabel: existing ? '保存' : '创建',
    fields: [
      {name: 'title', label: '标题', value: current.title ?? preset.title, required: true},
      [
        {name: 'version', label: '版本', kind: 'select', value: versionId, options: [['', '未排期'], ...scopes]},
        {
          name: 'assignee', label: '执行者', kind: 'select', value: assigneeId,
          hint: boss || existing ? '' : '派给别人需管理者确认',
          options: [['', '未指派'], ...people],
        },
      ],
      [
        {name: 'kind', label: '工种', value: current.kind, suggest: CRAFTS},
        {name: 'starts_on', label: '开始日期', kind: 'date', value: current.starts_on || ''},
      ],
      {name: 'tags', ...tagsControl},
      // 审核员由管理者指定：交付后由其中任意一位审，不选就是任何管理者都能审。
      boss ? {name: 'reviewers', label: '审核员', title: '选审核员', kind: 'picks', value: reviewers,
        hint: '可多选，任意一位通过即可；不选则任何管理者都能审', options: reviewerOptions(reviewers)} : null,
      {name: 'depends_on', label: '要等的工作项', kind: 'words', value: waits, placeholder: `${exampleItem(3)} ${exampleItem(5)}`},
      flow ? {name: 'flow', ...flow} : null,
      {name: 'goal', label: '目标', kind: 'area', value: current.goal},
      {name: 'inputs', label: '输入', kind: 'area', rows: 2, value: current.inputs},
      {name: 'deliverables', label: '交付物', kind: 'area', rows: 2, value: current.deliverables},
      {name: 'acceptance', label: '验收标准', kind: 'area', rows: 2, value: current.acceptance},
      // 有管线之前手写的流程说明，还在的话可以接着改；新建的用上面的「管线」。
      current.pipeline_notes
        ? {name: 'pipeline_notes', label: '流程说明', kind: 'area', rows: 2, value: current.pipeline_notes}
        : null,
      {name: 'checks', label: '检查项', hint: '每行一条', kind: 'lines', value: current.checks},
      catalog.length || skillNames.length
        ? {name: 'skills', label: '适用技能', title: '技能库', kind: 'picks', options: catalog, value: skillNames}
        : null,
      existing ? null : {name: 'draft', label: '存为草案', kind: 'check'},
    ],
    submit: async values => {
      const skills = values.skills || skillNames;
      const tags = values.tags || [];
      if (!existing) {
        const chosen = values.flow || {pipeline: '', assignees: {}};
        const made = await post('/items', {
          title: values.title, version_id: values.version || null, parent_id: preset.parent || null,
          assignee: values.assignee || null, depends_on: values.depends_on, skills, checks: values.checks,
          tags, starts_on: values.starts_on || null, draft: values.draft, pipeline: chosen.pipeline || null,
          ...(values.reviewers && values.reviewers.length ? {reviewers: values.reviewers} : {}),
          pipeline_assignees: chosen.pipeline ? chosen.assignees : {},
          ...Object.fromEntries(PROSE.map(name => [name, values[name]])),
        });
        loadTags().catch(() => {});
        if (made.status === 'draft' && !values.draft) toast('已存为草案，等管理者确认');
        return made;
      }
      // 只提交改过的项。没动过的版本不重复提交，否则已冻结的版本会拒绝这次保存。
      const changes = {};
      if (values.title.trim() !== existing.title) changes.title = values.title;
      for (const name of [...PROSE, 'pipeline_notes']) {
        if (name in values && values[name].trim() !== existing[name]) changes[name] = values[name];
      }
      if (values.version !== versionId) changes.version_id = values.version || null;
      if (values.assignee !== assigneeId) changes.assignee = values.assignee || null;
      if ((values.starts_on || null) !== (existing.starts_on || null)) changes.starts_on = values.starts_on || null;
      if (!same(values.checks, existing.checks)) changes.checks = values.checks;
      if (!same(skills, skillNames)) changes.skills = skills;
      if (!same(tags, tagNames)) changes.tags = tags;
      if (values.reviewers && !same(values.reviewers, reviewers)) changes.reviewers = values.reviewers;
      const wanted = values.depends_on.map(id => id.toUpperCase());
      if (!same([...wanted].sort(), [...waits].sort())) changes.depends_on = wanted;
      const updated = Object.keys(changes).length ? await patch(path('items', existing.id), changes) : existing;
      if ('tags' in changes) loadTags().catch(() => {});
      return updated;
    },
  });
}
