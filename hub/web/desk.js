// 工作台的待办、版本排期和成员负荷。各清单独立滚动，也各自记住阅读位置。
import {h, fill, fullTime, keycap, since, stamp} from './ui.js';
import {hooks, ITEM_STATUSES, sentence, spread, stageTag} from './parts.js';
import {icon} from './icons.js';

export function deskDate() {
  const now = new Date();
  return [now.getFullYear(), String(now.getMonth() + 1).padStart(2, '0'),
    String(now.getDate()).padStart(2, '0')].join('-');
}

export function keepDeskPosition() {
  const positions = new Map();
  return (node, content) => {
    const panels = () => node.querySelectorAll('[data-scroll-key]');
    const focus = node.contains(document.activeElement) ? document.activeElement : null;
    const focusKey = focus?.dataset.focusKey;
    const focusArea = focus?.closest('[data-scroll-key]')?.dataset.scrollKey;
    const windowTop = window.scrollY;
    const windowLeft = window.scrollX;
    for (const panel of panels()) {
      const top = panel.getBoundingClientRect().top;
      const anchor = panel.scrollTop > 0 && Array.from(panel.querySelectorAll('[data-scroll-row]'))
        .find(row => row.getClientRects().length && row.getBoundingClientRect().bottom > top);
      positions.set(panel.dataset.scrollKey, {y: panel.scrollTop, x: panel.scrollLeft,
        anchor: anchor ? anchor.dataset.scrollRow : null, offset: anchor ? anchor.getBoundingClientRect().top - top : 0});
    }
    fill(node, content);
    for (const panel of panels()) {
      const position = positions.get(panel.dataset.scrollKey);
      if (!position) continue;
      panel.scrollTop = position.y;
      panel.scrollLeft = position.x;
      if (position.anchor) {
        const same = panel.querySelector(`[data-scroll-row="${CSS.escape(position.anchor)}"]`);
        if (same) panel.scrollTop += same.getBoundingClientRect().top - panel.getBoundingClientRect().top - position.offset;
      }
    }
    if (focusKey || focusArea) {
      const target = focusKey && node.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`);
      const fallback = focusArea && node.querySelector(`[data-scroll-key="${CSS.escape(focusArea)}"]`);
      (target || fallback || node.querySelector('.queue-scope [aria-pressed="true"]'))?.focus({preventScroll: true});
    }
    if (node.isConnected && (window.scrollY !== windowTop || window.scrollX !== windowLeft)) {
      window.scrollTo(windowLeft, windowTop);
    }
  };
}

const group = (key, label, rows, type = 'item', amount = rows.length) => ({key, label, rows, type, amount});

function queueGroups(data, scope, viewer) {
  const {work, lessons, loose} = data;
  const proposals = work.skill_changes || [];
  const due = work.start_due || [];
  if (scope === 'personal') {
    // 该开工和待审核各有自己的取数上限。即便某一项排在 mine 的上限之外也要保留。
    const own = items => items.filter(item => item.assignee?.id === viewer);
    return [
      group('toreview', '等我审核', work.to_review || []),
      group('blocked', '阻塞', work.mine.filter(item => item.blocker)),
      group('returned', '被退回', work.mine.filter(item => item.returned)),
      group('due', '该开工', own(due)),
      group('review', '等审核', own(work.reviewing)),
      group('mine', '派给我的', work.mine),
      group('proposed', '我提的草案', work.proposed || []),
    ];
  }
  if (scope === 'pool') return [group('free', '未指派', work.unassigned)];
  return [
    // 点名要我审的排最前；「待审核」是全队的，里面点了别人审的会写出是谁。
    group('toreview', '等我审核', work.to_review || []),
    group('review', '待审核', work.reviewing),
    group('blocked', '阻塞', work.working.filter(item => item.blocker)),
    group('drafts', '草案', work.drafts),
    group('due', '该开工', due),
    group('free', '未指派', work.unassigned),
    group('lessons', '经验待处理', lessons, 'lesson', lessons.reduce((sum, flow) => sum + flow.waiting, 0)),
    proposals.length && group('skills', '技能改动', proposals, 'skill'),
    loose && group('commits', '未关联提交', loose.rows, 'commit', loose.total),
  ].filter(Boolean);
}

// 导航角标和浏览器标题上的数字：默认范围里等着处理的工作项，同一项出现在几个分类里只算一次。
export function pendingCount(work, boss, viewer) {
  const ids = new Set();
  for (const bucket of queueGroups({work, lessons: [], loose: null}, boss ? 'manage' : 'personal', viewer)) {
    if (bucket.type === 'item') for (const entry of bucket.rows) ids.add(entry.id);
  }
  return ids.size;
}

const tones = {blocked: 'bad', returned: 'bad', due: 'warn', review: 'warn', toreview: 'warn', drafts: 'warn',
  proposed: 'warn', lessons: 'warn', skills: 'warn', commits: 'warn'};
const statusTones = {doing: 'ai', reviewing: 'warn', checking: 'warn', done: 'ok', live: 'live', draft: 'warn'};

// 每个分类有自己的形状，分类按钮和分组标题用同一个：不看颜色也认得出是哪一类。
const MARKS = {review: 'review', toreview: 'review', blocked: 'block', returned: 'back', drafts: 'draft', proposed: 'draft', due: 'due',
  free: 'free', mine: 'free'};
const mark = key => h('i', {class: 'q-mark m-' + (MARKS[key] || 'note'), 'aria-hidden': 'true'});
const DAY = 86400000;

function queueRow(entry, bucket, scope, first) {
  const isItem = bucket.type === 'item';
  const lesson = bucket.type === 'lesson';
  const proposal = bucket.type === 'skill';
  const key = bucket.type + '-' + (entry.id ?? entry.revision);
  let title, label, meta, hint, destination;
  let tone = tones[bucket.key] || '';
  if (isItem) {
    title = entry.title;
    label = bucket.label;
    if (bucket.key === 'blocked') hint = entry.blocker;
    if (bucket.key === 'returned') hint = entry.returned;
    if (bucket.key === 'review' && (entry.reviewers || []).length) hint = '审核员：' + entry.reviewers.map(person => person.name).join('、');
    if (bucket.key === 'mine') {
      label = entry.status_label;
      tone = statusTones[entry.status] || '';
      if (entry.blocker) { label = '阻塞'; tone = 'bad'; hint = entry.blocker; }
      else if (entry.returned) { label = '被退回'; tone = 'warn'; hint = entry.returned; }
      else if (entry.start_due) { label = '该开工'; tone = 'warn'; }
    }
    // 要等的前置写在同一行里，不单独占一行。
    const waits = entry.waiting_on?.length ? '等 ' + entry.waiting_on.map(other => other.id).join('、') : '';
    const version = entry.version;
    // 交付放了一天以上还没人审的，把「多久前更新」写重一些。
    const stale = (bucket.key === 'review' || bucket.key === 'toreview') && entry.updated_at && Date.now() - Date.parse(entry.updated_at) > DAY;
    meta = [h('span', {class: 'q-code'}, entry.id),
      // 子项写出主项是谁，点它打开主项；主项写出有几个子项。
      entry.parent_id ? h('button', {type: 'button', class: 'q-up', title: `打开主项 ${entry.parent_id}`,
        'data-focus-key': 'queue-up-' + entry.id, onclick: () => hooks.open(entry.parent_id)}, '↳ ' + entry.parent_id) : null,
      entry.children ? h('span', {class: 'q-kids'}, entry.children + ' 子项') : null,
      waits ? h('span', {class: 'q-wait', title: waits}, waits) : null,
      version ? h('a', {href: '#/versions/' + encodeURIComponent(version.id),
        'data-focus-key': 'queue-version-' + entry.id, title: version.label}, version.label) : null,
      scope !== 'personal' && entry.assignee ? h('span', null, entry.assignee.name) : null,
      entry.start_due && entry.starts_on ? h('time', {dateTime: entry.starts_on}, entry.starts_on.slice(5) + ' 开始') : null,
      entry.updated_at ? since(entry.updated_at, '更新', stale ? 'q-late' : 'q-when') : null];
  } else if (proposal) {
    title = entry.skill + (entry.file === 'SKILL.md' ? '' : ' / ' + entry.file);
    label = entry.stale ? '已过期' : bucket.label;
    hint = entry.reason;
    // 不挂工作项、直接提到技能库的改动没有 item，去技能库页处理。
    meta = [h('span', {class: 'q-code'}, entry.item ? entry.item.id : '技能库'), entry.by ? h('span', null, entry.by.name) : null];
    if (!entry.item) destination = '#/skills?tab=review';
  } else if (lesson) {
    title = entry.name;
    label = entry.waiting + ' 条经验';
    meta = [h('span', {class: 'q-code'}, entry.id), h('span', null, '管线')];
    destination = '#/pipelines/' + encodeURIComponent(entry.id);
  } else {
    title = entry.summary || 'r' + entry.revision;
    label = bucket.label;
    meta = [h('span', {class: 'q-code'}, 'r' + entry.revision), h('span', null, entry.author)];
    destination = '#/items?commits';
  }
  const verb = {review: '去审核', toreview: '去审核', blocked: '查看阻塞', returned: '查看意见', drafts: '查看草案',
    lessons: '查看经验', skills: '查看改动', commits: '关联提交'}[bucket.key] || '查看详情';
  const props = {class: 'q-action' + (first && (bucket.key === 'toreview' || bucket.key === 'review') ? ' featured' : ''),
    'aria-label': title + '，' + verb, 'data-focus-key': 'queue-' + key};
  // 分类已经写在分组标题和分类按钮上，行里不再重复；只有各行不一样的才写：我的工作各自的状态、几条经验、改动已过期。
  const stated = bucket.key === 'mine' || lesson || (proposal && entry.stale);
  return h('li', {class: 'q-row', 'data-scroll-row': key},
    h('div', {class: 'q-copy'},
      h('strong', {class: 'q-title', title}, title),
      h('div', {class: 'q-meta'}, stated ? h('span', {class: 'q-state ' + tone}, label) : null, meta),
      hint ? h('div', {class: 'q-reason ' + tone, title: hint}, hint) : null),
    isItem || (proposal && entry.item)
      ? h('button', {...props, onclick: () => hooks.open(proposal ? entry.item.id : entry.id)}, verb, icon('arrow', 13))
      : h('a', {...props, href: destination}, verb, icon('arrow', 13)));
}

const BATCH_LINKS = {
  review: ['#/items?status=reviewing&view=table', '批量审核'],
  drafts: ['#/items?status=draft&view=table', '批量确认草案'],
};

export function queuePanel(data, {scope, selected, changeScope, changeGroup, boss, viewer}) {
  const groups = queueGroups(data, scope, viewer);
  const active = groups.find(bucket => bucket.key === selected);
  const seen = new Set();
  const rows = [];
  for (const bucket of active ? [active] : groups) {
    const listed = [];
    for (const entry of bucket.rows) {
      const key = bucket.type + '-' + (entry.id ?? entry.revision);
      if (seen.has(key)) continue;
      listed.push(queueRow(entry, bucket, scope, seen.size === 0));
      seen.add(key);
    }
    if (!listed.length) continue;
    // 看「全部」时按分类分段，每段有标题；同一项只出现在最靠前的那一类里。
    if (!active && groups.length > 1) {
      rows.push(h('li', {class: 'q-group', 'data-scroll-row': 'group-' + bucket.key},
        mark(bucket.key), bucket.label, h('span', null, listed.length + ' 项')));
    }
    rows.push(...listed);
  }
  const scopes = boss ? [['manage', '管理'], ['personal', '我的']]
    : [['personal', '我的'], ['pool', '未指派 ' + data.work.unassigned.length]];
  const groupButton = (key, label, amount) => h('button', {
    class: amount === 0 ? 'q-filter zero' : 'q-filter', 'aria-pressed': String(key === (active?.key || 'all')),
    'data-focus-key': 'queue-filter-' + key, onclick: () => { if (key !== selected) changeGroup(key); },
  }, key === 'all' ? null : mark(key), label, amount == null ? null : h('span', null, amount));
  return h('section', {class: 'queue-panel', 'aria-labelledby': 'queue-title'},
    h('div', {class: 'queue-head'}, h('h2', {id: 'queue-title'}, icon('review', 18), scope === 'personal' ? '我的待办' : '待办队列'),
      h('div', {class: 'queue-scope', role: 'group', 'aria-label': '待办范围'}, scopes.map(([key, label]) =>
        h('button', {'aria-pressed': String(key === scope), 'data-focus-key': 'queue-scope-' + key,
          onclick: () => { if (key !== scope) changeScope(key); }}, label)))),
    scope === 'pool' ? null : h('div', {class: 'q-filters', role: 'group', 'aria-label': '待办分类'},
      groupButton('all', '全部'), groups.map(bucket => groupButton(bucket.key, bucket.label, bucket.amount))),
    h('div', {class: 'q-scroll', tabIndex: 0, role: 'region', 'aria-label': active?.label || '全部待办',
      'data-scroll-key': 'queue-' + scope + '-' + (active?.key || 'all')},
      rows.length ? h('ul', null, rows) : h('div', {class: 'desk-empty'},
        active?.key === 'commits' && data.loose.unavailable ? '暂时读不到提交' : '暂无待办'),
      active?.key === 'commits' && active.amount > rows.length
        ? h('a', {class: 'q-more', href: '#/items?commits', 'data-focus-key': 'queue-all-commits'}, '查看全部提交', icon('arrow', 14)) : null,
      // 待审核、草案攒了好几项时，去工作项表里勾上一起处理。
      boss && scope === 'manage' && BATCH_LINKS[active?.key] && rows.length > 1
        ? h('a', {class: 'q-more', href: BATCH_LINKS[active.key][0], 'data-focus-key': 'queue-batch-' + active.key},
          BATCH_LINKS[active.key][1], icon('arrow', 14)) : null),
    rows.length ? h('div', {class: 'q-foot'},
      h('span', null, keycap('J'), keycap('K'), '上下移动'), h('span', null, keycap('Enter'), '打开')) : null);
}

// ---- 态势条：标题下面一排数字，两秒钟看完眼下的情况。数的就是待办分类里的那几类，点一格筛到那一类，再点一次回到全部。

const GAUGES = {
  manage: [['toreview', '等我审核'], ['review', '全队待审核'], ['blocked', '阻塞'], ['due', '该开工'], ['free', '未指派']],
  personal: [['toreview', '等我审核'], ['returned', '被退回'], ['blocked', '阻塞'], ['due', '该开工'], ['mine', '派给我的']],
};
const HOUR = 3600000;
const hoursSince = iso => (iso ? Math.max(0, (Date.now() - Date.parse(iso)) / HOUR) : 0);
// 「3 小时」「2 天」：一天以内按小时，以上按天。
export const lasting = hours => (hours < 1 ? '不到 1 小时' : hours < 24 ? `${Math.floor(hours)} 小时` : `${Math.floor(hours / 24)} 天`);
const assignees = rows => [...new Set(rows.map(item => item.assignee?.name).filter(Boolean))].slice(0, 3).join('、');

// 每一格数字下面的那行小字：等审核的写最久等了多久，阻塞和该开工的写是谁的。
function gaugeNote(key, rows, boss) {
  if (!rows.length) return {text: '没有', tone: ''};
  if (key === 'toreview' || key === 'review') {
    const longest = rows.reduce((most, item) => Math.max(most, hoursSince(item.updated_at)), 0);
    return longest >= 1 ? {text: '最久等了 ' + lasting(longest), tone: longest >= 24 ? 'warn' : ''} : null;
  }
  if (key === 'blocked') return {text: assignees(rows), tone: 'bad'};
  if (key === 'due' && boss) return {text: assignees(rows), tone: ''};
  return null;
}

// 最近的那个版本节点：计划日期最早的未发布版本。阻塞着的不算，它在排期表里自己标着红。
function nextVersion(versions) {
  const moving = versions.filter(version => version.planned_on && version.status !== 'blocked')
    .sort((a, b) => a.planned_on.localeCompare(b.planned_on));
  return moving[0] || versions[0] || null;
}

function versionGauge(version, today) {
  const day = version.planned_on;
  const distance = day ? Math.round((Date.parse(day) - Date.parse(today)) / 86400000) : null;
  const remaining = distance == null ? '日期待定' : distance < 0 ? `逾期 ${-distance} 天`
    : distance === 0 ? '今天到期' : `还剩 ${distance} 天`;
  const progress = version.progress;
  return h('a', {class: 'gauge gauge-next', href: '#/versions/' + encodeURIComponent(version.id), 'data-focus-key': 'gauge-next'},
    h('span', {class: 'gauge-label'}, icon('versions', 13), '下一个版本',
      h('span', {class: 'gauge-stage'}, version.status_label || version.kind_label)),
    h('span', {class: 'gauge-next-main'}, h('strong', {title: version.label}, version.label),
      h('span', {class: 'plan-left' + (distance == null ? '' : distance < 0 ? ' overdue' : distance <= 3 ? ' soon' : '')}, remaining)),
    h('span', {class: 'gauge-next-bar'}, spread(progress),
      h('span', {class: 'gauge-tally'}, h('b', null, progress.finished), ' / ' + progress.total)));
}

// scope、selected 是待办现在的范围和分类；choose(key) 把待办切到本人默认的范围并筛到那一类。
export function gaugeStrip(data, {boss, viewer, scope, selected, choose, today}) {
  const home = boss ? 'manage' : 'personal';
  const groups = queueGroups(data, home, viewer);
  const pressed = scope === home ? selected : '';
  const version = nextVersion(data.work.versions || []);
  return h('div', {class: 'desk-gauges', role: 'group', 'aria-label': '眼下的情况'},
    GAUGES[home].map(([key, label]) => {
      const rows = groups.find(bucket => bucket.key === key)?.rows || [];
      const note = gaugeNote(key, rows, boss);
      return h('button', {
        class: rows.length ? 'gauge' : 'gauge zero', 'aria-pressed': String(pressed === key), 'data-focus-key': 'gauge-' + key,
        title: pressed === key ? '回到全部待办' : `只看「${label}」`, onclick: () => choose(pressed === key ? 'all' : key),
      }, h('span', {class: 'gauge-label'}, mark(key), label), h('b', null, rows.length),
      h('span', {class: 'gauge-sub ' + (note?.tone || '')}, note?.text || ''));
    }),
    version ? versionGauge(version, today) : null);
}

// J / K 在待办里上下移动：焦点落到那一行的按钮上，回车就打开。工作项表格里也一样，另外 X 勾选焦点所在的那一行。
// 打字、对话框和抽屉开着的时候不管（抽屉里的 J / K 是换上一项、下一项，见 app.js）。
window.addEventListener('keydown', event => {
  if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
  const pressed = event.key.toLowerCase();
  const step = {j: 1, k: -1}[pressed];
  if ((!step && pressed !== 'x') || document.querySelector('dialog[open], .drawer-back')) return;
  const target = event.target;
  if (target instanceof HTMLElement && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return;
  const queue = [...document.querySelectorAll('.q-scroll .q-action')];
  const actions = queue.length ? queue : [...document.querySelectorAll('.items-tbl-wrap .item-title-link')];
  if (!actions.length) return;
  const focused = document.activeElement;
  const at = actions.indexOf(queue.length ? focused : focused?.closest?.('tr')?.querySelector('.item-title-link'));
  if (!step) {
    // 只有能批量操作的表格有勾选框。
    const box = !queue.length && at >= 0 ? actions[at].closest('tr').querySelector('.col-pick input') : null;
    if (!box) return;
    event.preventDefault();
    box.click();
    return;
  }
  const next = actions[at < 0 ? (step > 0 ? 0 : actions.length - 1) : Math.min(Math.max(at + step, 0), actions.length - 1)];
  event.preventDefault();
  next.focus({preventScroll: true});
  next.closest('.q-row, tr').scrollIntoView({block: 'nearest'});
});

function planRow(version, today) {
  const day = version.planned_on;
  const distance = day ? Math.round((Date.parse(day) - Date.parse(today)) / 86400000) : null;
  const remaining = distance == null ? '待定' : distance < 0 ? `逾期 ${-distance} 天`
    : distance === 0 ? '今天到期' : `还剩 ${distance} 天`;
  const progress = version.progress;
  return h('a', {class: 'plan-row', href: '#/versions/' + encodeURIComponent(version.id),
    'data-scroll-row': version.id, 'data-focus-key': 'plan-' + version.id},
    h('div', {class: 'plan-date', title: [version.starts_on && '开始 ' + version.starts_on,
      version.freezes_at && '预期封版 ' + fullTime(version.freezes_at),
      day ? '计划 ' + day : '未定计划日期'].filter(Boolean).join(' · ')},
      day ? h('time', {dateTime: day}, h('small', null, Number(day.slice(5, 7)) + '月'), h('b', null, day.slice(8))) : h('b', null, '—')),
    h('div', {class: 'plan-identity'}, h('b', {title: version.label}, version.label),
      // 逾期是实心红，三天之内到期是琥珀，其余只是一行字。
      h('div', {class: 'plan-meta'}, h('span', {class: 'plan-left' + (distance == null ? '' : distance < 0 ? ' overdue' : distance <= 3 ? ' soon' : '')}, remaining),
        h('i', {'aria-hidden': 'true'}), stageTag(version), version.kind_label,
        version.start_due ? h('span', {class: 'plan-due'}, '该开工') : null),
      version.status === 'blocked' && version.status_reason
        ? h('div', {class: 'plan-reason', title: version.status_reason}, '阻塞：' + version.status_reason) : null),
    h('div', {class: 'plan-progress'},
      h('span', null, h('b', null, progress.finished), ' / ' + progress.total),
      spread(progress)),
    icon('chevron', 15));
}

const statusLabels = Object.fromEntries(ITEM_STATUSES);

export function schedulePanel(versions, today, showLink = true) {
  const sorted = [...versions].sort((a, b) => (a.planned_on || '9999').localeCompare(b.planned_on || '9999'));
  return h('section', {class: showLink ? 'plan-panel' : 'plan-panel full-plan', 'aria-labelledby': 'plan-title'},
    h('div', {class: 'desk-section-head'},
      h('h2', {id: 'plan-title'}, '版本排期', h('span', {class: 'desk-quantity'}, versions.length)),
      showLink ? h('a', {class: 'desk-all', href: '#/versions', 'data-focus-key': 'all-versions'}, '全部版本', icon('arrow', 15)) : null),
    h('div', {class: 'plan-scroll', 'data-scroll-key': 'versions', tabIndex: 0, role: 'region', 'aria-label': '未发布版本排期'},
      sorted.length ? sorted.map(version => planRow(version, today)) : h('div', {class: 'desk-empty'}, '暂无未发布版本')));
}

const inHand = ['todo', 'doing', 'reviewing'];

// 还没排进任何版本的未完成工作项：按状态和按人各数一遍，每个数字都能点进工作项页看明细。
// rows 取回来时最多 limit 条，取满了就在总数后面加个「+」。
export function unplannedPanel(rows, limit) {
  const to = extra => '#/items?version=-' + (extra ? '&' + extra : '');
  const drafts = rows.filter(item => item.status === 'draft').length;
  const open = rows.filter(item => inHand.includes(item.status));
  const people = new Map();
  for (const item of open) {
    const id = item.assignee ? item.assignee.id : '-';
    if (!people.has(id)) people.set(id, {id, name: item.assignee ? item.assignee.name : '未指派', count: 0});
    people.get(id).count++;
  }
  const ranked = [...people.values()].sort((a, b) => (a.id === '-') - (b.id === '-') || b.count - a.count);
  const figure = (label, count, href, tone) => h('a', {class: 'unplanned-figure' + (count ? '' : ' zero'), href},
    h('b', null, count), h('span', null, tone ? h('i', {class: 'load-dot ' + tone}) : null, label));
  return h('section', {class: 'plan-panel unplanned', 'aria-labelledby': 'unplanned-title'},
    h('div', {class: 'desk-section-head'},
      h('h2', {id: 'unplanned-title'}, '未排期', h('span', {class: 'desk-quantity'}, open.length + (rows.length >= limit ? '+' : ''))),
      h('a', {class: 'desk-all', href: to()}, '在工作项页查看', icon('arrow', 15))),
    open.length || drafts ? [
      h('div', {class: 'unplanned-figures'},
        inHand.map(key => figure(statusLabels[key], open.filter(item => item.status === key).length, to('status=' + key), key)),
        drafts ? figure('草案', drafts, to('status=draft')) : null),
      ranked.length ? h('div', {class: 'unplanned-people'}, h('span', {class: 'unplanned-label'}, '按人'),
        ranked.map(person => h('a', {class: 'unplanned-person' + (person.id === '-' ? ' nobody' : ''),
          href: to('assignee=' + encodeURIComponent(person.id))}, person.name, h('b', null, person.count)))) : null,
    ] : h('div', {class: 'desk-empty'}, '未完成的工作项都排进版本了'));
}

export function workloadPanel(workload, showHandoffs) {
  const total = row => inHand.reduce((sum, key) => sum + (row.counts[key] || 0), 0);
  const sorted = [...workload].sort((a, b) => total(b) - total(a));
  const most = sorted.length ? total(sorted[0]) || 1 : 1;
  return h('section', {class: 'load-panel', 'aria-labelledby': 'workload-title'},
    h('div', {class: 'desk-section-head'},
      h('h2', {id: 'workload-title'}, '成员负荷', h('span', {class: 'desk-quantity'}, workload.length)),
      h('div', {class: 'row'},
        h('button', {class: 'desk-all', 'data-focus-key': 'desk-panel-choice', onclick: showHandoffs}, '最近交接'),
        h('a', {class: 'desk-all', href: '#/members', 'data-focus-key': 'all-members'}, '全部成员', icon('arrow', 15)))),
    h('div', {class: 'load-scroll', tabIndex: 0, role: 'region', 'aria-label': '各成员在手工作量', 'data-scroll-key': 'workload'},
      sorted.length ? h('table', {class: 'workload-table'},
        h('thead', null, h('tr', null, h('th', {scope: 'col'}, '成员'),
          inHand.map(key => h('th', {scope: 'col'}, h('i', {class: 'load-dot ' + key}), statusLabels[key])),
          h('th', {scope: 'col'}, '合计'))),
        h('tbody', null, sorted.map(row => h('tr', {'data-scroll-row': row.member.id},
          h('th', {scope: 'row'}, h('div', {class: 'load-person'}, h('span', {title: row.member.name}, row.member.name),
            h('div', {class: 'workload-bar', 'aria-hidden': 'true'}, inHand.map(key => h('i', {class: key,
              style: `width:${(row.counts[key] || 0) / most * 100}%` }))))),
          inHand.map(key => h('td', {class: row.counts[key] ? 'nonzero ' + key : ''}, row.counts[key] || 0)),
          h('td', {class: 'load-total'}, total(row)))))) : h('div', {class: 'desk-empty'}, '暂无成员')));
}

export function handoffPanel(events, showLoad) {
  return h('section', {class: 'handoff-panel', 'aria-labelledby': 'handoff-title'},
    h('div', {class: 'desk-section-head'}, h('h2', {id: 'handoff-title'}, icon('clock', 17), '最近交接'),
      showLoad ? h('button', {class: 'desk-all', 'data-focus-key': 'desk-panel-choice', onclick: showLoad}, '成员负荷', icon('arrow', 14)) : null),
    h('div', {class: 'handoff-list', 'data-scroll-key': 'handoffs', tabIndex: 0, role: 'region', 'aria-label': '交接记录'},
      events?.length ? events.map(event => h('button', {
        class: 'handoff-row', 'data-scroll-row': event.id, 'data-focus-key': 'handoff-' + event.id,
        onclick: () => hooks.open(event.item_id),
      }, h('time', {dateTime: event.at, title: fullTime(event.at)}, stamp(event.at)),
      h('span', null, h('strong', null, event.actor?.name, ' ', sentence(event)), h('small', null, event.item_title || event.item_id))))
        : h('div', {class: 'desk-empty'}, events ? '暂无交接' : '暂不可用')));
}
