// 当前认领按人、Agent 和机器归到执行席，每张工单保留自己的开始时间。
import {agentName, flags, hooks} from './parts.js';
import {h, since} from './ui.js';
import {lasting} from './desk.js';
import {icon} from './icons.js';

function stations(items) {
  const seats = new Map();
  for (const item of items) {
    const claim = item.claim;
    const key = JSON.stringify([claim.member?.id, claim.agent, claim.machine]);
    if (!seats.has(key)) seats.set(key, {claim, items: []});
    seats.get(key).items.push(item);
  }
  return [...seats.values()];
}

// value 可以是 [名字, 版本号]：版本号写淡一些。
function identity(kind, label, value, fallback) {
  const [name, version] = Array.isArray(value) ? value : [value, ''];
  return h('span', {class: 'relay-identity relay-' + kind + (name ? '' : ' missing'),
    title: label + '：' + ([name, version].filter(Boolean).join('/') || fallback)},
    icon(kind), h('span', {class: 'relay-sr'}, label + ' '),
    h('span', {class: 'relay-value'}, name || fallback, version ? [' ', h('span', {class: 'relay-ver'}, version)] : null));
}

// 认领后超过一天没有新进展的标出来，三天以上标红：可能卡住了，也可能只是没上报进度。
// 上报进度和交付都会刷新更新时间；已经写明阻塞的不再重复标。
const QUIET_AFTER = 24;
const LONG_QUIET = 72;
const quietHours = item =>
  (item.claim && !item.blocker && item.updated_at ? (Date.now() - Date.parse(item.updated_at)) / 3600000 : 0);

function assignment(item) {
  const {since: began, session} = item.claim;
  const silent = quietHours(item);
  return h('li', {class: 'relay-assignment', 'data-scroll-row': item.id},
    h('button', {class: 'relay-job', 'data-focus-key': 'relay-item-' + item.id,
      title: [item.id + ' ' + item.title, session].filter(Boolean).join('\n'), onclick: () => hooks.open(item.id)},
      h('span', {class: 'relay-job-title'}, item.title),
      h('span', {class: 'relay-job-meta'},
        h('span', {class: 'relay-id'}, item.id),
        flags(item),
        // 做了多久比几点开始好认；确切的时刻在悬停里。
        began ? since(began, '开始', 'relay-since') : null,
        silent >= QUIET_AFTER ? h('span', {
          class: silent >= LONG_QUIET ? 'relay-quiet long' : 'relay-quiet',
          title: `最近一次进展是 ${lasting(silent)}前。可能卡住了，也可能只是没上报进度。`,
        }, lasting(silent) + '没有新进展') : null),
      item.blocker ? h('span', {class: 'relay-why', title: item.blocker}, item.blocker) : null));
}

function station({claim, items}) {
  return h('li', {class: 'relay-station'},
    h('div', {class: 'relay-circuit'},
      identity('person', '认领人', claim.member?.name || claim.member?.id, '未记录'),
      identity('agent', '执行方式', claim.agent ? agentName(claim.agent) : '', '手工'),
      identity('machine', '机器', claim.machine, '未上报')),
    h('ul', {class: 'relay-assignments'}, items.map(assignment)));
}

export function relayPanel(working, me, boss, scope, onScope) {
  const active = scope || (boss ? 'team' : 'mine');
  const items = working.filter(item => item.claim && (active === 'team' || item.claim.member?.id === me.id));
  const seats = stations(items);
  const quiet = items.filter(item => quietHours(item) >= QUIET_AFTER).length;
  return h('section', {class: 'relay-panel', 'aria-label': 'Agent 执行席'},
    h('div', {class: 'relay-head'},
      h('h2', null, h('span', {class: 'relay-mark'}, icon('relay')), 'Agent 执行席'),
      h('div', {class: 'relay-scopes', role: 'group', 'aria-label': '执行席范围'},
        [['team', '团队'], ['mine', '我的']].map(([key, label]) =>
          h('button', {'aria-pressed': String(active === key), 'data-focus-key': 'relay-scope-' + key,
            onclick: () => { if (active !== key) onScope(key); }}, label)))),
    seats.length ? h('ul', {class: 'relay-seats', tabIndex: 0, 'aria-label': '认领清单',
      'data-scroll-key': 'relay-' + active, 'data-focus-key': 'relay-scroll-' + active}, seats.map(station))
      : h('div', {class: 'relay-empty'}, icon('agent'), '暂无认领'),
    h('div', {class: 'relay-foot'},
      h('span', null, h('b', null, seats.length), ' 个执行席'),
      h('span', null, h('b', null, items.length), ' 项认领'),
      quiet ? h('span', {class: 'relay-quiet-sum'}, h('b', null, quiet), ' 项久无进展') : null));
}
