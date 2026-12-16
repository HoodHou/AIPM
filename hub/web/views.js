// 各个页面。每个页面返回 {node, refresh}：node 立刻可以放上去，refresh 取数并重画。

import {del, get, getBlob, patch, path, post, put} from './api.js';
import {ask, code, copy, failed, fill, fullTime, h, keycap, loading, panel, select, since, stamp, toast} from './ui.js';
import {markdown} from './md.js';
import {
  ACTIVE_VERSIONS, BEFORE_RELEASE, CRAFTS, ITEM_STATUSES, OPEN_SCOPE, PAUSED_VERSIONS, STAGES, act, agentChip, agentName, fromCli, canReview, canWrite, card,
  count, editItem, editVersion, exampleItem, flags, formatRevision, hands, hooks, isAdmin, isContainer, itemButton, itemLine, keep, kept, kindTag,
  loadMembers, loadTags, machineChip, manageTagsDialog, manages, memberOptions, page, personChip, platformName, revisionCell, revisionList, session,
  skillChangeList, skillLink, spread, stageTag, statusTag, table, tagBadge, tagPills, timeline, versionTag, viaChip,
} from './parts.js';
import {flowTab, roadmap, schedule, stageTrack, versionStatusBanner} from './flow.js';
import {itemView} from './item.js';
import {parentCrumb} from './family.js';
import {
  deskDate, gaugeStrip, handoffPanel, keepDeskPosition, pendingCount, queuePanel, schedulePanel, unplannedPanel, workloadPanel,
} from './desk.js';
import {relayPanel} from './relay.js';
import {beat} from './command.js';
import {icon} from './icons.js';
import {defaultColumns, itemTable as workItemTable, optionalColumns} from './worklist.js';
import {savedViewsDialog} from './saved-views.js';

export {pipelines} from './flow.js';

async function newVersion() {
  const made = await editVersion();
  if (made) location.hash = '#/versions/' + encodeURIComponent(made.version.id);
}

async function newItem(preset) {
  const made = await editItem(null, preset);
  if (made) {
    hooks.changed();
    hooks.open(made.id);
  }
}

// 空的时候只留标题和 0。
const listCard = (title, items, line) => card(
  [title, count(items.length)],
  items.length ? h('ul', {class: 'list'}, items.map(line)) : null);

const statusName = status => ITEM_STATUSES.find(([key]) => key === status)[1];
const none = () => h('div', {class: 'empty'}, '暂无');

const tally = progress => h('span', {class: 'small muted num'}, `${progress.finished}/${progress.total}`);

const two = number => String(number).padStart(2, '0');
// 只有日期的按当地的那一天算，带时刻的换成当地时间再取月和日。
function monthDay(value) {
  const moment = new Date(value.length === 10 ? value + 'T00:00:00' : value);
  return `${two(moment.getMonth() + 1)}-${two(moment.getDate())}`;
}

// 版本的起止。两个日期都有就写成一段。
const period = version => (version.starts_on && version.planned_on ? `${version.starts_on} → ${version.planned_on}`
  : version.starts_on ? `${version.starts_on} 开始` : version.planned_on ? `计划 ${version.planned_on}` : '');
// 预期几点封版（进入冻结）。没填就不写。
const freezeNote = version => (version.freezes_at ? h('span', null, `预期封版 ${fullTime(version.freezes_at)}`) : null);
const dueTag = version =>
  (version.start_due ? h('span', {class: 'tag warn', title: `开始日期 ${version.starts_on}`}, '该开工') : null);
// 只写月和日的开始日期，悬停时是完整的。
const startDay = item => (item.starts_on
  ? h('span', {class: 'num nowrap', title: item.starts_on}, item.starts_on.slice(5)) : h('span', {class: 'faint'}, '—'));

// 几种看法之间切换的一组按钮。
const segmented = (options, value, choose) => h('div', {class: 'seg'}, options.map(([key, label]) =>
  h('button', {class: key === value ? 'on' : '', 'aria-pressed': String(key === value), onclick: () => choose(key)}, label)));
// 记下来的看法不在现有的几种里（改过版）时，用第一种。
const layoutOf = (options, name) => {
  const wanted = kept(name, options[0][0]);
  return options.some(([key]) => key === wanted) ? wanted : options[0][0];
};

// ---- 工作台

// 平台还空着的时候，工作台标题旁边按顺序给出头四步。
function firstSteps() {
  const step = (number, title, props) =>
    h(props.href ? 'a' : 'button', {class: 'btn step', 'data-focus-key': 'setup-' + number, ...props},
      h('span', {class: 'n'}, number), title);
  return [
    step(1, '添加成员', {href: '#/members'}),
    step(2, '新建版本', {onclick: newVersion}),
    step(3, '新建工作项', {onclick: () => newItem()}),
    step(4, '接入 Agent', {href: '#/connect'}),
  ];
}

// 同一登录会话从版本页返回时，继续看离开前选的范围和分类。
let deskChoice;
export function dashboard() {
  const me = session.me;
  const boss = manages();
  if (deskChoice?.user !== me) deskChoice = {
    user: me, queue: boss ? 'manage' : 'personal', relay: boss ? 'team' : 'mine',
    group: {manage: 'all', personal: 'all', pool: 'all'}, load: false,
  };
  const choice = deskChoice;
  let svnConfigured = false;

  const view = page(async () => {
    const [overview, workload, flows, commits] = await Promise.all([
      get('/overview').catch(error => {
        beat(false);
        throw error;
      }),
      boss ? get('/workload') : [], boss ? get('/pipelines') : [],
      boss ? get('/commits', {limit: 8}).catch(() => null) : null,
    ]);
    hooks.overview(overview);
    const lessons = flows.filter(flow => flow.open_lessons)
      .map(({id, name, open_lessons: waiting}) => ({id, name, waiting}));
    // 临时请求失败仍保留已知的提交入口，不把无法读取的数量写成零。
    const loose = commits?.svn.configured ? {total: commits.counts.unlinked, rows: commits.commits}
      : !commits && svnConfigured ? {unavailable: true, total: null, rows: []} : null;
    // 普通动态只用来判断空平台；交接列表单独按工作项和角色取数。
    const {events, ...work} = overview;
    const untouched = !work.versions.length && !events.some(event => event.item_id)
      && ![work.mine, work.working, work.reviewing, work.drafts, work.proposed, work.unassigned, work.start_due]
        .some(rows => rows?.length);
    return {work, workload, lessons, loose, untouched, today: deskDate()};
  }, (data, redraw) => {
    svnConfigured = !!data.loose;
    const changeScope = next => { choice.queue = next; redraw(); };
    const changeGroup = next => { choice.group[choice.queue] = next; redraw(); };
    const date = new Date(data.today + 'T12:00:00');
    // 标题行上一句话：等着处理的有几件，其中最急的是什么。件数和导航角标是同一个数。
    const work = data.work;
    const waiting = pendingCount(work, boss, me.id);
    const stuck = (boss ? work.working : work.mine).filter(item => item.blocker).length;
    const sentBack = boss ? 0 : work.mine.filter(item => item.returned).length;
    const overnight = boss
      ? work.reviewing.filter(item => item.updated_at && Date.now() - Date.parse(item.updated_at) > 86400000).length : 0;
    const urgent = [
      stuck ? h('span', {class: 'bad'}, `${stuck} 件阻塞`) : null,
      sentBack ? h('span', {class: 'bad'}, `${sentBack} 件被退回`) : null,
      overnight ? h('span', {class: 'warn'}, `${overnight} 件交付等了一天以上`) : null,
    ].filter(Boolean);
    const summary = data.untouched ? null : h('p', {class: 'dispatch-sum'},
      waiting ? [h('b', null, waiting), ' 件等你处理'] : '眼下没有等你处理的',
      urgent.length ? ['，其中 ', urgent.flatMap((part, index) => (index ? ['、', part] : [part]))] : null);
    return h('div', {class: 'dispatch'},
      h('div', {class: 'dispatch-head'},
        h('div', {class: 'dispatch-heading'}, h('h1', null, boss ? '管理工作台' : '执行工作台'),
          h('time', {dateTime: data.today}, icon('clock', 14),
            date.toLocaleDateString('zh-CN', {month: 'long', day: 'numeric', weekday: 'long'})),
          summary),
        // 「新建工作项」搬到了顶栏，哪一页都点得到；这里只留管理者的新建版本。
        h('div', {class: 'dispatch-actions'}, boss && data.untouched ? firstSteps()
          : boss ? h('button', {class: 'btn', 'data-focus-key': 'new-version', onclick: newVersion}, '新建版本') : null)),
      // 平台还空着的时候不摆一排零。
      data.untouched ? null : gaugeStrip(data, {
        boss, viewer: me.id, scope: choice.queue, selected: choice.group[choice.queue], today: data.today,
        choose: key => {
          choice.queue = boss ? 'manage' : 'personal';
          choice.group[choice.queue] = key;
          redraw();
        },
      }),
      h('div', {class: 'dispatch-now'},
        queuePanel(data, {scope: choice.queue, selected: choice.group[choice.queue], changeScope, changeGroup, boss, viewer: me.id}),
        relayPanel(data.work.working, me, boss, choice.relay, next => { choice.relay = next; redraw(); })),
      h('div', {class: 'dispatch-plan'},
        schedulePanel(data.work.versions.filter(version => version.scheduled !== false), data.today),
        boss && choice.load ? workloadPanel(data.workload, () => { choice.load = false; redraw(); })
          : handoffPanel(data.work.handoffs, boss ? () => { choice.load = true; redraw(); } : null)));
  }, keepDeskPosition());
  return {...view, syncsOverview: true};
}

// ---- 版本

function versionCard(version) {
  const progress = version.progress;
  const by = progress.by_status;
  const paused = PAUSED_VERSIONS.includes(version.status);
  return h('a', {class: `card click${paused ? ' version-paused s-' + version.status : ''}`, href: '#/versions/' + encodeURIComponent(version.id)},
    h('div', {class: 'row'}, kindTag(version), h('span', {class: 'id grow'}, version.id), stageTag(version)),
    h('h3', null, version.label),
    period(version) || version.freezes_at || version.batch ? h('div', {class: 'meta'},
      period(version) ? h('span', null, period(version)) : null, dueTag(version), freezeNote(version),
      version.batch ? h('span', null, `批次 ${version.batch}`) : null) : null,
    paused && version.status_reason
      ? h('div', {class: `version-reason s-${version.status}`, title: version.status_reason}, version.status_reason)
      : null,
    spread(progress),
    h('div', {class: 'meta'},
      h('span', null, `${progress.finished} / ${progress.total} 完成`),
      by.doing ? h('span', null, `${by.doing} 进行中`) : null,
      by.reviewing ? h('span', null, `${by.reviewing} 待审核`) : null,
      BEFORE_RELEASE.includes(version.status) ? h('span', null, `发布清单 ${progress.selected} 项`) : null));
}

// 每个主阶段一列；阻塞、搁置、取消的版本单独列在看板下方，避免把列挤窄。
function stageBoard(list) {
  const paused = list.filter(version => PAUSED_VERSIONS.includes(version.status));
  return [
    h('div', {class: 'board'}, STAGES.map(([stage, label]) => {
      const here = list.filter(version => version.status === stage);
      return h('div', {class: 'lane'},
        h('div', {class: 'lane-title'}, label, h('span', {class: 'num'}, here.length)),
        here.map(version => {
          const day = version.released_at || version.planned_on;
          return h('a', {class: 'ticket', href: '#/versions/' + encodeURIComponent(version.id)},
            h('div', {class: 'row'},
              kindTag(version), h('span', {class: 'id grow'}, version.id),
              day ? h('span', {class: 'small faint num'}, monthDay(day)) : null),
            h('div', {class: 't'}, version.label),
            h('div', {class: 'row'}, spread(version.progress), tally(version.progress)));
        }));
    })),
    paused.length ? card(['阻塞、搁置与取消的版本', count(paused.length)],
      h('ul', {class: 'list'}, paused.map(version => h('li', null,
        h('span', {class: 'id'}, version.id),
        kindTag(version),
        h('div', {class: 'stack tight grow'},
          h('div', {class: 'row'},
            h('a', {class: 'title', href: '#/versions/' + encodeURIComponent(version.id)}, version.label),
            stageTag(version),
            version.previous_status_label
              ? h('span', {class: 'small faint'}, `原阶段：${version.previous_status_label}`) : null),
          version.status_reason
            ? h('div', {class: 'small muted table-reason', title: version.status_reason}, version.status_reason) : null),
        spread(version.progress), tally(version.progress))))) : null,
  ];
}

// 一行一个版本：各状态各有几项，方便横着比。
function versionTable(list) {
  const figure = (version, status) => {
    const number = version.progress.by_status[status] || 0;
    return h('td', {class: number ? 'num' : 'num faint'}, number);
  };
  return h('div', {class: 'versions-tbl-wrap'}, table(['编号', '版本', '阶段', '开始', '封版', '计划', '进度', '待认领', '进行中', '待审核', '已完成', '已上线', '发布'],
    list.map(version => h('tr', {class: version.status === 'dropped' ? 'off' : null},
      h('td', null, h('span', {class: 'id'}, version.id)),
      h('td', null, h('div', {class: 'row nowrap'},
        kindTag(version), h('a', {href: '#/versions/' + encodeURIComponent(version.id)}, version.label))),
      h('td', null, h('div', {class: 'stack tight'},
        h('div', {class: 'row nowrap'}, stageTag(version), dueTag(version)),
        version.status_reason
          ? h('span', {class: 'small muted table-reason', title: version.status_reason}, version.status_reason) : null)),
      h('td', {class: 'num'}, version.starts_on || h('span', {class: 'faint'}, '—')),
      h('td', {class: 'num nowrap', title: version.freezes_at ? `预期封版 ${fullTime(version.freezes_at)}` : null},
        version.freezes_at ? fullTime(version.freezes_at).slice(5) : h('span', {class: 'faint'}, '—')),
      h('td', {class: 'num'}, version.planned_on || h('span', {class: 'faint'}, '—')),
      h('td', {class: 'bar'}, h('div', {class: 'row nowrap'}, spread(version.progress), tally(version.progress))),
      ['todo', 'doing', 'reviewing', 'done', 'live'].map(status => figure(version, status)),
      h('td', {class: 'num'}, version.released_at ? monthDay(version.released_at) : h('span', {class: 'faint'}, '—'))))));
}

const VERSION_VIEWS = [['plan', '排期'], ['cards', '卡片'], ['board', '看板'], ['roadmap', '路线图'], ['table', '表格']];

export function versions() {
  let layout = layoutOf(VERSION_VIEWS, 'versions');
  // 未排期的工作项一并取回来数；这一份取不到不耽误版本照常显示。
  const UNPLANNED_LIMIT = 200;
  const load = async () => {
    const [list, loose] = await Promise.all([
      get('/versions'),
      get('/items', {version: '-', status: ['draft', 'todo', 'doing', 'reviewing'], limit: UNPLANNED_LIMIT}).catch(() => null),
    ]);
    return {list, loose};
  };
  return page(load, ({list, loose}, redraw) => {
    const unplanned = () => (loose ? unplannedPanel(loose, UNPLANNED_LIMIT) : null);
    const running = list.filter(version => ACTIVE_VERSIONS.includes(version.status));
    // 排期里列哪些版本由管理者定：一个版本一个勾，改了的逐个存。后端还没有这一项时不给按钮。
    const chooseListed = () => ask({
      title: '排期里显示哪些版本',
      fields: running.map(version => ({
        name: version.id, kind: 'check', value: version.scheduled !== false, label: `${version.label}（${version.kind_label}）`})),
      submit: async values => {
        for (const version of running) {
          const wanted = values[version.id] !== false;
          if (wanted === (version.scheduled !== false)) continue;
          await patch(path('versions', version.id), {scheduled: wanted});
          version.scheduled = wanted;
        }
        return true;
      },
    }).then(saved => { if (saved) redraw(); });
    const unlisted = hidden => h('div', {class: 'plan-unlisted'}, h('span', null, '未列入排期'),
      hidden.map(version => h('a', {href: '#/versions/' + encodeURIComponent(version.id)}, version.label)));
    const grouped = () => {
      const active = running;
      const listed = active.filter(version => version.scheduled !== false);
      const aside = list.filter(version => version.status === 'shelved' || version.status === 'dropped');
      const shipped = list.filter(version => version.status === 'released' || version.status === 'reviewed');
      return [
        active.length ? (layout === 'plan'
          ? [schedulePanel(listed, deskDate(), false), listed.length < active.length ? unlisted(active.filter(version => !listed.includes(version))) : null]
          : h('div', {class: 'grid'}, active.map(versionCard))) : null,
        unplanned(),
        aside.length
          ? [h('div', {class: 'head'}, h('h2', null, '已搁置与已取消')), h('div', {class: 'grid'}, aside.map(versionCard))]
          : null,
        shipped.length
          ? [h('div', {class: 'head'}, h('h2', null, '已发布')), h('div', {class: 'grid'}, shipped.map(versionCard))]
          : null,
      ];
    };
    const draw = {plan: grouped, cards: grouped, board: () => stageBoard(list), roadmap: () => roadmap(list), table: () => versionTable(list)};
    return [
      h('div', {class: 'head'},
        h('h1', {class: 'grow'}, '版本'),
        list.length ? segmented(VERSION_VIEWS, layout, key => {
          layout = key;
          keep('versions', key);
          redraw();
        }) : null,
        manages() && layout === 'plan' && running.some(version => 'scheduled' in version)
          ? h('button', {class: 'btn', onclick: chooseListed}, '排期显示') : null,
        manages() ? h('button', {class: 'btn primary', onclick: newVersion}, '新建版本') : null),
      list.length ? draw[layout]() : [none(), unplanned()],
      list.length && layout !== 'plan' && layout !== 'cards' ? unplanned() : null,
    ];
  });
}

// ---- 工作项的几种看法：表格、看板、泳道。版本页和工作项页共用。

const LANES = ['draft', 'todo', 'doing', 'reviewing', 'done', 'live'];

// 一张卡。跨版本看时写上版本（version）；按人分行时不再写人（who 为 false），只写认领它的 Agent。
function ticket(item, {version = false, who = true} = {}) {
  const steps = item.steps; // 按管线分步的工作项：写做完了几步；它本身不用指派，没有执行者就不占一行。
  const marks = flags(item);
  const claim = item.claim;
  const foot = [
    who ? (steps && !item.assignee ? null : hands(item))
      : claim ? (claim.agent ? agentChip(claim.agent) : h('span', {class: 'chip none'}, '手工')) : null,
    version && item.version ? h('span', {class: 'tag'}, item.version.label) : null,
    item.revisions.length ? revisionCell(item.revisions, {empty: false, interactive: false}) : null,
  ].flat().filter(Boolean);
  const look = ['ticket', item.parent_id ? 'sub' : '', item.blocker ? 'is-blocked' : ''].filter(Boolean).join(' ');
  return h('button', {class: look, onclick: () => hooks.open(item.id)},
    h('div', {class: 'row'},
      h('span', {class: 'id'}, item.id),
      item.parent_id ? h('span', {class: 'id', title: `主项 ${item.parent_id}，点开卡片后顶上可以回到它`}, '↳ ' + item.parent_id) : null,
      item.kind ? h('span', {class: 'tag'}, item.kind) : null,
      steps ? h('span', {class: 'tag'}, `${steps.finished}/${steps.total} 步`) : null,
      item.children ? h('span', {class: 'kids-mark'}, `${item.children} 子项`) : null,
      item.starts_on && !item.started_at
        ? h('span', {class: 'small faint num', title: `开始日期 ${item.starts_on}`}, item.starts_on.slice(5) + ' 开始') : null),
    h('div', {class: 't'}, item.title),
    item.tags && item.tags.length ? tagPills(item.tags, {max: 3}) : null,
    marks.length ? h('div', {class: 'row'}, marks) : null,
    foot.length ? h('div', {class: 'row'}, foot) : null);
}

// 不在列里的（搁置的、放弃的）列在看板和泳道下面。
const aside = (items, lanes) => {
  const rest = items.filter(item => !lanes.includes(item.status));
  return rest.length ? listCard('搁置和放弃的', rest, item => itemLine(item, statusTag(item))) : null;
};

// 看板：每个状态一列。展示全量 6 列时，空的「草案」和「已上线」列自动收起，避免把卡片挤窄。
function board(items, {lanes = LANES, ...shown} = {}) {
  const columns = lanes === LANES
    ? lanes.filter(status => ['todo', 'doing', 'reviewing', 'done'].includes(status) || items.some(item => item.status === status))
    : lanes;
  return [
    h('div', {class: 'board', style: `--lanes:${columns.length}`}, columns.map(status => {
      const list = items.filter(item => item.status === status);
      return h('div', {class: 'lane'},
        h('div', {class: 'lane-title'}, statusName(status), h('span', {class: 'num'}, list.length)),
        list.map(item => ticket(item, shown)));
    })),
    aside(items, columns),
  ];
}

// 泳道：一行一个人或一个版本，一列一个状态，看得出谁手上有什么、各做到哪了。
// 没有内容的状态不占一列，待认领、进行中、待审核这三列一直在。
function swim(items, groups, {lanes = LANES, ...shown} = {}) {
  const placed = groups.flatMap(group => group.items); // 分到行里的才算数，列头的数和下面的卡片对得上。
  const filled = lanes.filter(status =>
    ['todo', 'doing', 'reviewing'].includes(status) || placed.some(item => item.status === status));
  const columns = filled.length ? filled : lanes;
  const rows = groups.map(group => ({...group, items: group.items.filter(item => columns.includes(item.status))}))
    .filter(group => group.items.length);
  return [
    rows.length ? h('div', {class: 'swim-wrap'}, h('div', {class: 'swim', style: `--lanes:${columns.length}`},
      h('div', {class: 'swim-top'}),
      columns.map(status => h('div', {class: 'swim-top'},
        statusName(status), h('span', {class: 'num'}, placed.filter(item => item.status === status).length))),
      rows.map(group => [
        h('div', {class: 'swim-side'}, group.head, h('span', {class: 'small faint num'}, group.items.length)),
        columns.map(status => h('div', {class: 'swim-cell'},
          group.items.filter(item => item.status === status).map(item => ticket(item, shown)))),
      ]))) : none(),
    aside(items, columns),
  ];
}

// 按执行者分行。没指派的排最前，其余按成员名单的顺序。按管线分步、本身没指派的工作项不算：要人做的是它的步骤。
function byPerson(items) {
  const groups = new Map();
  for (const item of items) {
    if (isContainer(item) && !item.assignee) continue;
    const key = item.assignee ? item.assignee.id : '';
    if (!groups.has(key)) groups.set(key, {head: personChip(item.assignee), items: []});
    groups.get(key).items.push(item);
  }
  const place = id => (id ? session.members.findIndex(member => member.id === id) + 1 || session.members.length + 1 : 0);
  return [...groups.entries()].sort(([left], [right]) => place(left) - place(right)).map(([, group]) => group);
}

// 按版本分行，顺序和版本页一样：没发布的按计划日期在前，没排期的排最后。
function byVersion(items, versions) {
  const groups = new Map();
  for (const item of items) {
    const key = item.version ? item.version.id : '';
    if (!groups.has(key)) groups.set(key, {version: item.version, items: []});
    groups.get(key).items.push(item);
  }
  const place = id => {
    const at = versions.findIndex(version => version.id === id);
    return id ? (at < 0 ? versions.length : at) : versions.length + 1;
  };
  return [...groups.entries()].sort(([left], [right]) => place(left) - place(right)).map(([id, group]) => {
    const full = versions.find(version => version.id === id);
    const head = !id ? h('span', {class: 'chip none'}, '未排期') : [
      h('a', {class: 'title', href: '#/versions/' + encodeURIComponent(id)}, group.version.label),
      full ? [stageTag(full), spread(full.progress)] : null,
    ];
    return {head, items: group.items};
  });
}

// 表格委托给 worklist.js，统一支持主子任务树形折叠、分组、列定制、标签点击、排序和批量勾选。
const foldedFamilies = new Set();
function itemTable(allRows, options = {}) {
  const {
    version = true, onTagClick = null, sort = 'id', onSort = null, pick = null,
    group = '', columns = null, collapsed = foldedFamilies,
  } = options;
  const cols = (columns || defaultColumns).filter(key => version || key !== 'version');
  return workItemTable(allRows, cols, {group, collapsed, sort, onSort, pick, onTagClick});
}

function releaseList(data) {
  const version = data.version;
  const boss = manages();
  // 套用了管线的上级工作项不单独勾选：上线的是它的各个步骤。
  const work = data.items.filter(item => !isContainer(item));
  const done = work.filter(item => item.status === 'done');
  const chosen = data.release;
  // 版本里还有没做完的就不能发布：做完、改排到别的版本或搁置之后才行。
  const pending = chosen.unfinished || [];
  const release = async () => {
    const recorded = await ask({
      title: `标记 ${version.label} 已发布`,
      intro: `清单里的 ${chosen.items.length} 项将标为已上线，之后不能撤回。`,
      submitLabel: '确认已发布',
      fields: [{name: 'note', label: '发布说明', kind: 'area', placeholder: '包号、渠道、发布时间'}],
      submit: values => post(path('versions', version.id, 'release'), {note: values.note}),
    });
    if (recorded) {
      toast('已记录发布');
      hooks.changed();
    }
  };
  return [
    done.length
      ? table(['上线', '编号', '工作项', '执行者', '修订号'], done.map(item => h('tr', null,
        h('td', null, h('input', {
          type: 'checkbox', checked: item.selected, disabled: !boss, 'aria-label': `${item.id} 随版本上线`,
          onchange: event => act(() => post(path('items', item.id, event.target.checked ? 'select' : 'unselect'))),
        })),
        h('td', null, h('span', {class: 'id'}, item.id)),
        h('td', {class: 'wide'}, itemButton(item)),
        h('td', null, personChip(item.assignee)),
        h('td', null, item.revisions.length
          ? revisionCell(item.revisions)
          : h('span', {class: 'tag warn'}, '未登记')))))
      : h('div', {class: 'empty'}, '暂无已完成的工作项'),
    pending.length ? h('div', {class: 'banner warn'},
      `还有 ${pending.length} 项没完成：`,
      pending.slice(0, 10).flatMap((id, at) => [at ? '、' : '', itemButton({id}, id)]),
      pending.length > 10 ? '等' : '',
      '。做完、改排到别的版本或搁置后才能发布') : null,
    h('div', {class: 'releasebox'},
      h('b', null, `本次上线 ${chosen.items.length} 项`),
      chosen.items.length ? mergeList(data.merge, chosen) : null,
      boss ? h('div', {class: 'row'},
        h('button', {class: 'btn primary', disabled: !chosen.items.length || pending.length > 0, onclick: release},
          '标记已发布')) : null),
  ];
}

const FINDING_STYLE = {stop: ['bad', '问题'], warn: ['warn', '留意'], info: ['', '提示']};

// 合并指令与合并前检查出的问题。merge 还没取到时先占个位。
function mergeList(merge, chosen) {
  if (!merge) return h('div', {class: 'small faint'}, '检查中…');
  if (merge.failed) {
    return [
      h('div', {class: 'banner bad'}, merge.failed),
      chosen.revisions.length ? h('span', {class: 'revlist'}, revisionList(chosen.revisions)) : null,
    ];
  }
  const vcsInfo = merge.vcs || merge.svn;
  const vcsName = vcsInfo.kind === 'git' ? 'Git' : vcsInfo.kind === 'svn' ? 'SVN' : '代码仓库';
  return [
    merge.findings.length ? h('ul', {class: 'list findings'}, merge.findings.map(finding => {
      const [style, label] = FINDING_STYLE[finding.level] || FINDING_STYLE.info;
      return h('li', null,
        h('span', {class: `tag ${style}`}, label),
        h('div', {class: 'stack tight grow'},
          h('span', null, finding.text),
          finding.files.length ? h('div', {class: 'files'}, finding.files.join('\n')) : null),
        finding.items.map(id => itemButton({id}, id)));
    })) : null,
    merge.command
      ? [
        code(merge.command, '合并指令'),
        h('div', {class: 'row'},
          h('button', {class: 'btn mini', onclick: () => copy(merge.spec, vcsInfo.kind === 'git' ? '提交哈希' : '修订号')},
            vcsInfo.kind === 'git' ? '只复制提交哈希' : '只复制修订号'))]
      : h('div', {class: 'small faint'}, vcsInfo.single_branch ? '单分支模式不生成 cherry-pick 指令' : '没有要合并的提交'),
    // 没连代码仓库时要说一声，不然会以为上面已经是全部问题。
    vcsInfo.connected ? null : h('div', {class: 'small faint'},
      vcsInfo.configured ? `${vcsInfo.error}。只查了平台里登记的内容` : `未连 ${vcsName}，只查了平台里登记的内容`),
  ];
}

function shipped(data) {
  const record = data.shipped;
  if (!record) return h('div', {class: 'empty'}, '无发布记录');
  return [
    h('div', {class: 'releasebox'},
      h('b', null, `${fullTime(record.at)} 发布，${record.items.length} 项上线`),
      h('div', {class: 'row small'}, personChip(record.by), '标记'),
      record.notes ? h('div', {class: 'pre'}, record.notes) : null,
      record.revisions.length
        ? h('div', {class: 'row'},
          h('span', {class: 'revlist grow'}, revisionList(record.revisions)),
          h('button', {class: 'btn mini', onclick: () => copy(record.revisions.join(','), '修订号')}, '复制修订号'))
        : null),
    table(['编号', '工作项', '修订号'], record.items.map(item => h('tr', null,
      h('td', null, h('span', {class: 'id'}, item.id)),
      h('td', {class: 'wide'}, itemButton(item)),
      h('td', null, revisionCell(item.revisions))))),
  ];
}

function pausedReleaseList(data) {
  const version = data.version;
  const work = data.items.filter(item => !isContainer(item));
  const done = work.filter(item => item.status === 'done');
  const tone = version.status === 'blocked' ? 'bad' : version.status === 'shelved' ? 'warn' : 'hold';
  return [
    h('div', {class: `banner ${tone}`},
      `当前版本处于「${version.status_label}」，暂停勾选发布清单与标记发布。请先在上方恢复推进后再执行发布。`),
    done.length
      ? table(['已勾选', '编号', '工作项', '执行者', '修订号'], done.map(item => h('tr', null,
        h('td', null, item.selected ? h('span', {class: 'tag info'}, '✓') : h('span', {class: 'faint'}, '—')),
        h('td', null, h('span', {class: 'id'}, item.id)),
        h('td', {class: 'wide'}, itemButton(item)),
        h('td', null, personChip(item.assignee)),
        h('td', null, item.revisions.length
          ? revisionCell(item.revisions)
          : h('span', {class: 'tag warn'}, '未登记')))))
      : h('div', {class: 'empty'}, '暂无已完成的工作项'),
  ];
}

// 筛选条里的标签行。一行放不下时先收成一行，行尾给「更多」；收起的里面有选中的，「更多」上写出来。
// state.open 记着展开没有，筛选条重画时不变。
function tagFilterRow(badges, state, extra = null) {
  const flow = h('div', {class: `tag-flow${state.open ? ' open' : ''}`}, badges);
  const more = h('button', {type: 'button', class: 'fchip more', hidden: true, onclick: () => {
    state.open = !state.open;
    flow.classList.toggle('open', state.open);
    measure();
  }});
  function measure() {
    const head = flow.firstElementChild;
    if (!head || !flow.isConnected) return;
    const below = [...flow.children].filter(node => node.offsetTop > head.offsetTop);
    const chosen = below.filter(node => node.classList.contains('on')).length;
    more.hidden = !below.length;
    more.textContent = state.open ? '收起' : `更多 +${below.length}${chosen ? `（已选 ${chosen}）` : ''}`;
    more.classList.toggle('on', !state.open && chosen > 0);
    more.setAttribute('aria-expanded', String(state.open));
  }
  let frame = 0;
  const ro = new ResizeObserver(() => {
    if (!flow.isConnected) {
      ro.disconnect();
      return;
    }
    if (frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      if (!flow.isConnected) {
        ro.disconnect();
        return;
      }
      measure();
    });
  });
  ro.observe(flow);
  return h('div', {class: 'filter-group tags'}, h('span', {class: 'small faint'}, '标签'), flow, more, extra);
}
const versionTagStrip = {open: false};

const QUICK_FLAGS = [
  ['blocked', '阻塞'],
  ['returned', '被退回'],
  ['start_due', '该开工'],
  ['waiting', '等前置'],
  ['selected', '已勾发布'],
  ['no_revision', '无修订号'],
  ['untagged', '未打标签'],
];

const SORT_OPTIONS = [
  ['id', '按编号'],
  ['updated', '最近更新'],
  ['starts_on', '开始日期'],
  ['status', '按状态'],
];

function matchesLocalFlag(item, flag) {
  switch (flag) {
    case 'blocked': return !!item.blocker;
    case 'returned': return !!item.returned;
    case 'start_due': return !!item.start_due;
    case 'waiting': return !!(item.waiting_on && item.waiting_on.length);
    case 'selected': return !!item.selected;
    case 'no_revision': return !(item.revisions && item.revisions.length);
    case 'has_revision': return !!(item.revisions && item.revisions.length);
    case 'untagged': return !(item.tags && item.tags.length);
    default: return true;
  }
}

export function versionView(id) {
  let tab = 'board';
  const filterState = {q: '', assignee: '', status: '', tags: new Set(), flags: new Set()};
  const bodyBox = h('div', {class: 'stack'});
  const filterStripBox = h('div');
  const vSearch = h('input', {
    type: 'search', placeholder: '筛选本版本工作项…',
    oninput: () => {
      filterState.q = vSearch.value.trim().toLowerCase();
      paintTab();
    },
  });
  let currentData = null;

  function filteredItems(itemsList) {
    return itemsList.filter(item => {
      if (filterState.status && item.status !== filterState.status) return false;
      if (filterState.assignee === '-' && item.assignee) return false;
      if (filterState.assignee && filterState.assignee !== '-' && item.assignee?.id !== filterState.assignee) return false;
      if (filterState.tags.size) {
        const itemTags = item.tags || [];
        if (![...filterState.tags].some(tag => itemTags.includes(tag))) return false;
      }
      for (const flag of filterState.flags) {
        if (!matchesLocalFlag(item, flag)) return false;
      }
      if (filterState.q) {
        const hay = [item.id, item.title, item.kind, ...(item.tags || [])].join(' ').toLowerCase();
        if (!hay.includes(filterState.q)) return false;
      }
      return true;
    });
  }

  function paintTab() {
    if (!currentData) return;
    const data = currentData;
    const version = data.version;
    const open = BEFORE_RELEASE.includes(version.status);
    const paused = PAUSED_VERSIONS.includes(version.status);
    const filterable = ['board', 'people', 'schedule', 'table', 'flow'].includes(tab) && data.items.length > 0;
    const visible = filterable ? filteredItems(data.items) : data.items;
    const activeFilters = !!(filterState.q || filterState.assignee || filterState.status || filterState.tags.size || filterState.flags.size);

    const toggleTag = name => {
      if (filterState.tags.has(name)) filterState.tags.delete(name);
      else filterState.tags.add(name);
      paintTab();
    };
    const toggleFlag = key => {
      if (filterState.flags.has(key)) filterState.flags.delete(key);
      else filterState.flags.add(key);
      paintTab();
    };

    if (filterable) {
      const presentTags = [...new Set(data.items.flatMap(item => item.tags || []))];
      const membersInVersion = [...new Map(
        data.items.filter(item => item.assignee).map(item => [item.assignee.id, item.assignee.name]),
      ).entries()];
      const vAssignee = select([['', '全部成员'], ['-', '未指派'], ...membersInVersion], filterState.assignee, {
        onchange: event => {
          filterState.assignee = event.target.value;
          paintTab();
        },
      });
      const vStatus = select([['', '全部状态'], ...ITEM_STATUSES], filterState.status, {
        onchange: event => {
          filterState.status = event.target.value;
          paintTab();
        },
      });
      fill(filterStripBox,
        h('div', {class: 'version-filter-bar'},
          h('div', {class: 'filters'},
            vSearch, vStatus, vAssignee,
            h('span', {class: 'small muted num'}, activeFilters ? `筛选出 ${visible.length} / ${data.items.length} 项` : `共 ${data.items.length} 项`),
            activeFilters ? h('button', {
              type: 'button', class: 'btn mini ghost',
              onclick: () => {
                filterState.q = '';
                vSearch.value = '';
                filterState.assignee = '';
                filterState.status = '';
                filterState.tags.clear();
                filterState.flags.clear();
                paintTab();
              },
            }, '清空筛选') : null),
          h('div', {class: 'filter-strip'},
            presentTags.length ? tagFilterRow(presentTags.map(name => tagBadge(name, {
              active: filterState.tags.has(name), compact: true, onclick: toggleTag,
            })), versionTagStrip) : null,
            h('div', {class: 'filter-group'},
              h('span', {class: 'small faint'}, '快捷'),
              [['blocked', '阻塞'], ['returned', '被退回'], ['no_revision', '无修订号'], ['untagged', '未打标签']]
                .map(([key, label]) => h('button', {
                  type: 'button', class: `fchip${filterState.flags.has(key) ? ' on' : ''}`,
                  'aria-pressed': String(filterState.flags.has(key)),
                  onclick: () => toggleFlag(key),
                }, label))))));
    } else {
      fill(filterStripBox);
    }

    const empty = ['board', 'people', 'schedule', 'table'].includes(tab) && !visible.length;
    const lanePick = filterState.status ? {lanes: [filterState.status]} : {};
    fill(bodyBox,
      empty ? h('div', {class: 'empty'}, activeFilters ? '没有符合筛选条件的工作项' : '暂无') : null,
      tab === 'board' && visible.length ? board(visible, lanePick) : null,
      tab === 'people' && visible.length ? swim(visible, byPerson(visible), {who: false, ...lanePick}) : null,
      tab === 'schedule' && visible.length ? schedule(visible, {[version.id]: version.planned_on}) : null,
      tab === 'table' && visible.length ? itemTable(visible, {version: false, onTagClick: toggleTag}) : null,
      tab === 'flow' ? flowTab({...data, items: visible}) : null,
      tab === 'release' ? (open ? releaseList(data) : paused ? pausedReleaseList(data) : shipped(data)) : null,
      tab === 'events' ? card(null, timeline(data.events)) : null);
  }

  const view = page(async () => {
    const [data] = await Promise.all([get(path('versions', id)), loadTags()]);
    hooks.seen({kind: 'version', id: data.version.id, title: data.version.label});
    // 合并清单要去问 SVN，只在看发布清单时取；取不到不影响页面的其他部分。
    const merge = tab === 'release' && BEFORE_RELEASE.includes(data.version.status)
      ? await get(path('versions', id, 'merge-list')).catch(error => ({failed: error.message}))
      : null;
    // 查的时刻每次都不同，留着它页面会为了一个不显示的时间反复重画。
    if (merge && merge.svn) delete merge.svn.checked_at;
    return {...data, merge};
  }, (data, redraw) => {
    currentData = data;
    const version = data.version;
    const boss = manages();
    const open = BEFORE_RELEASE.includes(version.status);
    const paused = PAUSED_VERSIONS.includes(version.status);
    const unreleased = open || paused;
    const scoping = OPEN_SCOPE.includes(version.status);
    const show = key => {
      tab = key;
      redraw();
      if (key === 'release' && open && !data.merge) view.refresh();
    };
    const tabs = [
      ['board', '看板', data.items.length],
      ['people', '按人', null],
      ['schedule', '时间线', null],
      ['table', '表格', null],
      ['flow', '流程', null],
      ['release', unreleased ? '发布清单' : '发布记录', unreleased ? data.release.items.length : data.shipped ? data.shipped.items.length : 0],
      ['events', '动态', null],
    ];
    const addHint = scoping ? null
      : paused
        ? (boss ? `当前处于「${version.status_label}」，暂停新增范围。请先恢复版本到「开发中」` : `当前处于「${version.status_label}」，暂停新增范围`)
        : (boss ? '范围已定。要加内容，先把阶段调回「开发中」' : '范围已定，要加内容请找管理者');
    paintTab();
    return [
      h('div', {class: 'crumb'}, h('a', {href: '#/versions'}, '版本'), ' / ', version.id),
      h('div', {class: 'head'},
        kindTag(version), h('h1', {class: 'grow'}, version.label),
        boss ? h('button', {class: 'btn', onclick: async () => {
          if (await editVersion(version)) hooks.changed();
        }}, '编辑') : null,
        // 冻结或暂停期间范围不再变：按钮留着但点不了，悬停时说明怎么办。只读角色隐藏新建入口。
        unreleased && canWrite() ? h('button', {
          class: 'btn primary', disabled: !scoping,
          title: addHint,
          onclick: () => newItem({version: version.id}),
        }, '新建工作项') : null),
      h('div', {class: 'meta'},
        period(version) ? h('span', null, period(version)) : null, dueTag(version), freezeNote(version),
        version.batch ? h('span', null, `批次 ${version.batch}`) : null,
        h('span', null, `${version.progress.finished} / ${version.progress.total} 完成`),
        version.released_at ? h('span', null, `${fullTime(version.released_at)} 发布`) : null),
      version.notes ? (() => {
        const longNotes = version.notes.length > 260 || version.notes.split('\n').length > 4;
        if (!longNotes) return h('p', {class: 'muted pre'}, version.notes);
        const body = h('p', {class: 'muted pre version-notes-body folded'}, version.notes);
        const toggle = h('button', {
          type: 'button', class: 'btn mini ghost', 'aria-expanded': 'false',
          onclick: () => {
            const folded = body.classList.toggle('folded');
            toggle.textContent = folded ? '展开全部说明' : '收起说明';
            toggle.setAttribute('aria-expanded', String(!folded));
          },
        }, '展开全部说明');
        return h('div', {class: 'version-notes'}, body, toggle);
      })() : null,
      versionStatusBanner(version),
      stageTrack(version, {toRelease: () => show('release')}),
      h('div', {class: 'tabs'}, tabs.map(([key, label, number]) => h('button', {
        class: tab === key ? 'on' : '', onclick: () => show(key),
      }, label, number == null ? null : h('span', {class: 'count'}, number)))),
      filterStripBox,
      bodyBox,
    ];
  });
  return view;
}

// ---- 工作项

const OTHER_KIND = '*'; // 工种筛选里的「其他」：填了工种，但不是固定的那六种
const ITEM_VIEWS = [['table', '表格'], ['board', '看板'], ['people', '按人'], ['versions', '按版本'], ['schedule', '时间线']];
const COMMIT_STATES = [['unlinked', '未关联'], ['linked', '已关联'], ['ignored', '已忽略']];

// 把一个提交挂到工作项上。修订号在开工后、上线前登记；按管线分步的工作项本身不登记，执行者只能登记到自己的工作项上。
async function linkCommit(commit) {
  const me = session.me.id;
  let candidates;
  try {
    candidates = (await get('/items', {status: ['doing', 'reviewing', 'done'], limit: 200}))
      .filter(item => !isContainer(item) && (manages() || (item.assignee && item.assignee.id === me)));
  } catch (error) {
    toast(error.message, true);
    return;
  }
  if (!candidates.length) {
    toast('没有可以挂的工作项', true);
    return;
  }
  const revLabel = formatRevision(commit.revision);
  const linked = await ask({
    title: `${revLabel} 挂到工作项`, intro: commit.summary, submitLabel: '挂上',
    fields: [{
      name: 'item', label: '工作项', kind: 'select', required: true,
      options: candidates.map(item => [item.id, `${item.id} ${item.title}`]),
    }],
    submit: values => post(path('commits', commit.revision, 'link'), {item: values.item}),
  });
  if (linked) hooks.changed();
}

// 平台从开发分支读到的提交。说明里写了工作项编号的已经自己挂上了；没写的在这里挂，或者由管理者忽略。
function commitTable(commits) {
  const boss = manages();
  const set = (commit, action) => () => act(() => post(path('commits', commit.revision, action)));
  return table(['修订号 / Commit', '提交人', '时间', '说明', '文件', ''], commits.map(commit => h('tr', null,
    h('td', null, h('span', {class: 'id', title: formatRevision(commit.revision, {short: false})}, formatRevision(commit.revision))),
    h('td', null, commit.author ? h('span', {class: 'chip'}, commit.author) : null),
    h('td', null, commit.at ? since(commit.at) : null),
    h('td', {class: 'wide'}, h('div', {class: 'stack tight'},
      h('span', {class: 'pre'}, commit.summary),
      // 说明里写了编号却没挂上的原因，不说的话会以为平台漏了。
      commit.note ? h('span', {class: 'small note-warn'}, commit.note) : null)),
    h('td', {class: 'num'}, commit.files),
    h('td', null, h('div', {class: 'row end nowrap'},
      commit.items.map(item => itemButton(item, item.id)),
      commit.state === 'unlinked' && canWrite() ? h('button', {class: 'btn mini', onclick: () => linkCommit(commit)}, '挂到工作项') : null,
      commit.state === 'unlinked' && boss ? h('button', {class: 'btn mini ghost', onclick: set(commit, 'ignore')}, '忽略') : null,
      commit.state === 'ignored' && boss ? h('button', {class: 'btn mini', onclick: set(commit, 'restore')}, '恢复') : null)))));
}

// 结果构成条：当前筛出来的这些工作项各状态占多少、都在谁手上。点状态就只看那一种（pickStatus）；
// current 是现在选着的状态页签，已经只看这一种时那一格不用再点。
const MIX_ORDER = ['draft', 'todo', 'doing', 'checking', 'reviewing', 'done', 'live', 'shelved', 'dropped'];
function resultMix(rows, {clipped, current, pickStatus}) {
  const byStatus = new Map();
  const byPerson = new Map();
  for (const item of rows) {
    if (!byStatus.has(item.status)) {
      byStatus.set(item.status, {key: item.status, count: 0,
        label: (ITEM_STATUSES.find(([key]) => key === item.status) || [])[1] || item.status_label || item.status});
    }
    byStatus.get(item.status).count++;
    const who = item.assignee ? item.assignee.id : '-';
    if (!byPerson.has(who)) byPerson.set(who, {name: item.assignee ? item.assignee.name : '未指派', nobody: !item.assignee, count: 0});
    byPerson.get(who).count++;
  }
  const place = key => (MIX_ORDER.indexOf(key) + 1 || MIX_ORDER.length + 1);
  const statuses = [...byStatus.values()].sort((a, b) => place(a.key) - place(b.key));
  const people = [...byPerson.values()].sort((a, b) => a.nobody - b.nobody || b.count - a.count);
  const most = Math.max(...people.map(person => person.count));
  const stuck = rows.filter(item => item.blocker).length;
  const tabbed = key => ITEM_STATUSES.some(([status]) => status === key);
  return h('div', {class: 'result-mix', role: 'group', 'aria-label': '当前结果的构成'},
    h('div', {class: 'mix-part'},
      h('span', {class: 'mix-title'}, clipped ? '前 ' : '本页 ', h('b', null, rows.length), ' 项'),
      h('span', {class: 'spread mix-bar', role: 'img',
        'aria-label': statuses.map(entry => `${entry.label} ${entry.count}`).join(' · ')},
        statuses.map(entry => h('i', {class: 's-' + entry.key, style: `width:${entry.count / rows.length * 100}%`}))),
      h('span', {class: 'mix-legend'}, statuses.map(entry => h('button', {
        class: 'mix-key', title: `只看${entry.label}`, disabled: !tabbed(entry.key) || current === entry.key,
        onclick: () => pickStatus(entry.key),
      }, h('i', {class: 's-' + entry.key, 'aria-hidden': 'true'}), entry.label, h('b', null, entry.count)))),
      stuck ? h('span', {class: 'mix-stuck'}, h('i', {'aria-hidden': 'true'}), '阻塞 ', h('b', null, stuck)) : null),
    h('div', {class: 'mix-part'},
      h('span', {class: 'mix-title'}, '在谁手上'),
      people.slice(0, 5).map(person => h('span', {
        class: person.nobody ? 'mix-person nobody' : 'mix-person', title: `${person.name} ${person.count} 项`,
      }, h('span', {class: 'mix-name'}, person.name),
      h('span', {class: 'mix-meter', 'aria-hidden': 'true'}, h('i', {style: `width:${person.count / most * 100}%`})),
      h('b', null, person.count))),
      people.length > 5 ? h('span', {class: 'mix-more'}, `另有 ${people.length - 5} 人`) : null));
}

// 表格下面一行按键提示；能批量操作（有勾选框）时才写 X。
const tableKeys = pickable => h('div', {class: 'tbl-keys'},
  h('span', null, keycap('J'), keycap('K'), '上下移动'), h('span', null, keycap('Enter'), '打开'),
  pickable ? h('span', null, keycap('X'), '勾选') : null);

export function items() {
  const me = session.me;
  const results = h('div', {class: 'stack'}, loading(8));
  const views = h('div');
  const filterStrip = h('div', {class: 'filter-strip'});
  let serial = 0;
  let listed = false; // 版本筛选里的选项填过了
  let drawn = false;
  let shown = '';
  let typing;
  let rows = [];
  let known = []; // 版本名单：筛选要用，按版本分行时还要它的阶段和进度。
  let clipped = false; // 平台只给了前 200 条
  let svn = false; // 平台连着 SVN 时才有「提交」这一种看法。
  // 筛选条件写在地址里（#/items?status=doing&version=V-7…）：把地址发给别人看到的是同一份结果，
  // 从工作项或版本页退回来也还是离开时的筛选。这里先按地址把各项摆好。
  const asked = new URLSearchParams(location.hash.split('?')[1] || '');
  const among = (options, wanted, fallback) => (options.some(([key]) => key === wanted) ? wanted : fallback);
  let selectedTags = new Set(asked.getAll('tag'));
  let tagMode = asked.get('tag_mode') === 'all' ? 'all' : 'any';
  let selectedFlags = new Set(asked.getAll('flag').filter(flag => QUICK_FLAGS.some(([key]) => key === flag)));
  const tagStrip = {open: false}; // 标签行展开着没有
  // 工作台上的「未关联提交」带着 ?commits 过来，直接看提交。
  const explicitView = asked.has('view');
  let layout = (asked.has('commits') || asked.get('view') === 'commits') ? 'commits'
    : among(ITEM_VIEWS, asked.get('view'), layoutOf(ITEM_VIEWS, 'items'));

  const search = h('input', {type: 'search', 'aria-label': '搜索工作项', placeholder: '搜索编号、标题、目标、标签、工种', value: asked.get('q') || '', oninput: () => {
    clearTimeout(typing);
    typing = setTimeout(refresh, 250);
  }});
  // 状态用一排页签来选（见 drawTabs），这个下拉只用来记着选的是哪个，不放进页面。地址里的 all 表示全部状态。
  const STATUS_TABS = [['open', '未完成'], ...ITEM_STATUSES, ['', '全部']];
  const status = select(STATUS_TABS, asked.get('status') === 'all' ? '' : among(STATUS_TABS, asked.get('status'), 'open'));
  const statusTabs = h('div', {class: 'tabs status-tabs', role: 'group', 'aria-label': '按状态筛选'});
  const version = select([['', '全部版本'], ['-', '未排期']], '', {onchange: () => refresh()});
  // 版本名单要等取回来才有；地址里指定了版本就先占一个位置，名单到了再补上名字。
  if (asked.get('version') && asked.get('version') !== '-') version.append(h('option', {value: asked.get('version')}, asked.get('version')));
  version.value = asked.get('version') || '';
  const others = session.members.filter(member => member.id !== me.id && member.role !== 'viewer').map(member => [member.id, member.name]);
  const people = [['', '所有人'], [me.id, '我'], ['-', '未指派'], ...others];
  const assignee = select(people, among(people, asked.get('assignee'), ''), {onchange: () => refresh()});
  // 工种只列固定的六种，其余归入「其他」，细粒度分类交给标签。
  const crafts = [['', '全部工种'], ...CRAFTS.map(c => [c, c]), [OTHER_KIND, '其他'], ['-', '未填工种']];
  const kind = select(crafts, among(crafts, asked.get('kind'), ''), {onchange: () => refresh()});
  const sort = select(SORT_OPTIONS, among(SORT_OPTIONS, asked.get('sort'), 'id'), {'aria-label': '工作项排序', onchange: () => { saveDisplay(); refresh(); }});

  // 列表显示偏好（分组、列显示、默认排序）按成员保存在当前浏览器。
  const prefsKey = 'aipm.items.display.' + me.id;
  const knownCols = optionalColumns.map(([key]) => key);
  let displayPrefs = {group: '', columns: [...defaultColumns]};
  try {
    const saved = JSON.parse(localStorage.getItem(prefsKey) || '{}');
    if (['', 'status', 'assignee'].includes(saved.group)) displayPrefs.group = saved.group;
    if (Array.isArray(saved.columns)) {
      const valid = saved.columns.filter(col => knownCols.includes(col));
      if (valid.length) displayPrefs.columns = valid;
    }
    if (!asked.has('sort') && saved.sort && SORT_OPTIONS.some(([key]) => key === saved.sort)) sort.value = saved.sort;
  } catch { /* 使用默认显示 */ }
  function saveDisplay() {
    try {
      localStorage.setItem(prefsKey, JSON.stringify({group: displayPrefs.group, columns: displayPrefs.columns, sort: sort.value}));
    } catch { /* 浏览器禁止存储 */ }
  }
  const groupSelect = select([['', '不分组'], ['status', '按状态'], ['assignee', '按执行者']], displayPrefs.group, {
    'aria-label': '列表分组', onchange: () => {
      displayPrefs.group = groupSelect.value;
      saveDisplay();
      draw();
    },
  });
  const colChecks = optionalColumns.map(([key, label]) => {
    const box = h('input', {
      type: 'checkbox', checked: displayPrefs.columns.includes(key),
      onchange: () => {
        displayPrefs.columns = optionalColumns.map(([k]) => k).filter(k => (k === key ? box.checked : displayPrefs.columns.includes(k)));
        saveDisplay();
        draw();
      },
    });
    return {key, box, node: h('label', null, box, label)};
  });
  const displayPanel = h('div', {class: 'view-panel', hidden: true},
    h('label', null, '排序', sort),
    h('label', null, '分组', groupSelect),
    h('fieldset', {class: 'column-choices'}, h('legend', null, '显示列'), colChecks.map(entry => entry.node)));
  const displayBtn = h('button', {
    type: 'button', class: 'view-option', 'aria-expanded': 'false',
    onclick: () => {
      const open = displayPanel.hidden;
      displayPanel.hidden = !open;
      displayBtn.setAttribute('aria-expanded', String(open));
    },
  }, icon('columns', 15), '显示');
  const mineToggle = h('button', {
    type: 'button', class: 'quick-filter', 'aria-pressed': String(assignee.value === me.id),
    onclick: () => {
      assignee.value = assignee.value === me.id ? '' : me.id;
      mineToggle.setAttribute('aria-pressed', String(assignee.value === me.id));
      refresh();
    },
  }, '我的工作');

  // 现在的筛选写成地址里问号后面那一段；什么都没选就是空的。
  function queryText() {
    const next = new URLSearchParams();
    if (search.value.trim()) next.set('q', search.value.trim());
    if (status.value !== 'open') next.set('status', status.value || 'all');
    for (const [name, node] of [['version', version], ['assignee', assignee], ['kind', kind]]) {
      if (node.value) next.set(name, node.value);
    }
    if (sort.value !== 'id') next.set('sort', sort.value);
    for (const tag of selectedTags) next.append('tag', tag);
    if (selectedTags.size >= 2 && tagMode === 'all') next.set('tag_mode', 'all');
    for (const flag of selectedFlags) next.append('flag', flag);
    return next.toString();
  }
  // 换地址不换页：用 replaceState，不触发路由，也不往后退的历史里多塞一条。
  function writeAddress() {
    // 抽屉开着时地址是那个工作项的，不去动它。
    if (!node.isConnected || layout === 'commits' || !/^#\/items(\?|$)/.test(location.hash)) return;
    const params = new URLSearchParams(queryText());
    if (explicitView || layout !== ITEM_VIEWS[0][0]) params.set('view', layout);
    const text = params.toString();
    const address = '#/items' + (text ? '?' + text : '');
    if (location.hash !== address) history.replaceState(null, '', address);
  }
  function drawTabs() {
    statusTabs.hidden = layout === 'commits';
    fill(statusTabs, STATUS_TABS.map(([key, label]) => h('button', {
      class: key === status.value ? 'on' : '', 'aria-pressed': String(key === status.value),
      onclick: () => {
        if (status.value === key) return;
        status.value = key;
        drawTabs();
        refresh();
      },
    }, label, key === status.value && drawn ? h('span', {class: 'count'}, clipped ? '200+' : rows.length) : null)));
  }

  // 常用视图：保存当前筛选条件、布局、分组、排序与显示列，在本机同一账号下反复切换。
  function describeCurrentView() {
    const parts = [];
    const viewLabel = (ITEM_VIEWS.find(([k]) => k === layout) || ['', layout])[1];
    parts.push(viewLabel);
    const stLabel = (STATUS_TABS.find(([k]) => k === status.value) || ['', '全部'])[1];
    if (status.value !== 'open') parts.push(stLabel);
    if (assignee.value === me.id) parts.push('我的工作');
    else if (assignee.value) parts.push(assignee.selectedOptions[0]?.textContent || assignee.value);
    if (version.value) parts.push(version.selectedOptions[0]?.textContent || version.value);
    if (kind.value) parts.push(kind.selectedOptions[0]?.textContent || kind.value);
    if (selectedTags.size) parts.push('标签：' + [...selectedTags].join('、'));
    if (selectedFlags.size) parts.push([...selectedFlags].map(f => (QUICK_FLAGS.find(([k]) => k === f) || ['', f])[1]).join('、'));
    if (search.value.trim()) parts.push(`「${search.value.trim()}」`);
    if (displayPrefs.group) parts.push(displayPrefs.group === 'status' ? '按状态分组' : '按执行者分组');
    return parts.join(' · ') || '默认视图';
  }
  const savedViewsBtn = h('button', {
    type: 'button', class: 'view-option saved-trigger',
    onclick: () => savedViewsDialog(
      me.id,
      {
        q: search.value.trim(), status: status.value, version: version.value, assignee: assignee.value,
        kind: kind.value, sort: sort.value, tags: [...selectedTags], tagMode, flags: [...selectedFlags],
        layout, group: displayPrefs.group, columns: [...displayPrefs.columns],
      },
      describeCurrentView(),
      saved => {
        search.value = saved.q || '';
        status.value = among(STATUS_TABS, saved.status, 'open');
        version.value = saved.version || '';
        assignee.value = among(people, saved.assignee, '');
        mineToggle.setAttribute('aria-pressed', String(assignee.value === me.id));
        kind.value = among(crafts, saved.kind, '');
        sort.value = among(SORT_OPTIONS, saved.sort, 'id');
        selectedTags = new Set(Array.isArray(saved.tags) ? saved.tags : []);
        tagMode = saved.tagMode === 'all' ? 'all' : 'any';
        selectedFlags = new Set((Array.isArray(saved.flags) ? saved.flags : []).filter(f => QUICK_FLAGS.some(([k]) => k === f)));
        if (saved.layout && ITEM_VIEWS.some(([k]) => k === saved.layout)) {
          layout = saved.layout;
          keep('items', layout);
        }
        if (['', 'status', 'assignee'].includes(saved.group)) {
          displayPrefs.group = saved.group;
          groupSelect.value = saved.group;
        }
        if (Array.isArray(saved.columns)) {
          const valid = saved.columns.filter(c => knownCols.includes(c));
          if (valid.length) {
            displayPrefs.columns = valid;
            for (const entry of colChecks) entry.box.checked = valid.includes(entry.key);
          }
        }
        saveDisplay();
        drawSwitch();
        refresh();
      },
    ),
  }, icon('bookmark', 15), h('span', null, '常用视图'));
  function drawViews() {
    savedViewsBtn.hidden = layout === 'commits';
  }
  const state = select(COMMIT_STATES, 'unlinked', {onchange: () => refresh()});
  const author = select([['', '所有提交人']], '', {onchange: () => refresh()});
  const ignoreAll = h('button', {class: 'btn', hidden: true}, '全部忽略');
  const clearFilters = h('button', {
    type: 'button', class: 'btn mini ghost', hidden: true,
    onclick: () => {
      search.value = '';
      status.value = 'open';
      version.value = '';
      assignee.value = '';
      kind.value = '';
      sort.value = 'id';
      selectedTags.clear();
      selectedFlags.clear();
      tagMode = 'any';
      drawTabs();
      drawFilterStrip();
      refresh();
    },
  }, '清空筛选');
  // 动过的筛选项描上平台色，一眼看得出现在的结果是被哪几项收窄的。
  function markActive() {
    search.classList.toggle('active', !!search.value.trim());
    mineToggle.setAttribute('aria-pressed', String(assignee.value === me.id));
    for (const [node, plain] of [[version, ''], [assignee, ''], [kind, ''], [sort, 'id']]) {
      node.classList.toggle('active', node.value !== plain);
    }
  }
  const manageTagsBtn = manages()
    ? h('button', {type: 'button', class: 'btn', onclick: manageTagsDialog}, '标签管理')
    : null;

  // 批量操作（管理者，表格看法下）：勾上几行，一次指派、排进版本、加标签，或者一起审核、确认草案、勾进发布清单。
  // 平台没有批量接口，这里一项一项地做，做不成的（比如版本已冻结）单独报出来并留着勾选，其余照常生效。
  const picked = new Set();
  const UNSET = '?'; // 批量操作的下拉里「还没选」
  const batchBar =h('div', {class: 'batch-bar', role: 'region', 'aria-label': '批量操作', hidden: true});
  // change(item, values) 给出要改的字段，交给 PATCH；send(item, values) 则是自己发请求的动作（通过、退回这些）。
  // only(item) 说这个动作对哪些项适用：不适用的不动，也在对话框里说明跳过了几项。verb 是提示里的动词。
  async function batch({title, label, fields = [], change, send, only, verb = '改', danger = false}) {
    const marked = rows.filter(item => picked.has(item.id));
    const chosen = only ? marked.filter(only) : marked;
    if (!chosen.length) return;
    const skipped = marked.length - chosen.length;
    // 审核这类动作把每一项的标题和执行者列出来：一次过很多项，至少看清楚过的是哪些。
    const names = send
      ? chosen.slice(0, 12).map(item => `${item.id}　${item.title}${item.assignee ? `（${item.assignee.name}）` : ''}`).join('\n')
        + (chosen.length > 12 ? `\n…… 等 ${chosen.length} 项` : '')
      : `要改的是：${chosen.slice(0, 8).map(item => item.id).join('、')}${chosen.length > 8 ? ` 等 ${chosen.length} 项` : ''}`;
    const outcome = await ask({
      title, submitLabel: `${label} ${chosen.length} 项`, fields, danger,
      intro: names + (skipped ? `\n\n另外勾着的 ${skipped} 项状态不对，这次不动。` : ''),
      submit: async values => {
        // 下拉默认停在「请选择」上：不选就点确定的话不动任何一项，免得一下子全改成未指派、未排期。
        if (Object.values(values).includes(UNSET)) throw new Error('先选一个');
        const missed = [];
        let done = 0;
        for (const item of chosen) {
          const changes = send ? true : change(item, values);
          if (!changes) continue; // 这一项本来就是这样，不用改。
          try {
            await (send ? send(item, values) : patch(path('items', item.id), changes));
            done += 1;
          } catch (error) {
            missed.push([item.id, error.message]);
          }
        }
        if (!done && missed.length) throw new Error(`一项都没成。${missed[0][0]}：${missed[0][1]}`);
        return {done, missed};
      },
    });
    if (!outcome) return;
    // 做成的不再勾着；没做成的和这次没动的（状态不对）留着。
    const failed = new Set(outcome.missed.map(([id]) => id));
    for (const item of chosen) {
      if (!failed.has(item.id)) picked.delete(item.id);
    }
    if (outcome.missed.length) {
      toast(`${verb}了 ${outcome.done} 项；${outcome.missed.length} 项没成（${outcome.missed[0][0]}：${outcome.missed[0][1]}），还勾着`, true);
    } else {
      toast(outcome.done ? `已${verb} ${outcome.done} 项` : '这几项本来就是这样，没有要改的');
    }
    hooks.changed(); // 重新取数重画；勾选按 picked 里剩下的画。
  }
  const sendItem = (item, action, body) => post(`${path('items', item.id)}/${action}`, body);
  // 只对某个状态的工作项有意义的动作：勾选里有这种状态的才出现，按钮上写着有几项。
  const stateActions = [
    ['通过验收', item => item.status === 'reviewing' && canReview(item), only => batch({
      title: '批量通过验收', label: '通过', verb: '通过', only,
      fields: [{name: 'note', label: '审核意见（可选，写给每一项）', kind: 'area', rows: 2}],
      send: (item, values) => sendItem(item, 'approve', {note: values.note}),
    }), 'primary'],
    ['退回修改', item => item.status === 'reviewing' && canReview(item), only => batch({
      title: '批量退回修改', label: '退回', verb: '退回', only, danger: true,
      fields: [{name: 'reason', label: '退回原因（每一项都用这一条）', kind: 'area', rows: 3, required: true,
        placeholder: '执行者和 Agent 靠它返工，写清楚要改什么'}],
      send: (item, values) => sendItem(item, 'reject', {reason: values.reason}),
    }), ''],
    ['确认草案', item => item.status === 'draft', only => batch({
      title: '批量确认草案', label: '确认', verb: '确认', only, send: item => sendItem(item, 'confirm'),
    }), 'primary'],
    ['勾进发布清单', item => item.status === 'done' && !item.selected && !isContainer(item), only => batch({
      title: '批量勾进发布清单', label: '勾进', verb: '勾进', only, send: item => sendItem(item, 'select'),
    }), ''],
  ];
  const batchActions = [
    ['指派给…', () => batch({
      title: '批量指派', label: '指派',
      fields: [{
        name: 'assignee', label: '执行者', kind: 'select', value: UNSET,
        options: [[UNSET, '请选择…'], ...memberOptions(), ['', '未指派']],
      }],
      change: (item, values) => ((item.assignee ? item.assignee.id : '') === values.assignee ? null : {assignee: values.assignee || null}),
    })],
    ['排进版本…', () => batch({
      title: '批量排进版本', label: '排期',
      fields: [{
        name: 'version', label: '版本', kind: 'select', value: UNSET,
        // 只有规划中、开发中的版本还收新内容。
        options: [[UNSET, '请选择…'],
          ...known.filter(entry => OPEN_SCOPE.includes(entry.status)).map(entry => [entry.id, entry.label]), ['', '未排期']],
      }],
      change: (item, values) => ((item.version ? item.version.id : '') === values.version ? null : {version_id: values.version || null}),
    })],
    ['加标签…', () => batch({
      title: '批量加标签', label: '加到',
      fields: [{name: 'tag', label: '标签', required: true, suggest: (session.tags || []).map(tag => tag.name), placeholder: '已有的标签或新标签'}],
      change: (item, values) => {
        const tag = values.tag.trim();
        const has = item.tags || [];
        return !tag || has.includes(tag) ? null : {tags: [...has, tag]};
      },
    })],
  ];
  function drawBatch() {
    const count = layout === 'table' ? rows.filter(item => picked.has(item.id)).length : 0;
    batchBar.hidden = !count;
    if (!count) return;
    const marked = rows.filter(item => picked.has(item.id));
    fill(batchBar,
      h('strong', {class: 'num'}, `已选 ${count} 项`),
      stateActions.map(([label, only, run, tone]) => {
        const fits = marked.filter(only).length;
        return fits ? h('button', {class: `btn mini ${tone}`.trim(), onclick: () => run(only)}, `${label} ${fits}`) : null;
      }),
      batchActions.map(([label, run]) => h('button', {class: 'btn mini', onclick: run}, label)),
      h('span', {class: 'grow'}),
      h('span', {class: 'small batch-hint'}, '按住 Shift 点可连选'),
      h('button', {class: 'btn mini ghost', onclick: () => {
        picked.clear();
        draw();
      }}, '取消选择'));
  }

  const hasExtraFilters = () => !!(
    search.value.trim() || status.value !== 'open' || version.value || assignee.value || kind.value
    || sort.value !== 'id' || selectedTags.size || selectedFlags.size
  );

  const toggleTag = name => {
    if (selectedTags.has(name)) selectedTags.delete(name);
    else selectedTags.add(name);
    drawFilterStrip();
    refresh();
  };

  const toggleFlag = key => {
    if (selectedFlags.has(key)) selectedFlags.delete(key);
    else selectedFlags.add(key);
    drawFilterStrip();
    refresh();
  };

  function drawFilterStrip() {
    const commits = layout === 'commits';
    filterStrip.hidden = commits;
    clearFilters.hidden = commits || !hasExtraFilters();
    if (commits) return;
    const allTags = session.tags || [];
    fill(filterStrip,
      allTags.length ? tagFilterRow(
        allTags.map(tag => tagBadge(tag.name, {
          active: selectedTags.has(tag.name), compact: true,
          title: `${tag.category ? tag.category + ' · ' : ''}${tag.name}（${tag.count} 项）`,
          onclick: toggleTag,
        })),
        tagStrip,
        selectedTags.size >= 2 ? h('button', {
          type: 'button', class: 'fchip mode',
          title: '切换多标签匹配方式',
          onclick: () => {
            tagMode = tagMode === 'any' ? 'all' : 'any';
            drawFilterStrip();
            refresh();
          },
        }, tagMode === 'any' ? '匹配任一' : '全部满足') : null) : null,
      h('div', {class: 'filter-group'},
        h('span', {class: 'small faint'}, '快捷'),
        QUICK_FLAGS.map(([key, label]) => h('button', {
          type: 'button', class: `fchip${selectedFlags.has(key) ? ' on' : ''}`,
          'aria-pressed': String(selectedFlags.has(key)),
          onclick: () => toggleFlag(key),
        }, label))));
  }

  // 筛选选了哪些状态，看板和泳道就摆哪几列。
  const lanes = () => (status.value === 'open' ? ['todo', 'doing', 'reviewing'] : status.value ? [status.value] : LANES);

  function drawSwitch() {
    const commits = layout === 'commits';
    fill(views, segmented(svn || commits ? [...ITEM_VIEWS, ['commits', '提交']] : ITEM_VIEWS, layout, key => {
      const swap = (key === 'commits') !== (layout === 'commits'); // 工作项和提交是两份数据，换过去要重新取。
      layout = key;
      if (key !== 'commits') keep('items', key);
      drawSwitch();
      if (!swap) {
        writeAddress();
        return draw();
      }
      shown = '';
      drawn = false;
      fill(results, loading(8));
      return refresh();
    }));
    for (const node of [version, assignee, kind, mineToggle, displayBtn]) node.hidden = commits;
    if (commits) { displayPanel.hidden = true; displayBtn.setAttribute('aria-expanded', 'false'); }
    if (manageTagsBtn) manageTagsBtn.hidden = commits;
    for (const node of [state, author]) node.hidden = !commits;
    if (!commits) ignoreAll.hidden = true;
    drawTabs();
    drawViews();
    drawBatch();
    drawFilterStrip();
  }

  let drawnFor = null; // 上一次画的是哪组筛选：筛选没变的重画（定时刷新、改完一项）留在原来滚到的位置。
  function draw() {
    if (!drawn || layout === 'commits') return;
    clearFilters.hidden = !hasExtraFilters();
    markActive();
    drawTabs();
    drawViews();
    const query = queryText();
    const box = query === drawnFor ? results.querySelector('.tbl-wrap') : null;
    const at = box ? [box.scrollTop, box.scrollLeft] : null;
    drawnFor = query;
    // 换了筛选后不在列表里的，不再算选中：批量操作只动眼前看得见的。
    for (const id of [...picked]) {
      if (!rows.some(item => item.id === id)) picked.delete(id);
    }
    drawBatch();
    if (!rows.length) {
      fill(results, h('div', {class: 'empty'}, hasExtraFilters() ? '没有符合筛选条件的工作项' : '暂无'),
        hasExtraFilters() ? h('div', {class: 'row'}, h('button', {class: 'btn', onclick: () => clearFilters.click()}, '清空筛选')) : null);
      return;
    }
    const body = {
      table: () => itemTable(rows, {
        onTagClick: toggleTag, sort: sort.value,
        group: displayPrefs.group, columns: displayPrefs.columns,
        pick: manages() ? {picked, changed: drawBatch} : null,
        onSort: key => {
          if (sort.value === key) return;
          sort.value = key;
          saveDisplay();
          refresh();
        },
      }),
      board: () => board(rows, {lanes: lanes(), version: true}),
      people: () => swim(rows, byPerson(rows), {lanes: lanes(), who: false, version: true}),
      versions: () => swim(rows, byVersion(rows, known), {lanes: lanes()}),
      // 搁置和取消了的版本，计划日期不再是期限，时间线上不拿它算还剩几天、超了几天。
      schedule: () => schedule(rows, Object.fromEntries(
        known.filter(entry => entry.status !== 'shelved' && entry.status !== 'dropped').map(entry => [entry.id, entry.planned_on]))),
    }[layout]();
    const tabled = layout === 'table';
    fill(results,
      tabled && rows.length > 1 ? resultMix(rows, {clipped, current: status.value, pickStatus: key => {
        status.value = key;
        drawTabs();
        refresh();
      }}) : null,
      body,
      tabled ? tableKeys(manages()) : null,
      clipped ? h('div', {class: 'small faint'}, '只显示前 200 条，再收窄一下筛选能看全') : null);
    const next = at && results.querySelector('.tbl-wrap');
    if (next) [next.scrollTop, next.scrollLeft] = at;
  }

  function drawCommits(data) {
    for (const option of state.options) {
      option.textContent = `${COMMIT_STATES.find(([key]) => key === option.value)[1]} ${data.counts[option.value]}`;
    }
    if (data.authors.join('\n') !== [...author.options].slice(1).map(option => option.value).join('\n')) {
      const chosen = author.value;
      fill(author, h('option', {value: ''}, '所有提交人'), data.authors.map(name => h('option', {value: name}, name)));
      author.value = data.authors.includes(chosen) ? chosen : '';
    }
    // 只在看全部未关联提交时给「全部忽略」，这样忽略掉的就是眼前列出来的这些。
    const everything = state.value === 'unlinked' && !author.value && !search.value.trim();
    ignoreAll.hidden = !(manages() && everything && data.commits.length);
    const vcsInfo = data.vcs || data.svn;
    const vcsName = vcsInfo.kind === 'git' ? 'Git' : vcsInfo.kind === 'svn' ? 'SVN' : '代码仓库';
    ignoreAll.onclick = async () => {
      const newest = data.commits[0].revision;
      const ignored = await ask({
        title: '全部忽略', intro: `${formatRevision(newest)} 及更早的 ${data.counts.unlinked} 个未关联提交不再列出，之后可以在「已忽略」里恢复。`,
        submitLabel: '忽略', submit: () => post('/commits/ignore', {through: newest}),
      });
      if (ignored) hooks.changed();
    };
    const retryVcs = h('button', {
      type: 'button', class: 'btn mini',
      onclick: async () => {
        retryVcs.disabled = true;
        retryVcs.textContent = '重连中…';
        try {
          const fresh = await get('/commits', {
            state: state.value, author: author.value, q: search.value.trim(), limit: 200, force: true,
          });
          delete fresh.svn.checked_at;
          if (fresh.vcs) delete fresh.vcs.checked_at;
          shown = JSON.stringify(fresh);
          drawCommits(fresh);
          if ((fresh.vcs || fresh.svn).connected) toast(`${vcsName} 已恢复连接`);
        } catch (err) {
          toast(err.message, true);
        } finally {
          retryVcs.disabled = false;
          retryVcs.textContent = '重试连接';
        }
      },
    }, '重试连接');
    fill(results,
      vcsInfo.configured ? null : h('div', {class: 'empty'}, '未连接代码仓库（可配置 Git 或 SVN）'),
      vcsInfo.configured && !vcsInfo.connected && vcsInfo.error
        ? h('div', {class: 'banner bad failed'}, h('span', null, vcsInfo.error), retryVcs) : null,
      data.commits.length ? commitTable(data.commits) : vcsInfo.configured ? none() : null,
      data.commits.length >= 200 ? h('div', {class: 'small faint'}, '只显示前 200 条') : null);
  }

  let metaAt = 0;
  async function refresh(quiet = false) {
    const turn = ++serial;
    try {
      if (layout === 'commits') {
        const data = await get('/commits', {state: state.value, author: author.value, q: search.value.trim(), limit: 200});
        if (turn !== serial) return;
        svn = !!(data.vcs || data.svn).configured;
        delete data.svn.checked_at; // 查的时刻每次都不同，留着它页面会为了一个不显示的时间反复重画。
        if (data.vcs) delete data.vcs.checked_at;
        const text = JSON.stringify(data);
        if (quiet && text === shown) return;
        shown = text;
        drawn = true;
        drawCommits(data);
        return;
      }
      writeAddress();
      markActive();
      const statuses = status.value === 'open' ? ['todo', 'doing', 'reviewing'] : status.value ? [status.value] : [];
      const needMeta = !listed || Date.now() - metaAt > 60000;
      const [found, list, tagList] = await Promise.all([
        get('/items', {
          q: search.value.trim(), status: statuses, version: version.value, assignee: assignee.value,
          // 平台只会按一个工种找；「其他」是把全部取回来再在这里挑。
          kind: kind.value === OTHER_KIND ? '' : kind.value, tag: [...selectedTags], tag_mode: selectedTags.size >= 2 ? tagMode : '',
          flag: [...selectedFlags], sort: sort.value === 'id' ? '' : sort.value, limit: 200,
        }),
        needMeta ? get('/versions') : Promise.resolve(known),
        needMeta ? loadTags() : Promise.resolve(session.tags),
      ]);
      if (turn !== serial) return;
      if (needMeta) metaAt = Date.now();
      if (!listed) {
        // 地址里带来的版本先前只占了个位置，这里换成名单里的；名单里没有它（版本删了）就留着那个占位。
        const chosen = version.value;
        const placeholder = [...version.options].slice(2).find(option => list.some(entry => entry.id === option.value));
        if (placeholder) placeholder.remove();
        for (const entry of list) version.append(h('option', {value: entry.id}, entry.label));
        version.value = chosen;
      }
      listed = true;
      const picked = kind.value === OTHER_KIND ? found.filter(item => item.kind && !CRAFTS.includes(item.kind)) : found;
      const text = JSON.stringify([picked, list, tagList, [...selectedTags], [...selectedFlags], tagMode, sort.value]);
      if (quiet && text === shown) return;
      shown = text;
      drawn = true;
      rows = picked;
      clipped = found.length >= 200;
      known = list;
      drawFilterStrip();
      draw();
    } catch (error) {
      if (turn === serial && !(quiet && drawn)) fill(results, failed(error, () => refresh()));
    }
  }

  drawSwitch();
  // 平台有没有连 SVN 只问一次，不让它拖住工作项的显示；已经在「提交」视图时复用其自身请求。
  if (layout !== 'commits') {
    get('/commits', {limit: 1}).then(data => {
      svn = data.svn.configured;
      drawSwitch();
    }, () => {});
  }
  const node = h('div', {class: 'page work-items'},
    // 新建工作项在顶栏（快捷键 C），这里不再放一个。
    h('div', {class: 'head'},
      h('h1', {class: 'grow'}, '工作项'),
      savedViewsBtn,
      displayBtn,
      views,
      manageTagsBtn),
    statusTabs,
    h('div', {class: 'filters'},
      search, version, assignee, kind, mineToggle, state, author,
      h('span', {class: 'grow'}), clearFilters, ignoreAll),
    displayPanel,
    filterStrip,
    batchBar,
    results);
  return {node, refresh};
}

export function itemPage(id) {
  // 子项的路径里带上主项：「工作项 / 主项 / 这一项」，点中间那段回主项。
  const crumb = h('div', {class: 'crumb'}, h('a', {href: '#/items'}, '工作项'), ' / ', id);
  const view = itemView(id, {loaded: item => fill(crumb,
    h('a', {href: '#/items'}, '工作项'), ' / ', item.parent ? [parentCrumb(item.parent), ' / '] : null, item.id)});
  const node = h('div', {class: 'page'}, crumb, view.node);
  return {node, refresh: view.refresh};
}

// ---- 技能库

const SKILL_NAME = /^[a-z0-9][a-z0-9-]{0,63}$/;
const SKILL_NAME_HELP = '小写字母、数字或连字符，以字母或数字开头';
const SKILL_TEMPLATE = `---
description: 什么情况下该读这个技能，写具体：做什么事、遇到什么问题时用，什么时候不用。
tags: 
---

# 技能标题

## 什么时候用

## 步骤

1. 

## 做完怎么确认

<!-- 要配图（参考图、正反例、示意图）：图片放在 assets/ 下，这里用 ![看这张图的什么](assets/文件名.png) 引用。 -->
`;

// ---- 技能带的图片：参考图、正反例、示意图。

const SKILL_IMAGE = /\.(png|jpe?g|webp|gif)$/i;
const SKILL_IMAGE_MAX = 1024 * 1024;
const skillImages = new Map(); // 「技能/文件」→ 取回来的图片地址，页面定时重画时不用再取一遍。

export function clearSkillImageCache() {
  for (const pending of skillImages.values()) {
    Promise.resolve(pending).then(url => url && URL.revokeObjectURL(url)).catch(() => {});
  }
  skillImages.clear();
}

function skillImageUrl(name, file) {
  const key = name + '/' + file;
  if (!skillImages.has(key)) {
    const loading = getBlob(path('skills', name) + '/raw', {file}).then(blob => URL.createObjectURL(blob));
    loading.catch(() => skillImages.delete(key));
    skillImages.set(key, loading);
  }
  return skillImages.get(key);
}

// 这个技能的图片变过了（上传、删除）：之前取回来的都作废。
function forgetSkillImages(name) {
  for (const [key, loading] of skillImages) {
    if (!key.startsWith(name + '/')) continue;
    loading.then(url => URL.revokeObjectURL(url), () => {});
    skillImages.delete(key);
  }
}

async function base64Of(file) {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = '';
  for (let at = 0; at < bytes.length; at += 0x8000) binary += String.fromCharCode.apply(null, bytes.subarray(at, at + 0x8000));
  return btoa(binary);
}

// 正文里写的相对路径，按当前文件所在的目录算出它在技能里的位置；带协议的、跳出技能目录的不认。
function skillPath(from, src) {
  if (/^[a-z][a-z0-9+.-]*:|^\/\//i.test(src)) return null;
  const parts = src.startsWith('/') ? [] : from.split('/').slice(0, -1);
  for (const part of decodeURI(src).split('/')) {
    if (part === '..') {
      if (!parts.length) return null;
      parts.pop();
    } else if (part && part !== '.') parts.push(part);
  }
  return parts.join('/');
}

function openSkillImage(name, file, url, {caption = '', onRemove = null} = {}) {
  const box = h('dialog', {class: 'att-lightbox', onclick: event => {
    if (event.target === box) box.close();
  }},
    h('div', {class: 'att-lightbox-bar'},
      h('div', {class: 'row grow'}, h('strong', {class: 'att-name'}, file), caption ? h('span', {class: 'small muted'}, '· ' + caption) : null),
      h('div', {class: 'row'},
        h('button', {class: 'btn mini', type: 'button', onclick: () => copy(`![${caption || '说明'}](${file})`, '引用这张图的写法')}, '复制引用'),
        onRemove ? h('button', {class: 'btn mini danger', type: 'button', onclick: async () => {
          if (await onRemove()) box.close();
        }}, '删除') : null,
        h('button', {class: 'btn mini', type: 'button', onclick: () => box.close()}, '关闭'))),
    h('div', {class: 'att-lightbox-stage'}, h('img', {src: url, alt: caption || file})));
  box.addEventListener('close', () => box.remove());
  document.body.append(box);
  box.showModal();
}

// 一张图：先占位，取回来再显示；点一下放大。
function skillPicture(name, file, {caption = '', thumb = false, onRemove = null} = {}) {
  const frame = h('button', {class: thumb ? 'skill-pic thumb' : 'skill-pic', type: 'button', title: file, disabled: true},
    h('span', {class: 'small faint'}, '加载中…'));
  skillImageUrl(name, file).then(url => {
    fill(frame, h('img', {src: url, alt: caption || file, loading: 'lazy'}));
    frame.disabled = false;
    frame.onclick = () => openSkillImage(name, file, url, {caption, onRemove});
  }, error => fill(frame, h('span', {class: 'small muted'}, '图片没取到：' + error.message)));
  return h('figure', {class: thumb ? 'skill-figure thumb' : 'skill-figure'}, frame,
    caption || thumb ? h('figcaption', {class: 'small muted', title: file}, caption || file.split('/').pop()) : null);
}

// 把正文里的图片占位换成真的图。指到技能里没有的文件就保持占位的文字。
function fillSkillPictures(node, name, from, files) {
  for (const mark of node.querySelectorAll('.md-img')) {
    const file = skillPath(from, mark.dataset.src);
    if (file && SKILL_IMAGE.test(file) && files.includes(file)) mark.replaceWith(skillPicture(name, file, {caption: mark.dataset.alt}));
    else mark.classList.add('missing');
  }
  return node;
}

// 给技能添几张图：选图片，定放在哪个目录。
function addSkillPictures(name) {
  const picker = h('input', {type: 'file', multiple: true, hidden: true, accept: 'image/png,image/jpeg,image/webp,image/gif'});
  picker.addEventListener('change', async () => {
    const chosen = [...picker.files];
    picker.remove();
    if (!chosen.length) return;
    const fits = chosen.filter(entry => SKILL_IMAGE.test(entry.name) && entry.size <= SKILL_IMAGE_MAX);
    const skipped = chosen.filter(entry => !fits.includes(entry)).map(entry =>
      entry.name + (SKILL_IMAGE.test(entry.name) ? '（超过 1 MB，请先压缩或缩小）' : '（只收 png、jpg、webp、gif）'));
    if (!fits.length) {
      toast('没有可以上传的图片：' + skipped.join('，'), true);
      return;
    }
    const saved = await ask({
      title: `给 ${name} 添加图片`, submitLabel: '上传到技能库',
      intro: [`要上传 ${fits.length} 张：`, ...fits.map(entry => '  ' + entry.name),
        skipped.length ? `\n不上传 ${skipped.length} 张：` : null, ...skipped.map(entry => '  ' + entry),
        '\n传完后在正文里用 ![看这张图的什么](目录/文件名) 引用，Agent 读到正文才知道该看哪张。'].filter(Boolean).join('\n'),
      fields: [{name: 'folder', label: '放在哪个目录', value: 'assets', required: true}],
      submit: async values => {
        const folder = values.folder.trim().replace(/^\/+|\/+$/g, '');
        const files = [];
        for (const entry of fits) files.push({file: (folder ? folder + '/' : '') + entry.name, content: await base64Of(entry), encoding: 'base64'});
        return put(path('skills', name), {files});
      },
    });
    if (saved) {
      forgetSkillImages(name);
      toast(`已上传 ${saved.written.length} 张图片` + (saved.unchanged.length ? `，${saved.unchanged.length} 张没变` : ''));
      hooks.changed();
    }
  });
  document.body.append(picker);
  picker.click();
}

async function removeSkillFile(name, file) {
  const picture = SKILL_IMAGE.test(file);
  const done = await ask({
    title: `删除 ${name} / ${file}`, submitLabel: '删除', danger: true,
    intro: picture ? '图片不留底，删了就没有了。正文里引用它的地方要自己改掉。' : '删除前的内容会留底，可以从动态里查到，但不会自动恢复。',
    submit: () => del(path('skills', name) + '/files?file=' + encodeURIComponent(file)),
  });
  if (done) {
    forgetSkillImages(name);
    toast('已删除 ' + file);
    hooks.changed();
  }
  return done;
}

// 管理者直接往技能库里写：新建一个技能。
async function newSkill() {
  const saved = await ask({
    title: '新建技能', submitLabel: '保存到技能库', wide: true,
    fields: [
      {name: 'name', label: '技能名', placeholder: SKILL_NAME_HELP, required: true},
      {name: 'content', label: 'SKILL.md', kind: 'area', rows: 18, value: SKILL_TEMPLATE, required: true},
    ],
    submit: async values => {
      const name = values.name.trim();
      if (!SKILL_NAME.test(name)) throw new Error('技能名用' + SKILL_NAME_HELP + '，最多 64 个字符');
      await put(path('skills', name), {files: [{file: 'SKILL.md', content: values.content}]});
      return name;
    },
  });
  if (saved) {
    toast('已保存 ' + saved);
    location.hash = '#/skills/' + encodeURIComponent(saved);
    hooks.changed();
  }
}

// 改一个文件，或者给技能添一个附件（file 为空时由人填文件名）。
async function editSkillFile(name, file, content) {
  const adding = !file;
  const saved = await ask({
    title: adding ? `给 ${name} 添加文件` : `编辑 ${name} / ${file}`, submitLabel: '保存到技能库', wide: true,
    intro: '保存后立即生效，之前的一版会留底，可以在版本里选回去。',
    fields: [
      adding ? {name: 'file', label: '文件名', placeholder: '如 references/checklist.md', required: true} : null,
      {name: 'content', label: '正文', kind: 'area', rows: 20, value: content || '', required: true},
      {name: 'note', label: '改了什么（可不填）'},
    ],
    submit: values => put(path('skills', name), {
      files: [{file: adding ? values.file.trim() : file, content: values.content}], note: values.note || '',
    }),
  });
  if (saved) {
    toast('已保存');
    hooks.changed();
  }
  return saved;
}

// 选一个本地的技能文件夹，把里面的文本文件一次传上来。文件夹名就是默认的技能名。
function uploadSkillFolder(fixedName) {
  const picker = h('input', {type: 'file', multiple: true, hidden: true});
  picker.webkitdirectory = true;
  picker.addEventListener('change', async () => {
    const chosen = [...picker.files];
    picker.remove();
    if (!chosen.length) return;
    const folder = (chosen[0].webkitRelativePath || '').split('/')[0] || '';
    const files = [];
    const skipped = [];
    for (const entry of chosen) {
      const file = (entry.webkitRelativePath || entry.name).split('/').slice(1).join('/') || entry.name;
      if (file.split('/').some(part => part.startsWith('.'))) continue; // 隐藏文件不算。
      if (SKILL_IMAGE.test(file)) {
        if (entry.size > SKILL_IMAGE_MAX) skipped.push(file + '（图片超过 1 MB，请先压缩或缩小）');
        else files.push({file, content: await base64Of(entry), encoding: 'base64'});
        continue;
      }
      if (entry.size > 256 * 1024) {
        skipped.push(file + '（超过 256 KB）');
        continue;
      }
      const text = await entry.text();
      if (!text.trim() || text.includes('\0') || text.includes('\ufffd')) {
        skipped.push(file + (text.trim() ? '（不是文本）' : '（空文件）'));
        continue;
      }
      files.push({file, content: text});
    }
    files.sort((a, b) => (a.file !== 'SKILL.md') - (b.file !== 'SKILL.md') || a.file.localeCompare(b.file));
    if (!files.length) {
      toast('这个文件夹里没有可以上传的文本文件或图片', true);
      return;
    }
    const guess = folder.toLowerCase().replace(/[^a-z0-9-]+/g, '-').replace(/^-+|-+$/g, '');
    const saved = await ask({
      title: fixedName ? `上传文件到 ${fixedName}` : '上传技能文件夹', submitLabel: '上传到技能库', wide: true,
      intro: [`要上传 ${files.length} 个文件：`, ...files.map(entry => '  ' + entry.file),
        skipped.length ? `\n不上传 ${skipped.length} 个：` : null, ...skipped.map(entry => '  ' + entry),
        '\n和技能库里一样的文件会跳过；脚本等文本文件只是存着供人读，平台不会运行。图片收 png、jpg、webp、gif，每张不超过 1 MB。'].filter(Boolean).join('\n'),
      fields: [
        fixedName ? null : {name: 'name', label: '技能名', value: guess, placeholder: SKILL_NAME_HELP, required: true},
        {name: 'note', label: '来源或说明（可不填）'},
      ],
      submit: async values => {
        const name = fixedName || values.name.trim();
        if (!SKILL_NAME.test(name)) throw new Error('技能名用' + SKILL_NAME_HELP + '，最多 64 个字符');
        // folder：这是从别处拿来的文件夹，SKILL.md 文件头里没写的行照技能库里现在的留着。
        return {name, ...(await put(path('skills', name) + '?folder=1', {files, note: values.note || ''}))};
      },
    });
    if (saved) {
      forgetSkillImages(saved.name);
      toast(`已上传 ${saved.written.length} 个文件` + (saved.unchanged.length ? `，${saved.unchanged.length} 个没变` : ''));
      location.hash = '#/skills/' + encodeURIComponent(saved.name);
      hooks.changed();
    }
  });
  document.body.append(picker);
  picker.click();
}

// ---- 技能库的列表和详情

const SKILL_SCOPES = [['core', '通用'], ['common', '常用'], ['special', '专项']];
const SKILL_STATUSES = [['draft', '待整理'], ['active', '启用'], ['retired', '退役']];
const SKILL_DOMAINS = ['架构与后端', '前端与交互', '数据与配置', '测试与发布', '代码规范', '流程与交付'];
const SKILL_TABS = [['usual', '常用'], ['packs', '技能包'], ['all', '全部'], ['special', '专项'], ['review', '待审批'], ['draft', '待整理'], ['cleanup', '该清理'], ['story', '动态']];
const SKILL_SORTS = [['used', '用得多的在前'], ['updated', '最近更新的在前'], ['name', '按名称']];
const NO_DOMAIN = '未分组';
// 平台还没升级到带档位的版本时，这些信息是空的：一律当成常用、启用。
const scopeOf = skill => skill.scope || 'common';
const statusOf = skill => skill.status || 'active';
const labelOf = (pairs, key) => (pairs.find(([value]) => value === key) || [key, key])[1];
// 列表上的选择记在这里：进一个技能再回来，页签、搜索和展开的分组都还在。
// picked 是待整理里勾中的技能；landed 记着这次打开页面后有没有带管理者去看过待审批。
const skillView = {tab: 'usual', q: '', craft: '', domain: '', source: '', sort: 'used', closed: new Set(), opened: new Set(),
  picked: new Set(), landed: false};

// 整理一个技能：定档位、领域、负责人、适用的标签和状态。镜像的说明和标签跟着外部仓库，不在这里改。
async function fileSkill(skill, library, preset = {}) {
  const now = {
    scope: scopeOf(skill), domain: skill.domain || '', owner: skill.owner || '', status: statusOf(skill),
    applies: skill.for || [], tags: skill.tags || [], description: skill.description || '',
  };
  const domains = [...new Set([...SKILL_DOMAINS, ...library.skills.map(entry => entry.domain).filter(Boolean)])];
  const saved = await ask({
    title: `整理 ${skill.name}`, submitLabel: '保存', wide: true,
    intro: '专项技能平时不在 Agent 的默认清单里：靠管线步骤和工作项点名、靠「适用的工作项标签」匹配、或者被搜到时才带出来。',
    fields: [
      [{name: 'scope', label: '档位', kind: 'select', options: SKILL_SCOPES, value: preset.scope || now.scope},
        {name: 'status', label: '状态', kind: 'select', options: SKILL_STATUSES, value: preset.status || now.status}],
      [{name: 'domain', label: '领域', value: now.domain, suggest: domains, placeholder: '选一个，或者写新的'},
        {name: 'owner', label: '负责人', value: now.owner, suggest: session.members.map(member => member.name)}],
      {name: 'applies', label: '适用的工作项标签', kind: 'words', value: now.applies,
        hint: '认领带这些标签或工种的工作项时，把这个技能作为建议列出', suggest: session.tags.map(tag => tag.name)},
      skill.mirror ? null : {name: 'tags', label: '标签', kind: 'words', value: now.tags, hint: '工种和主题，空格隔开'},
      skill.mirror ? null : {name: 'description', label: '说明：什么时候该读它', kind: 'area', rows: 3, value: now.description, required: true},
    ],
    submit: values => {
      const changed = {};
      for (const [key, value] of Object.entries(values)) {
        const next = Array.isArray(value) ? value : value.trim();
        if (JSON.stringify(next) !== JSON.stringify(now[key])) changed[key] = next;
      }
      // 待整理的技能启用时，档位哪怕没改也一起写下来：平台要看到它是定过的。
      if (statusOf(skill) === 'draft' && changed.status === 'active') changed.scope = values.scope;
      if (!Object.keys(changed).length) throw new Error('没有改动');
      return patch(path('skills', skill.name) + '/meta', changed);
    },
  });
  if (saved) {
    toast('已保存');
    hooks.changed();
  }
  return saved;
}

// ---- 技能是怎么进来的、后来谁动过

// 一个技能的来源：谁、从哪条路放进技能库的。平台没升级到记来源的版本时没有这项。
function originOf(skill) {
  const origin = skill.origin;
  if (!origin) return null;
  const when = origin.at ? fullTime(origin.at) : '';
  if (origin.how === 'proposal') {
    // 用接入程序的命令行（aipm call）提的也走 MCP 这条通道，Agent 一栏记的是 cli：它是命令行，不是哪个 Agent。
    const typed = origin.via === 'cli' || (origin.via === 'mcp' && fromCli(origin.agent));
    const label = typed ? '命令行提议' : origin.via === 'mcp' ? 'Agent 提议' : '提议';
    const through = typed ? '用命令行' : origin.via === 'mcp' ? `通过 ${agentName(origin.agent).filter(Boolean).join(' ')} ` : '';
    return {label, who: origin.by, title: [`${origin.by ? origin.by.name : '有人'}${through}提议`,
      origin.adopted_by ? `${origin.adopted_by.name} 采纳` : '', origin.item ? `随 ${origin.item.id} 交付` : '', when].filter(Boolean).join(' · ')};
  }
  if (origin.how === 'upload') {
    const folder = origin.files > 1;
    return {label: folder ? '网页上传' : '网页新建', who: origin.by, title: [
      `${origin.by ? origin.by.name : '有人'}在网页${folder ? `上传了文件夹（${origin.files} 个文件）` : '新建'}`, origin.note, when].filter(Boolean).join(' · ')};
  }
  return {label: '随技能库', who: null,
    title: '平台没有它进库的记录：随技能库目录一起带来，或者是直接放进目录的。' + (when ? `平台从 ${when} 起给它留底。` : '')};
}

const originCell = skill => {
  const origin = originOf(skill);
  if (!origin) return h('td', {class: 'col-origin'}, h('span', {class: 'faint'}, '—'));
  return h('td', {class: 'col-origin', title: origin.title},
    h('div', {class: origin.who ? 'small muted' : 'small faint'}, origin.label), origin.who ? personChip(origin.who) : null);
};

const STORY_FIELDS = {scope: '档位', domain: '领域', owner: '负责人', status: '状态', for: '适用标签', tags: '标签', description: '说明'};
const PROPOSAL_STATES = {open: ['待审批', 'tag warn'], adopted: ['已采纳', 'tag ok'], dismissed: ['未采纳', 'tag'], superseded: ['已被新提议取代', 'tag']};
const MERGED_STORIES = ['skill.proposed', 'skill.changed', 'skill.dismissed', 'skill.file_removed'];

// 一个技能连着提了、采纳了好几个文件，在记录里是好几条：同一个人对同一个技能接连做的同一件事并成一行。
function storyGroups(events) {
  const groups = [];
  for (const event of events) {
    const last = groups[groups.length - 1];
    const author = entry => (entry.proposal && entry.proposal.by ? entry.proposal.by.id : '');
    if (last && MERGED_STORIES.includes(event.kind) && last.kind === event.kind && last.skill === event.skill
      && (last.by && last.by.id) === (event.by && event.by.id) && author(last) === author(event)) {
      last.files = [...new Set([...(event.files || []), ...last.files])];
      last.new = last.new || event.new;
      const reason = event.proposal && event.proposal.reason;
      if (reason && !last.reasons.includes(reason)) last.reasons.push(reason);
      continue;
    }
    groups.push({...event, files: [...(event.files || [])], reasons: event.proposal && event.proposal.reason ? [event.proposal.reason] : []});
  }
  return groups;
}

// 技能库的记录：谁、从哪个入口、对哪个技能做了什么。withSkill 写出是哪个技能（技能自己的页面上不用写）。
function storyList(events, {withSkill = true} = {}) {
  const fileNote = entry => (entry.files.length === 1 ? h('span', {class: 'id'}, entry.files[0])
    : h('span', {class: 'story-files', title: entry.files.join('\n')}, `${entry.files.length} 个文件`));
  const skillRef = (entry, exists = true) => (!withSkill ? null : exists
    ? h('a', {class: 'chip platform', href: '#/skills/' + encodeURIComponent(entry.skill)}, entry.skill)
    : h('span', {class: 'chip platform'}, entry.skill));
  const words = entry => {
    const proposal = entry.proposal || {};
    switch (entry.kind) {
      case 'skill.saved':
        return entry.new ? ['在网页', entry.files.length > 1 ? '上传了新技能' : '新建了技能', skillRef(entry),
          entry.files.length > 1 ? `共 ${entry.files.length} 个文件` : null]
          : ['在网页改了', skillRef(entry), fileNote(entry)];
      case 'skill.proposed': {
        const [label, tone] = PROPOSAL_STATES[proposal.status] || PROPOSAL_STATES.open;
        return [viaChip(entry.via, entry.agent), entry.new ? '提议新技能' : '提议改', skillRef(entry, !entry.new || proposal.status === 'adopted'),
          fileNote(entry), entry.files.length === 1 ? h('span', {class: tone}, label) : null];
      }
      case 'skill.changed':
        return ['采纳了', personChip(proposal.by), viaChip(proposal.via, proposal.agent), entry.new ? '提的新技能' : '提的改动', skillRef(entry), fileNote(entry)];
      case 'skill.dismissed':
        return ['没有采纳', personChip(proposal.by), '提的', skillRef(entry, false), fileNote(entry)];
      case 'skill.filed':
        return ['整理了', skillRef(entry), h('span', {class: 'small muted'}, Object.entries(entry.fields || {}).map(([key, value]) =>
          `${STORY_FIELDS[key] || key}：${{core: '通用', common: '常用', special: '专项', draft: '待整理', active: '启用', retired: '退役'}[value] || value || '清空'}`).join('　'))];
      case 'skill.restored':
        return ['把', skillRef(entry), fileNote(entry), `退回 @${entry.to || ''}`];
      case 'skill.file_removed':
        return ['删除了', skillRef(entry), fileNote(entry)];
      default:
        return [entry.kind, skillRef(entry)];
    }
  };
  const groups = storyGroups(events);
  if (!groups.length) return h('div', {class: 'empty'}, '还没有记录');
  return h('ul', {class: 'list story'}, groups.map(entry => {
    const notes = [...entry.reasons, entry.note, entry.proposal && entry.kind !== 'skill.proposed' ? entry.proposal.note : ''].filter(Boolean);
    return h('li', null,
      h('div', {class: 'stack tight grow'},
        h('div', {class: 'row story-line'}, personChip(entry.by), words(entry),
          entry.item ? itemButton(entry.item, entry.item.id) : null),
        notes.length ? h('div', {class: 'small muted pre'}, notes.join('\n')) : null),
      since(entry.at));
  }));
}

// 技能是怎么进技能库的：三条路，各自要不要审批。
function howToAdd(library) {
  const body = panel('怎么把技能放进技能库');
  const command = [
    'curl -H "Authorization: Bearer <你的令牌>" \\',
    '  -F skill=my-skill -F "reason=一句话说明为什么要加" \\',
    '  -F "files=@SKILL.md" \\',
    '  -F "files=@assets/example.png;filename=assets/example.png" \\',
    `  "${location.origin}/api/v1/skill-changes"`,
  ].join('\n');
  const way = (title, who, ...content) => h('section', {class: 'how-way'},
    h('div', {class: 'row'}, h('strong', null, title), h('span', {class: 'tag'}, who)), content);
  fill(body,
    h('p', {class: 'muted'}, '每条路都留记录：列表的「来源」一栏和技能页的「变更记录」写着是谁、从哪条路放进来的。'),
    way('让 Agent 提', '所有人 · 要审批',
      h('p', null, '对接入平台的 Agent 说「把刚才的做法整理成技能，提到技能库」。Agent 会用 propose_skill 提一个新技能或一处改动；做工作项时发现的改动，随交付用 submit_task 的 skill_changes 提。带图片时让它填图片在本机的路径（path），由本机接入程序直接读文件，不要转成 base64。'),
      h('p', {class: 'small muted'}, '提上来的先进「待审批」，一个技能的几个文件并成一包，管理者看过对比后整包采纳，采纳后才写进技能库。')),
    // 命令行这条路和图片提议是一起加的：平台还没升级时不摆。
    library.activity ? way('命令行直接传文件', '所有人 · 要审批',
      h('p', null, 'Agent 直连平台、没有经过本机接入程序，或者想自己动手传时用这条：文件不经过 Agent 的对话，直接传到平台。图片收 png、jpg、webp、gif，每张不超过 1 MB；filename 写它在技能里的相对路径。'),
      code(command, '命令'),
      h('p', {class: 'small muted'}, '令牌就是接入 Agent 时用的那个个人令牌。同样先进「待审批」。')) : null,
    way('在网页上传或新建', '管理者 · 不用审批',
      h('p', null, '「上传文件夹」把本地的技能文件夹整个传上来，「新建技能」直接写一份 SKILL.md。'),
      h('p', {class: 'small muted'}, '直接写进技能库；新技能先进「待整理」，定好档位和领域后启用，在那之前 Agent 看不到。')));
}

// 一次整理几个待整理的技能：定同一个档位和领域，一起启用。
async function fileSkills(chosen, library) {
  const domains = [...new Set([...SKILL_DOMAINS, ...library.skills.map(entry => entry.domain).filter(Boolean)])];
  const outcome = await ask({
    title: `整理并启用 ${chosen.length} 个技能`, submitLabel: '启用', wide: true,
    intro: chosen.map(skill => skill.name).join('、') + '\n\n这几个技能定成同一个档位和领域后启用；说明、标签、适用的工作项标签各不相同，之后到各自的页面上再改。',
    fields: [
      [{name: 'scope', label: '档位', kind: 'select', options: SKILL_SCOPES, value: 'common'},
        {name: 'domain', label: '领域', suggest: domains, placeholder: '选一个，或者写新的', required: true}],
      {name: 'owner', label: '负责人（可不填）', suggest: session.members.map(member => member.name)},
    ],
    submit: async values => {
      const done = [];
      const failed = [];
      for (const skill of chosen) {
        const changed = {status: 'active', scope: values.scope, domain: values.domain.trim()};
        if (values.owner.trim()) changed.owner = values.owner.trim();
        try {
          await patch(path('skills', skill.name) + '/meta', changed);
          done.push(skill.name);
        } catch (error) {
          failed.push(`${skill.name}（${error.message}）`);
        }
      }
      return {done, failed};
    },
  });
  if (!outcome) return;
  for (const name of outcome.done) skillView.picked.delete(name);
  if (outcome.failed.length) toast(`已启用 ${outcome.done.length} 个，${outcome.failed.length} 个没成：${outcome.failed.join('；')}`, true);
  else toast(`已启用 ${outcome.done.length} 个技能`);
  hooks.changed();
}

const skillMarks = (skill, {scope = false} = {}) => [
  skill.pack ? h('span', {class: 'tag info', title: '一类工作的入口：建工作项时选它，认领时平台展开它的开工必读技能'}, '技能包') : null,
  scope && scopeOf(skill) !== 'common' ? h('span', {class: scopeOf(skill) === 'special' ? 'tag warn' : 'tag info'}, labelOf(SKILL_SCOPES, scopeOf(skill))) : null,
  statusOf(skill) === 'draft' ? h('span', {class: 'tag warn'}, '待整理') : null,
  statusOf(skill) === 'retired' ? h('span', {class: 'tag'}, '已退役') : null,
  skill.mirror ? h('span', {class: 'tag', title: '外部仓库的镜像，以仓库为准'}, '镜像') : null,
  skill.pictures ? h('span', {class: 'tag'}, `带图 ${skill.pictures}`) : null,
  skill.known_since && Date.now() - Date.parse(skill.known_since) < 7 * 86400000 ? h('span', {class: 'tag ok-plain'}, '新') : null,
];

// 「更新」一栏：技能最后一次变动的时间，知道是谁动的就写上名字。
function updatedCell(skill) {
  const change = skill.last_change;
  const moment = change && (!skill.updated_at || change.at > skill.updated_at) ? change.at : skill.updated_at;
  if (!moment) return h('td', null, h('span', {class: 'faint'}, '—'));
  // 文件的修改时间和最后一条记录对得上，才能说是这个人改的；对不上就是有人直接改了目录里的文件。
  const known = change && Math.abs(Date.parse(change.at) - Date.parse(moment)) < 60000;
  const what = {'skill.saved': '在网页上改的', 'skill.changed': '采纳的提议', 'skill.filed': '整理', 'skill.restored': '退回旧版', 'skill.file_removed': '删了文件'};
  return h('td', {title: known ? `${change.author ? change.author.name : ''} ${what[change.kind] || ''}`.trim() : null},
    since(moment), known && change.author ? h('div', {class: 'small muted col-who'}, change.author.name) : null);
}

function skillRow(skill, library, {problems = null, scope = false, origin = false, pick = null, onpick = null} = {}) {
  const steps = skill.steps || [];
  const tags = skill.tags || [];
  const box = pick ? h('input', {type: 'checkbox', checked: pick.has(skill.name), 'aria-label': '选中 ' + skill.name, onchange: () => {
    pick[box.checked ? 'add' : 'delete'](skill.name);
    onpick();
  }}) : null;
  return h('tr', {class: statusOf(skill) === 'retired' ? 'retired' : null},
    pick ? h('td', {class: 'col-pick'}, box) : null,
    h('td', null,
      h('div', {class: 'row tight'},
        h('a', {class: 'skill-name', href: '#/skills/' + encodeURIComponent(skill.name)}, skill.name), skillMarks(skill, {scope})),
      skill.description ? h('div', {class: 'small muted skill-desc', title: skill.description}, skill.description) : null,
      problems ? h('ul', {class: 'skill-problems'}, problems.map(text => h('li', null, text))) : null),
    h('td', null, tags.length ? h('div', {class: 'row tight'}, tags.slice(0, 4).map(tag => h('span', {class: 'tag'}, tag)),
      tags.length > 4 ? h('span', {class: 'small faint', title: tags.join(' · ')}, `+${tags.length - 4}`) : null) : h('span', {class: 'faint'}, '—')),
    origin ? originCell(skill) : null,
    h('td', {class: 'num', title: skill.reads === undefined ? null : `累计被读 ${skill.reads} 次`},
      skill.reads_recent === undefined ? '—' : skill.reads_recent || h('span', {class: 'faint'}, '0')),
    h('td', {class: 'num', title: steps.map(step => `${step.name} 第 ${step.step} 步 ${step.step_name}`).join('\n') || null},
      steps.length || h('span', {class: 'faint'}, '0')),
    updatedCell(skill),
    problems && manages() ? h('td', null, h('button', {class: 'btn mini', onclick: () => fileSkill(skill, library,
      statusOf(skill) === 'draft' ? {status: 'active'} : {})}, statusOf(skill) === 'draft' ? '整理并启用' : '整理')) : null);
}

const skillTable = (rows, {action = false, origin = false, pick = false} = {}) => h('div', {class: 'tbl-wrap'}, h('table', {class: 'tbl skill-tbl'},
  h('thead', null, h('tr', null, pick ? h('th', {class: 'col-pick'}) : null, h('th', null, '技能'), h('th', {class: 'col-for'}, '适用'),
    origin ? h('th', {class: 'col-origin'}, '来源') : null,
    h('th', {class: 'num col-reads'}, '近 30 天读取'), h('th', {class: 'num col-steps'}, '管线引用'), h('th', {class: 'col-updated'}, '更新'),
    action ? h('th', {class: 'col-act'}) : null)),
  h('tbody', null, rows)));

export function skills(wanted) {
  return wanted ? skillPage(wanted) : skillList();
}

function skillList() {
  // 地址里可以点名页签：工作台上的「技能改动」点过来直接落在待审批。
  const asked = new URLSearchParams(location.hash.split('?')[1] || '').get('tab');
  if (asked && SKILL_TABS.some(([key]) => key === asked)) {
    skillView.tab = asked;
    skillView.landed = true;
  }
  const results = h('div', {class: 'stack'});
  const tabs = h('div', {class: 'tabs status-tabs', role: 'group', 'aria-label': '按范围看'});
  const filters = h('div', {class: 'filters skill-filters'});
  let library = null;
  const control = (key, options, label) => select(options, skillView[key], {'aria-label': label, onchange: event => {
    skillView[key] = event.currentTarget.value;
    draw();
  }});
  const search = h('input', {type: 'search', class: 'grow', placeholder: '按名称、说明、标签搜，专项技能也能搜到', value: skillView.q,
    'aria-label': '搜索技能', oninput: event => {
      skillView.q = event.currentTarget.value;
      draw();
    }});
  const craft = control('craft', [['', '全部工种'], ...CRAFTS.map(entry => [entry, entry])], '工种');
  const domain = control('domain', [['', '全部领域']], '领域');
  const source = control('source', [['', '全部来源'], ['proposal', 'Agent 或命令行提议的'], ['upload', '网页上传的'], ['disk', '随技能库的']], '来源');
  const sort = control('sort', SKILL_SORTS, '排序');
  fill(filters, search, craft, domain, source, sort);

  const matches = skill => {
    const words = skillView.q.toLowerCase().split(/\s+/).filter(Boolean);
    const text = [skill.name, skill.description, skill.domain, ...(skill.tags || []), ...(skill.for || [])].join(' ').toLowerCase();
    return words.every(word => text.includes(word))
      && (!skillView.craft || (skill.tags || []).includes(skillView.craft))
      && (!skillView.domain || (skill.domain || NO_DOMAIN) === skillView.domain)
      && (!skillView.source || (skill.origin ? skill.origin.how : 'disk') === skillView.source);
  };
  const inTab = {
    usual: skill => statusOf(skill) === 'active' && scopeOf(skill) !== 'special',
    packs: skill => statusOf(skill) === 'active' && !!skill.pack,
    all: () => true,
    special: skill => statusOf(skill) === 'active' && scopeOf(skill) === 'special',
    draft: skill => statusOf(skill) === 'draft',
    cleanup: skill => (skill.cleanup || []).length > 0,
  };
  const sorted = rows => [...rows].sort({
    used: (a, b) => (b.reads_recent || 0) - (a.reads_recent || 0) || a.name.localeCompare(b.name),
    updated: (a, b) => (b.updated_at || '').localeCompare(a.updated_at || '') || a.name.localeCompare(b.name),
    name: (a, b) => a.name.localeCompare(b.name),
  }[skillView.sort]);
  // 通用的单独一组排最前，其余按领域分；没定领域的归到最后。
  const groupOf = skill => (scopeOf(skill) === 'core' ? '通用' : skill.domain || NO_DOMAIN);

  function draw() {
    if (!library) return;
    const all = library.skills;
    const waiting = library.changes || [];
    const origin = all.some(skill => skill.origin); // 平台没升级到记来源的版本时，不摆这一栏。
    const boss = manages();
    // 管理者一进来，有待审批的就先看待审批；之后切到哪儿都随他。
    if (!skillView.landed) {
      skillView.landed = true;
      if (boss && waiting.length && skillView.tab === 'usual') skillView.tab = 'review';
    }
    const shown = SKILL_TABS.filter(([key]) => (key !== 'story' || library.activity)
      && (key !== 'packs' || all.some(skill => skill.pack !== undefined)));
    if (!shown.some(([key]) => key === skillView.tab)) skillView.tab = 'usual';
    const known = [...new Set(all.map(skill => skill.domain || NO_DOMAIN))].sort((a, b) => (a === NO_DOMAIN) - (b === NO_DOMAIN) || a.localeCompare(b));
    fill(domain, [h('option', {value: ''}, '全部领域'), ...known.map(entry => h('option', {value: entry}, entry))]);
    domain.value = known.includes(skillView.domain) ? skillView.domain : (skillView.domain = '');
    source.hidden = !origin;
    if (!origin) skillView.source = '';
    const numbers = {review: waiting.length};
    fill(tabs, shown.map(([key, label]) => {
      const number = key === 'story' ? null : key in numbers ? numbers[key] : all.filter(inTab[key]).length;
      const urgent = (key === 'draft' || key === 'cleanup' || key === 'review') && number;
      return h('button', {class: [skillView.tab === key ? 'on' : '', key === 'review' ? 'tab-gap' : ''].join(' ').trim() || null,
        'aria-pressed': String(skillView.tab === key), onclick: () => {
          skillView.tab = key;
          draw();
        }}, label, number === null ? null : h('span', {class: urgent ? 'count warn' : 'count'}, number));
    }));
    const inbox = skillView.tab === 'review' || skillView.tab === 'story';
    filters.hidden = inbox;

    if (skillView.tab === 'review') {
      const people = new Set(waiting.map(change => (change.by ? change.by.id : '')));
      const touched = new Set(waiting.map(change => change.skill));
      fill(results, waiting.length ? [
        h('div', {class: 'small muted'}, `${touched.size} 个技能的 ${waiting.length} 项改动，来自 ${people.size} 人。`
          + (boss ? '同一个技能的文件并成一包：点文件名看对比，整包采纳，或者勾几项一起处理。' : '管理者采纳后才写进技能库。')),
        skillChangeList(waiting),
      ] : h('div', {class: 'empty'}, '没有待审批的改动。Agent 或成员提上来的新技能和改动会出现在这里。'));
      return;
    }
    if (skillView.tab === 'story') {
      fill(results, h('div', {class: 'small muted'}, '最近谁往技能库里放了什么、改了什么、采纳了谁的提议。读取不算在内。'),
        card(null, storyList(library.activity)));
      return;
    }

    const searching = !!skillView.q.trim();
    const found = all.filter(matches);
    const drafts = all.filter(inTab.draft).length;
    const banners = boss ? [
      drafts && skillView.tab !== 'draft' ? h('div', {class: 'banner warn row'},
        h('strong', null, `${drafts} 个新上传的技能待整理`),
        h('span', {class: 'grow'}, '补齐领域和档位后才启用；在那之前 Agent 看不到它们。'),
        h('button', {class: 'btn mini', onclick: () => {
          skillView.tab = 'draft';
          draw();
        }}, '去整理')) : null,
    ] : null;

    if (skillView.tab === 'draft' || skillView.tab === 'cleanup') {
      const drafting = skillView.tab === 'draft';
      const rows = sorted(found.filter(inTab[skillView.tab]));
      const reasons = skill => (drafting
        ? (skill.checks || []).filter(check => !check.ok).map(check => check.text)
        : skill.cleanup);
      // 待整理的可以勾几个一起定档位和领域。
      const pick = drafting && boss && rows.length > 1 ? skillView.picked : null;
      if (pick) for (const name of [...pick]) if (!rows.some(skill => skill.name === name)) pick.delete(name);
      const chosen = () => rows.filter(skill => pick.has(skill.name));
      const bar = pick ? h('div', {class: 'review-bar'},
        h('label', {class: 'row tight small'}, h('input', {type: 'checkbox', 'aria-label': '全选',
          checked: pick.size === rows.length, indeterminate: pick.size > 0 && pick.size < rows.length, onchange: event => {
            for (const skill of rows) pick[event.currentTarget.checked ? 'add' : 'delete'](skill.name);
            draw();
          }}), '全选'),
        h('span', {class: 'small muted grow'}, pick.size ? `已选 ${pick.size} / ${rows.length} 个` : '勾几个定成同一个档位和领域，一起启用；也可以一个一个整理'),
        h('button', {class: 'btn mini primary', disabled: !pick.size, onclick: () => fileSkills(chosen(), library)}, '整理并启用所选')) : null;
      fill(results, banners, rows.length
        ? [bar, h('section', {class: 'skill-group'}, skillTable(rows.map(skill =>
          skillRow(skill, library, {problems: reasons(skill), scope: true, origin, pick, onpick: draw})), {action: boss, origin, pick: !!pick}))]
        : h('div', {class: 'empty'}, drafting ? '没有待整理的技能' : '没有要清理的技能'));
      return;
    }
    // 「常用」里专项默认收起，每组后面写着还有几个；搜东西的时候不分档位，搜到什么列什么。
    const usual = skillView.tab === 'usual';
    const visible = found.filter(skill => (usual && searching ? statusOf(skill) === 'active' : inTab[skillView.tab](skill)));
    const hidden = usual && !searching ? found.filter(inTab.special) : [];
    const names = [...new Set([...visible, ...hidden].map(groupOf))].sort((a, b) =>
      (b === '通用') - (a === '通用') || (a === NO_DOMAIN) - (b === NO_DOMAIN) || a.localeCompare(b));
    const groups = names.map(name => {
      const mine = sorted(visible.filter(skill => groupOf(skill) === name));
      const extra = sorted(hidden.filter(skill => groupOf(skill) === name));
      const closed = skillView.closed.has(name);
      const opened = skillView.opened.has(name);
      const listed = opened ? [...mine, ...extra] : mine;
      const toggle = (set, key) => () => {
        if (set.has(key)) set.delete(key); else set.add(key);
        draw();
      };
      return h('section', {class: 'skill-group'},
        h('div', {class: 'skill-group-head'},
          h('button', {class: closed ? 'skill-fold' : 'skill-fold open', 'aria-expanded': String(!closed), 'aria-label': (closed ? '展开 ' : '收起 ') + name,
            onclick: toggle(skillView.closed, name)}, icon('chevron', 14)),
          h('h2', null, name),
          h('span', {class: 'small muted grow'}, usual && !searching ? `${mine.length} 个常用` + (extra.length ? ` · 另有专项 ${extra.length} 个` : '') : `${mine.length} 个`),
          extra.length ? h('button', {class: 'btn mini', onclick: toggle(skillView.opened, name)}, opened ? '收起专项' : '展开专项') : null),
        closed ? null : listed.length
          ? skillTable(listed.map(skill => skillRow(skill, library, {scope: !usual || searching || opened, origin})), {origin})
          : h('div', {class: 'empty small'}, '这一组只有专项技能，点「展开专项」看'));
    });
    fill(results, banners, groups.length ? groups : h('div', {class: 'empty'}, searching ? `没有找到「${skillView.q.trim()}」` : '暂无'));
  }

  const view = page(() => get('/skills'), fresh => {
    library = fresh;
    draw();
    return [
      h('div', {class: 'head'}, h('h1', {class: 'grow'}, '技能库'),
        h('button', {class: 'btn', onclick: () => howToAdd(library)}, '怎么提交技能'),
        manages() ? [h('button', {class: 'btn', onclick: () => uploadSkillFolder()}, '上传文件夹'),
          h('button', {class: 'btn primary', onclick: newSkill}, '新建技能')] : null),
      tabs,
      filters,
      results,
    ];
  });
  return view;
}

function skillPage(name) {
  // 地址里可以带文件和版本：读取记录点过来，看到的是当时读的那份。
  const asked = new URLSearchParams(location.hash.split('?')[1] || '');
  let file = asked.get('file') || 'SKILL.md';
  let version = asked.get('version') || '';
  const view = page(async () => {
    const library = await get('/skills');
    let doc = null;
    let failure = '';
    try {
      doc = await get(path('skills', name), {file, version});
    } catch (error) {
      failure = error.message;
    }
    // 变更记录是后加的：平台还没升级时取不到，就不摆。
    const story = await get(path('skills', name) + '/history').then(found => found.events, () => null);
    return {library, doc, failure, story};
  }, ({library, doc, failure, story}) => {
    const skill = library.skills.find(entry => entry.name === name) || {name};
    const waiting = (library.changes || []).filter(change => change.skill === name);
    const proposals = waiting.length ? card(['待审批的改动', count(waiting.length)], skillChangeList(waiting)) : null;
    if (!doc) {
      return [h('div', {class: 'head'}, h('h1', {class: 'grow'}, name), h('a', {href: '#/skills'}, '全部技能')),
        proposals, h('div', {class: 'banner bad'}, failure || '没有这个技能。')];
    }
    // 这个文件留底的各版。只有一版时不摆选择。
    const known = [...(doc.versions || [])];
    if (!doc.image && !known.some(entry => entry.version === doc.file_version)) known.unshift({version: doc.file_version});
    const latest = known.find(entry => entry.current);
    const old = !!(latest && latest.version !== doc.file_version);
    const pick = known.length > 1 ? select(
      known.map(entry => [entry.version, [
        '@' + entry.version, entry.current ? '当前' : stamp(entry.first_seen), entry.reads ? `读过 ${entry.reads} 次` : '',
      ].filter(Boolean).join(' · ')]),
      doc.file_version,
      {'aria-label': '版本', onchange: event => {
        version = latest && event.currentTarget.value === latest.version ? '' : event.currentTarget.value;
        view.refresh();
      }}) : null;
    const mirror = !!skill.mirror;
    const boss = manages();
    const writable = boss && !mirror;
    const restore = old && writable ? h('button', {class: 'btn mini', onclick: async () => {
      const done = await ask({
        title: `把 ${doc.file} 退回 @${doc.file_version}`, submitLabel: '退回这一版',
        submit: () => post(path('skills', name) + '/restore', {file: doc.file, version: doc.file_version}),
      });
      if (done) {
        version = '';
        toast('已退回');
        hooks.changed();
      }
    }}, '退回这一版') : null;
    const open = entry => () => {
      file = entry;
      version = '';
      view.refresh();
    };
    const pictures = doc.files.filter(entry => SKILL_IMAGE.test(entry));
    const texts = doc.files.filter(entry => !SKILL_IMAGE.test(entry));
    const removal = entry => (writable ? () => removeSkillFile(name, entry) : null);
    const setStatus = (status, title, intro) => async () => {
      const done = await ask({title, intro, submitLabel: '确定', submit: () => patch(path('skills', name) + '/meta', {status})});
      if (done) hooks.changed();
    };
    const steps = skill.steps || [];
    const reads = library.reads.filter(read => read.skill === name);
    const fact = (label, ...body) => h('div', {class: 'skill-fact'}, h('div', {class: 'small muted'}, label), body);
    const special = scopeOf(skill) === 'special';
    const origin = originOf(skill);

    return [
      h('div', {class: 'small muted'}, h('a', {href: '#/skills'}, '技能库'), ' / ', scopeOf(skill) === 'core' ? '通用' : skill.domain || NO_DOMAIN, ' / ', name),
      h('div', {class: 'head'},
        h('div', {class: 'grow stack tight'}, h('h1', null, name),
          h('div', {class: 'row tight'},
            h('span', {class: special ? 'tag warn' : 'tag info'}, labelOf(SKILL_SCOPES, scopeOf(skill))),
            skill.domain ? h('span', {class: 'tag info'}, skill.domain) : null,
            statusOf(skill) === 'active' ? h('span', {class: 'tag ok'}, '启用中') : null,
            skillMarks(skill), (skill.tags || []).map(tag => h('span', {class: 'tag'}, tag)))),
        writable ? [
          old || doc.image ? null : h('button', {class: 'btn', onclick: () => editSkillFile(name, doc.file, doc.content)}, '编辑'),
          h('button', {class: 'btn', onclick: () => editSkillFile(name, '', '')}, '添加文件'),
          h('button', {class: 'btn', onclick: () => addSkillPictures(name)}, '添加图片'),
          h('button', {class: 'btn', onclick: () => uploadSkillFolder(name)}, '上传文件夹'),
        ] : null,
        boss && skill.status ? [
          h('button', {class: 'btn', onclick: () => fileSkill(skill, library)}, '整理'),
          statusOf(skill) === 'retired'
            ? h('button', {class: 'btn', onclick: setStatus('active', `重新启用 ${name}`, '启用后 Agent 又能搜到它。')}, '重新启用')
            : statusOf(skill) === 'active'
              ? h('button', {class: 'btn', onclick: setStatus('retired', `退役 ${name}`, '退役后 Agent 搜不到它，文件和历史都留着，随时可以重新启用。')}, '退役') : null,
        ] : null),
      mirror ? h('div', {class: 'banner'}, '这是外部仓库里技能的镜像，以仓库为准：正文、说明和标签要改就改仓库里的原文并提交，再同步过来。档位、领域这些可以在这里整理。') : null,
      statusOf(skill) === 'draft' ? h('div', {class: 'banner warn row'}, h('span', {class: 'grow'}, '这个技能还在待整理，Agent 看不到。定好档位和领域后启用。'),
        boss ? h('button', {class: 'btn mini', onclick: () => fileSkill(skill, library, {status: 'active'})}, '整理并启用') : null) : null,
      proposals,
      h('div', {class: 'skill-detail'},
        h('aside', {class: 'card skill-files', 'aria-label': '文件'},
          h('div', {class: 'small muted'}, `文本 ${texts.length}`),
          h('div', {class: 'skill-file-list'}, texts.map(entry => h('button', {
            class: entry === doc.file ? 'skill-file on' : 'skill-file', title: entry, onclick: open(entry)}, entry))),
          pictures.length ? [h('div', {class: 'small muted'}, `图片 ${pictures.length} / 30`),
            h('div', {class: 'skill-gallery'}, pictures.map(entry => skillPicture(name, entry, {thumb: true, onRemove: removal(entry)})))] : null),
        card(null,
          h('div', {class: 'row'},
            old ? h('span', {class: 'tag warn'}, '旧版') : null, restore,
            pick ? [h('span', {class: 'id title'}, doc.file), h('span', {class: 'verpick'}, pick)]
              : h('span', {class: 'id title grow'}, `${doc.file} @${doc.file_version}`),
            writable && doc.file !== 'SKILL.md' && !doc.image ? h('button', {class: 'btn mini', onclick: async () => {
              if (await removeSkillFile(name, doc.file)) open('SKILL.md')();
            }}, '删除这个文件') : null),
          doc.description && doc.file === 'SKILL.md' ? h('p', {class: 'skill-when'}, doc.description) : null,
          doc.image ? skillPicture(name, doc.file, {onRemove: removal(doc.file)})
            : doc.file.toLowerCase().endsWith('.md')
              ? fillSkillPictures(markdown(doc.content.replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n?/, '').replace(/<!--[\s\S]*?-->/g, '')),
                name, doc.file, doc.files)
              : h('pre', {class: 'doc'}, doc.content)),
        h('aside', {class: 'card skill-info', 'aria-label': '这个技能的情况'},
          fact('什么时候会被带出来',
            steps.length ? h('ul', {class: 'skill-facts'}, steps.map(step => h('li', null,
              h('a', {href: '#/pipelines/' + encodeURIComponent(step.pipeline)}, step.name), ` 第 ${step.step} 步 ${step.step_name}`))) : null,
            (skill.for || []).length ? h('div', {class: 'small'},
              skill.pack ? '建带这些标签或工种的工作项时，排在可选的技能包里：' : '认领带这些标签或工种的工作项时作为建议：',
              h('span', {class: 'row tight'}, skill.for.map(tag => h('span', {class: 'tag'}, tag)))) : null,
            (skill.in_packs || []).length ? h('div', {class: 'small'}, '是这些技能包的开工必读，选了包的工作项认领时带出来：',
              h('span', {class: 'row tight'}, skill.in_packs.map(pack =>
                h('a', {class: 'chip platform', href: '#/skills/' + encodeURIComponent(pack)}, pack)))) : null,
            (skill.paths || []).length ? h('div', {class: 'small'}, '交付的改动里有这些文件、却没读过它时，平台会提醒：',
              h('span', {class: 'row tight'}, skill.paths.map(glob => h('code', null, glob)))) : null,
            h('div', {class: 'small muted'}, statusOf(skill) !== 'active' ? 'Agent 现在搜不到它。'
              : skill.pack ? '技能包：在 Agent 建工作项时的选包清单里。'
                : special ? '专项：平时不在 Agent 的默认清单里，被点名、被标签匹配或被搜到时才出现。'
                  : (skill.in_packs || []).length ? '归在技能包里，不在默认清单里单列；搜得到。'
                    : '在 Agent 的默认清单里。'),
            !steps.length && !(skill.for || []).length && special ? h('div', {class: 'small warn-text'}, '没有管线步骤点它，也没填适用的标签：现在只有搜得到。') : null),
          skill.pack ? fact('包里有什么',
            h('div', {class: 'small'}, '开工必读：'),
            h('ul', {class: 'skill-facts'}, (skill.includes || []).map(entry => {
              const there = library.skills.find(other => other.name === entry);
              return h('li', null, there && statusOf(there) === 'active'
                ? h('a', {href: '#/skills/' + encodeURIComponent(entry), title: there.description}, entry)
                : h('span', {class: 'warn-text'}, entry + '（不在库里或没启用）'));
            })),
            (skill.separate || []).length ? h('div', {class: 'small'}, '要单列成子项、各有人负责的环节：',
              h('span', {class: 'row tight'}, skill.separate.map(part => h('span', {class: 'tag'}, part)))) : null,
            (skill.checks || []).filter(check => !check.ok && ['includes', 'pack_size', 'applies'].includes(check.key))
              .map(check => h('div', {class: 'small warn-text'}, check.text))) : null,
          fact('使用情况',
            skill.reads === undefined ? h('div', {class: 'small muted'}, '暂无统计') : h('div', {class: 'small'}, `近 30 天被读 ${skill.reads_recent} 次，累计 ${skill.reads} 次`),
            reads.length ? h('ul', {class: 'skill-facts'}, reads.slice(0, 5).map(read => h('li', {class: 'row tight'}, personChip(read.by),
              read.item_id ? itemButton({id: read.item_id}, read.item_id) : null,
              h('a', {class: 'small', href: skillLink(read), title: read.file + ' @' + read.version}, read.file.split('/').pop()), since(read.at))))
              : h('div', {class: 'small muted'}, '还没有人读过')),
          origin ? fact('来源',
            h('div', {class: 'row tight small'}, origin.who ? personChip(origin.who) : null, origin.label,
              skill.origin.at ? since(skill.origin.at) : null),
            h('div', {class: 'small muted'}, origin.title)) : null,
          fact('维护',
            h('div', {class: 'small'}, '负责人：', skill.owner || h('span', {class: 'faint'}, '未定')),
            skill.updated_at ? h('div', {class: 'small'}, '上次更新：', since(skill.updated_at, '', 'small')) : null,
            (skill.items || []).length ? h('div', {class: 'small'}, `列在 ${skill.items.length} 个工作项上`) : null),
          (skill.checks || []).length ? fact('入库检查', h('ul', {class: 'skill-facts'}, skill.checks.map(check =>
            h('li', {class: check.ok ? 'small' : 'small warn-text'}, check.ok ? '通过：' : '要看：', check.text)))) : null)),
      story ? card(['变更记录', count(storyGroups(story).length)],
        story.length ? storyList(story, {withSkill: false})
          : h('div', {class: 'empty'}, '平台上还没有它的变更记录：随技能库目录带来之后，没有人在网页上改过，也没有采纳过对它的提议。')) : null,
    ];
  });
  return view;
}

// ---- 成员

const ROLES = [['member', '执行者'], ['manager', '管理者'], ['admin', '管理员'], ['viewer', '只读']];
const ROLE_HELP = '管理者可排期、指派、审核、发布；管理员还可管成员和令牌。只读什么都能看、什么都不能改，给只负责答疑的机器人用。';

const tokenFile = String.raw`$env:USERPROFILE\.aipm-hub\token`;

function saveTokenCommand(token) {
  return [
    String.raw`New-Item -ItemType Directory -Force "$env:USERPROFILE\.aipm-hub" | Out-Null`,
    `Set-Content -NoNewline -Encoding ascii "${tokenFile}" "${token}"`,
  ].join('\n');
}

function tokenPanel(member) {
  const body = panel(`${member.name} 的令牌`);
  const label = h('input', {type: 'text', placeholder: '用途', 'aria-label': '用途', autocomplete: 'off'});
  async function draw(fresh) {
    let rows;
    try {
      rows = await get(path('members', member.id, 'tokens'));
    } catch (error) {
      fill(body, h('div', {class: 'banner bad'}, error.message));
      return;
    }
    const live = rows.filter(row => !row.revoked_at);
    const freshPrompt = fresh ? buildAgentInstallPrompt({
      origin: location.origin,
      scope: 'workspace',
      host: 'auto',
      tokenValue: fresh.token,
    }) : '';
    fill(body,
      fresh ? h('div', {class: 'stack'},
        h('div', {class: 'banner info'}, '只显示这一次，现在复制。建议直接复制下方「给 Agent 的安装提示词」发给你的 AI 助手自动完成接入。'),
        code(fresh.token, '令牌'),
        h('div', {class: 'row'},
          h('button', {
            class: 'btn primary', type: 'button',
            onclick: () => copy(freshPrompt, '带个人令牌的 Agent 安装提示词（仅限发给自己的本机 Agent）'),
          }, '一键复制：给 Agent 的安装提示词（含此令牌）'),
          h('a', {class: 'btn', href: '#/connect', onclick: () => body.closest('dialog').close()}, '打开接入 Agent 页')),
        h('details', null,
          h('summary', {class: 'small muted'}, '手动保存令牌到本机（PowerShell）'),
          code(saveTokenCommand(fresh.token)))) : null,
      live.length
        ? h('ul', {class: 'list'}, live.map(row => h('li', null,
          h('span', {class: 'title grow'}, row.label || '—'),
          h('span', {class: 'small faint'}, `${stamp(row.created_at)} 签发`),
          h('button', {class: 'btn mini danger', onclick: async () => {
            try {
              await del(path('members', member.id, 'tokens', row.id));
              toast('已吊销');
            } catch (error) {
              toast(error.message, true);
            }
            draw();
          }}, '吊销'))))
        : fresh ? null : h('div', {class: 'empty'}, '暂无'),
      rows.length > live.length ? h('div', {class: 'small faint'}, `已吊销 ${rows.length - live.length} 个`) : null,
      member.active ? h('div', {class: 'row'}, h('span', {class: 'grow'}, label), h('button', {class: 'btn primary', onclick: async () => {
        try {
          const issued = await post(path('members', member.id, 'tokens'), {label: label.value});
          label.value = '';
          draw(issued);
        } catch (error) {
          toast(error.message, true);
        }
      }}, '签发')) : null);
  }
  draw();
}

// 一位成员的 Agent 接入情况。平台只看得到连过来的 Agent：装了没启动过的，这里看不到。
const AGENT_RECENT = 10 * 60 * 1000;
const AGENTS_SHOWN = 3;
function memberAgents(member) {
  const agents = member.agents;
  if (!agents) return h('span', {class: 'faint'}, '—'); // 平台还没升级到记录连接的版本。
  if (!agents.length) {
    return member.tokens
      ? h('span', {class: 'small muted', title: '令牌已经发了，但还没有 Agent 用它连过平台'}, '有令牌，Agent 还没连过')
      : h('span', {class: 'small faint'}, '还没有令牌');
  }
  const line = entry => {
    const recent = Date.now() - Date.parse(entry.last_seen) < AGENT_RECENT;
    return h('div', {class: 'member-agent', title: [
      entry.agent, entry.machine ? `机器 ${entry.machine}` : '直接连接，没有报机器名', entry.client ? `客户端 ${entry.client}` : '',
      `第一次连 ${stamp(entry.first_seen)}`, `最近一次 ${stamp(entry.last_seen)}`,
    ].filter(Boolean).join('\n')},
      h('span', {class: recent ? 'agent-dot on' : 'agent-dot', 'aria-hidden': 'true'}),
      agentChip(entry.agent), machineChip(entry.machine),
      recent ? h('span', {class: 'small ok-text nowrap'}, '刚在用') : since(entry.last_seen),
      entry.outdated ? h('span', {class: 'tag warn', title: `${entry.client}，平台上已经有新的，重启 Agent 就会更新`}, '客户端旧') : null);
  };
  const rest = agents.slice(AGENTS_SHOWN);
  return h('div', {class: 'member-agents'}, agents.slice(0, AGENTS_SHOWN).map(line),
    rest.length ? h('details', null, h('summary', {class: 'small muted'}, `另有 ${rest.length} 个`), rest.map(line)) : null);
}

export function members() {
  return page(() => loadMembers(), list => {
    const admin = isAdmin();
    const me = session.me.id;
    const add = async () => {
      const made = await ask({
        title: '添加成员', submitLabel: '添加', intro: ROLE_HELP,
        fields: [
          {name: 'id', label: '编号', hint: '之后不能改', required: true, placeholder: 'zhangsan'},
          [{name: 'name', label: '姓名'}, {name: 'role', label: '角色', kind: 'select', options: ROLES, value: 'member'}],
        ],
        submit: values => post('/members', values),
      });
      if (made) {
        await hooks.changed();
        tokenPanel(made);
      }
    };
    const edit = member => async () => {
      const saved = await ask({
        title: `编辑 ${member.name}`, intro: ROLE_HELP,
        fields: [[
          {name: 'name', label: '姓名', value: member.name},
          {name: 'role', label: '角色', kind: 'select', options: ROLES, value: member.role},
        ]],
        submit: values => patch(path('members', member.id), values),
      });
      if (saved) hooks.changed();
    };
    const toggle = member => async () => {
      const saved = await ask({
        title: member.active ? `停用 ${member.name}` : `恢复 ${member.name}`,
        intro: member.active ? '令牌立刻失效，记录保留。' : '',
        submitLabel: member.active ? '停用' : '恢复', danger: member.active,
        submit: () => patch(path('members', member.id), {active: !member.active}),
      });
      if (saved) hooks.changed();
    };
    const working = list.filter(member => member.active);
    const connected = working.filter(member => (member.agents || []).length).length;
    const waiting = working.filter(member => !(member.agents || []).length && member.tokens).length;
    const bare = working.filter(member => !(member.agents || []).length && member.tokens === 0).length;
    return [
      h('div', {class: 'head'},
        h('h1', {class: 'grow'}, '成员'),
        admin ? h('button', {class: 'btn primary', onclick: add}, '添加成员') : null),
      working.some(member => member.agents) ? h('div', {class: 'small muted'},
        `${working.length} 位在用的成员里，${connected} 位的 Agent 连过平台`,
        waiting ? `，${waiting} 位领了令牌还没连过` : '', bare ? `，${bare} 位还没有令牌` : '', '。') : null,
      table(['姓名', '编号', '角色', '状态', 'Agent 接入', '加入', ''], list.map(member => h('tr', {class: member.active ? '' : 'off'},
        h('td', null, h('b', null, member.name), member.id === me ? h('span', {class: 'small faint'}, '　我') : null),
        h('td', null, h('span', {class: 'id'}, member.id)),
        h('td', {class: 'nowrap'}, member.role_label),
        h('td', {class: 'nowrap'}, member.active ? h('span', {class: 'tag ok'}, '在用') : h('span', {class: 'tag'}, '已停用')),
        h('td', null, memberAgents(member)),
        h('td', {class: 'nowrap'}, h('span', {class: 'small faint'}, stamp(member.created_at))),
        h('td', null, h('div', {class: 'row end'},
          admin || member.id === me ? h('button', {class: 'btn mini', onclick: () => tokenPanel(member)}, member.id === me ? '我的令牌' : '令牌') : null,
          admin ? h('button', {class: 'btn mini', onclick: edit(member)}, '编辑') : null,
          admin && member.id !== me ? h('button', {class: 'btn mini', onclick: toggle(member)}, member.active ? '停用' : '恢复') : null))))),
    ];
  });
}

// ---- 接入 Agent

// 与 hub/tools.py、hub/pipeline_routes.py、hub/attachment_routes.py 里登记的工具对应。
const TOOLS = [
  ['做手上的活', [
    ['platform_status', '确认身份和平台状态'],
    ['find_tasks', '查工作项（支持标签、工种、快捷标记与排序）'],
    ['list_tags', '查看工作项标签库与颜色分组'],
    ['get_task', '读工作项内容（含交接、补丁与附件清单）'],
    ['claim_task', '认领并开始'],
    ['update_task', '上报进度、阻塞、修订号、经验或附带 .diff，或释放认领'],
    ['hand_over_task', '把工作项连同交接说明和 .diff 转交给其他成员/Agent'],
    ['submit_task', '交付结论、.diff 补丁、经验与技能改动提议，等人审核'],
    ['find_skills', '搜技能库'],
    ['load_skill', '读技能正文或历史版本'],
    ['propose_skill', '不挂工作项，直接提一个新技能或一处改动（可以带图片），等管理者采纳'],
  ]],
  ['附件与远端传达', [
    ['upload_attachment', '向工作项上传 .diff、.md/.markdown、日志或二进制附件（归档后保留 7 天）'],
    ['list_attachments', '查看工作项下所有附件及过期时间'],
    ['read_attachment', '按行分页读取附件正文或小体积 Base64 内容'],
  ]],
  ['安排工作', [
    ['create_task', '新建工作项，可直接套用管线'],
    ['edit_task', '修改工作项'],
    ['comment_task', '留言'],
    ['propose_breakdown', '拆成子项草案'],
    ['change_task_state', '搁置、放弃或重新打开（管理者）'],
    ['get_overview', '看眼下等着处理的事'],
    ['find_members', '看每人手上的活'],
    ['find_activity', '查动态'],
  ]],
  ['版本和管线', [
    ['get_version', '读版本的范围和进度'],
    ['get_merge_list', '读版本的合并指令和合并前检查'],
    ['find_commits', '看开发分支上的 Git / SVN 提交，哪些还没挂到工作项'],
    ['create_version', '新建版本（管理者）'],
    ['edit_version', '修改版本和阶段（管理者）'],
    ['get_pipeline', '读管线和生产进度'],
    ['get_pipeline_health', '看管线每一步的用时、退回、阻塞和经验'],
    ['save_pipeline', '新建或修改管线（管理者）'],
    ['apply_pipeline', '给工作项套用管线'],
  ]],
];
const HUMAN_ONLY = '确认草案、审核、勾选发布清单、标记发布、成员和令牌、采纳经验和技能改动、退回技能旧版、忽略提交、移除修订号只在网页上由人操作。';

function antigravityRule() {
  const name = platformName();
  return [
    `## ${name}（aipm）`,
    '',
    `这台机器接了 ${name}（MCP 服务器 aipm）。动手改任何会产生提交的东西之前，先读平台的流程说明并照做：\`~/.gemini/antigravity/mcp/aipm/instructions.md\`（命令行版在 \`~/.gemini/antigravity-cli/mcp/aipm/instructions.md\`）。`,
    '',
    '用户没给工作项编号时，先用 aipm 的 find_tasks 查有没有现成的工作项；没有就用 create_task 建一个派给自己，claim_task 认领后再开工，并把编号告诉用户。只读问答和排查不用建单。',
  ].join('\n');
}

function buildAgentInstallPrompt({origin, scope = 'workspace', host = 'auto', tokenValue = ''}) {
  const isHttps = origin.startsWith('https://');
  const tokenText = tokenValue.trim() || '<在此粘贴你的个人令牌>';
  const isWorkspace = scope === 'workspace';
  const scopeDesc = isWorkspace
    ? '仅安装到「当前工作区（项目级）」，不要改动其他不相关项目的配置'
    : '安装到「本机全局（用户级）」，让本机所有工作区都能使用 aipm';
  const caEnvArg = isHttps ? ' --env SSL_CERT_FILE="<CA_FILE>"' : '';
  const caEnvJson = isHttps ? ',"SSL_CERT_FILE":"<CA_FILE>"' : '';

  const hostBlock = {
    auto: isWorkspace
      ? [
        '- **自动识别你当前所在的 Agent 宿主**，按以下对应方式增量写入（**严禁覆盖已有的其它 MCP 项**）：',
        '  - **Claude Code**：在当前工作区根目录执行 `claude mcp add --scope project aipm --env AIPM_URL=' + origin + ' --env AIPM_HOME="<AIPM_HOME>" --env AIPM_TOKEN_FILE="<TOKEN_FILE>"' + caEnvArg + ' -- "<PYTHON_ABS>" "<LAUNCHER_ABS>" mcp`（写入工作区 `.mcp.json`）',
        '  - **Codex**：增量合并到 `<当前工作区>/.codex/config.toml` 的 `[mcp_servers.aipm]` 与 `[mcp_servers.aipm.env]`',
        '  - **Cursor**：增量合并到 `<当前工作区>/.cursor/mcp.json` 的 `mcpServers.aipm`',
        '  - **Antigravity**：增量合并到 `~/.gemini/config/mcp_config.json` 的 `mcpServers.aipm`（Antigravity 使用全局配置）',
      ].join('\n')
      : [
        '- **自动识别你当前所在的 Agent 宿主**，按以下对应方式增量写入全局配置（**严禁覆盖已有的其它 MCP 项**）：',
        '  - **Claude Code**：执行 `claude mcp add --scope user aipm --env AIPM_URL=' + origin + ' --env AIPM_HOME="<AIPM_HOME>" --env AIPM_TOKEN_FILE="<TOKEN_FILE>"' + caEnvArg + ' -- "<PYTHON_ABS>" "<LAUNCHER_ABS>" mcp`',
        '  - **Codex**：增量合并到 `~/.codex/config.toml` 的 `[mcp_servers.aipm]` 与 `[mcp_servers.aipm.env]`',
        '  - **Antigravity**：增量合并到 `~/.gemini/config/mcp_config.json` 的 `mcpServers.aipm`',
        '  - **Cursor**：增量合并到 `~/.cursor/mcp.json` 的 `mcpServers.aipm`',
      ].join('\n'),
    'claude-code': isWorkspace
      ? '- **Claude Code（当前工作区）**：在当前工作区根目录执行 `claude mcp add --scope project aipm --env AIPM_URL=' + origin + ' --env AIPM_HOME="<AIPM_HOME>" --env AIPM_TOKEN_FILE="<TOKEN_FILE>"' + caEnvArg + ' -- "<PYTHON_ABS>" "<LAUNCHER_ABS>" mcp`（或增量写入 `<当前工作区>/.mcp.json`，不覆盖其它项）。'
      : '- **Claude Code（全局）**：执行 `claude mcp add --scope user aipm --env AIPM_URL=' + origin + ' --env AIPM_HOME="<AIPM_HOME>" --env AIPM_TOKEN_FILE="<TOKEN_FILE>"' + caEnvArg + ' -- "<PYTHON_ABS>" "<LAUNCHER_ABS>" mcp`。',
    codex: isWorkspace
      ? '- **Codex（当前工作区）**：增量合并到 `<当前工作区>/.codex/config.toml`（保留已有全部 `[mcp_servers.*]` 配置），仅新增/更新 `[mcp_servers.aipm]` 与 `[mcp_servers.aipm.env]`（设置 `command = "<PYTHON_ABS>"`、`args = ["<LAUNCHER_ABS>", "mcp"]`、`startup_timeout_sec = 30`、`tool_timeout_sec = 120`、`enabled = true`）。'
      : '- **Codex（全局）**：增量合并到 `~/.codex/config.toml`（保留已有全部配置），仅新增/更新 `[mcp_servers.aipm]` 与 `[mcp_servers.aipm.env]`。',
    antigravity: '- **Antigravity**：增量合并到 `~/.gemini/config/mcp_config.json` 的 `mcpServers.aipm`（保留已有全部服务器，不覆盖其他 MCP）。',
    cursor: isWorkspace
      ? '- **Cursor（当前工作区）**：增量合并到 `<当前工作区>/.cursor/mcp.json` 的 `mcpServers.aipm`（保留已有全部服务器）。'
      : '- **Cursor（全局）**：增量合并到 `~/.cursor/mcp.json` 的 `mcpServers.aipm`（保留已有全部服务器）。',
  }[host] || '';

  let stepNum = 1;
  const steps = [];
  steps.push(`${stepNum++}. **检查本机环境**：确认当前操作系统（Windows / macOS / Linux）、当前工作区路径，以及可用的 Python（>= 3.10）绝对路径 \`<PYTHON_ABS>\`；创建本机目录 \`<AIPM_HOME>\`（Windows 为 \`%USERPROFILE%\\.aipm-hub\`，macOS/Linux 为 \`~/.aipm-hub\`）。路径写入配置文件时统一使用正斜杠 \`/\` 的绝对路径。`);
  if (isHttps) {
    steps.push(`${stepNum++}. **配置 CA 证书（仅内网自签 HTTPS 需要）**：若平台使用团队自签 CA，请向管理员获取 \`ca.pem\` 并保存到 \`<AIPM_HOME>/ca.pem\`（记为 \`<CA_FILE>\`），并在下方配置 \`SSL_CERT_FILE=<CA_FILE>\`；若使用系统已信任的正式证书，可省略 \`SSL_CERT_FILE\`。`);
  }
  steps.push(`${stepNum++}. **保存个人令牌（严禁入库）**：若上面「我的个人令牌」仍是占位符 \`<在此粘贴你的个人令牌>\`，先停下来向我索要（我可在 \`${origin}/#/members\` 点「我的令牌 → 签发」获取）。拿到后去掉首尾空白写入 \`<AIPM_HOME>/token\`（记为 \`<TOKEN_FILE>\`，macOS/Linux 设权限 \`600\`）。绝对不要把令牌明文写进项目目录或任何 \`.json\`/\`.toml\` 配置里。`);
  steps.push(`${stepNum++}. **安装平台客户端**：设置环境变量 \`AIPM_URL=${origin}\`、\`AIPM_HOME=<AIPM_HOME>\`${isHttps ? '（使用自签证书时同时设置 `SSL_CERT_FILE=<CA_FILE>`）' : ''}，下载 \`${origin}/client/launcher.py\` 到系统临时目录，运行 \`"<PYTHON_ABS>" <临时launcher.py> install\`。确认生成 \`<AIPM_HOME>/launcher.py\`（记为 \`<LAUNCHER_ABS>\`）。`);
  steps.push([
    `${stepNum++}. **增量写入 MCP 配置**（必须配齐 \`AIPM_URL\`、\`AIPM_HOME\`、\`AIPM_TOKEN_FILE\`${isHttps ? '，自签证书需配 `SSL_CERT_FILE`' : ''}）：`,
    hostBlock,
    `   - 通用 JSON 结构参考：\`{"mcpServers":{"aipm":{"command":"<PYTHON_ABS>","args":["<LAUNCHER_ABS>","mcp"],"env":{"AIPM_URL":"${origin}","AIPM_HOME":"<AIPM_HOME>","AIPM_TOKEN_FILE":"<TOKEN_FILE>"${caEnvJson}}}}}\`。`,
    isWorkspace
      ? '   - **防误提交提醒**：不要把工作区里包含本机绝对路径的 `.mcp.json` / `.codex/config.toml` / `.cursor/mcp.json` 提交到 SVN 或 Git。'
      : '',
  ].filter(Boolean).join('\n'));
  if (host === 'auto' || host === 'antigravity') {
    const name = platformName();
    steps.push([
      `${stepNum++}. **写入常驻规则（${host === 'auto' ? '只有 Antigravity 要做，其他 Agent 跳过' : 'Antigravity'}）**：Antigravity 不会把平台随连接下发的流程说明放进上下文，所以把下面这段追加到全局规则文件 \`~/.gemini/GEMINI.md\`（Windows 为 \`%USERPROFILE%\\.gemini\\GEMINI.md\`）。文件不存在就新建，已有内容全部保留；已经有「${name}（aipm）」这一节就不要重复加。`,
      '',
      '```markdown',
      antigravityRule(),
      '```',
    ].join('\n'));
  }
  steps.push(`${stepNum}. **连通自检与回报**：使用 \`<PYTHON_ABS>\` 带 \`Bearer <令牌>\`${isHttps ? '（自签证书带 `SSL_CERT_FILE=<CA_FILE>`）' : ''} 分别请求 \`${origin}/ready\` 和 \`${origin}/api/v1/me\`（命令输出中不要回显令牌原文），确认 \`database == "ready"\` 以及返回的成员姓名和角色。完成后汇报写入的配置文件路径，并提醒我新开一个 Agent 会话验证 \`aipm\` 的 \`platform_status\` 和 \`find_tasks\`。`);

  return [
    `请帮我把「${platformName()}（aipm）」的 MCP 客户端安装并配置好。`,
    '',
    '## 基本参数',
    `- 平台地址（AIPM_URL）：${origin}`,
    `- 安装范围：${scopeDesc}`,
    `- 我的个人令牌：${tokenText}`,
    '',
    '## 请严格按以下步骤执行',
    ...steps,
  ].join('\n');
}

export function connect() {
  const origin = location.origin;
  const isHttps = origin.startsWith('https://');
  const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
  const launcher = String.raw`$env:USERPROFILE\.aipm-hub\launcher.py`;
  const caWin = String.raw`$env:USERPROFILE\.aipm-hub\ca.pem`;
  const installWin = [
    String.raw`New-Item -ItemType Directory -Force "$env:USERPROFILE\.aipm-hub" | Out-Null`,
    ...(isHttps ? [`# 若使用自签 CA，请先将管理员提供的 ca.pem 放到 "${caWin}" 并取消下一行注释`, `# $env:SSL_CERT_FILE = "${caWin}"`] : []),
    `$env:AIPM_URL = "${origin}"`,
    String.raw`Invoke-WebRequest "$env:AIPM_URL/client/launcher.py" -OutFile "$env:TEMP\aipm-launcher.py"`,
    String.raw`python "$env:TEMP\aipm-launcher.py" install`,
  ].join('\n');
  const installMac = [
    'mkdir -p ~/.aipm-hub',
    ...(isHttps ? ['# 若使用自签 CA，请先将管理员提供的 ca.pem 放到 ~/.aipm-hub/ca.pem 并在下方加上 SSL_CERT_FILE="$HOME/.aipm-hub/ca.pem"'] : []),
    `AIPM_URL="${origin}" python3 -c "import urllib.request,tempfile,subprocess,sys; p=tempfile.NamedTemporaryFile(suffix='.py',delete=False).name; urllib.request.urlretrieve('${origin}/client/launcher.py',p); sys.exit(subprocess.call([sys.executable,p,'install']))"`,
  ].join('\n');
  const cliLines = aipm => [
    `${aipm} tools`,
    `${aipm} tools get_task`,
    `${aipm} call get_task task=${exampleItem(12)} --pick "status,title"`,
    `${aipm} call submit_task --file deliver.json`,
  ].join('\n');
  // PowerShell 里直接用 python 调入口：经 aipm.cmd 会过一遍 cmd.exe，参数里的 & | ^ % 会被它解释。
  const cliWin = cliLines(String.raw`python "$env:USERPROFILE\.aipm-hub\launcher.py"`);
  const cliMac = cliLines('~/.aipm-hub/aipm');
  const settings = `--env AIPM_URL=${origin} --env AIPM_TOKEN_FILE="${tokenFile}"${isHttps ? ` --env SSL_CERT_FILE="${caWin}"` : ''} -- python "${launcher}" mcp`;
  const envObj = {
    AIPM_URL: origin,
    AIPM_HOME: 'C:/Users/你的用户名/.aipm-hub',
    AIPM_TOKEN_FILE: 'C:/Users/你的用户名/.aipm-hub/token',
    ...(isHttps ? {SSL_CERT_FILE: 'C:/Users/你的用户名/.aipm-hub/ca.pem'} : {}),
  };
  const json = JSON.stringify({
    mcpServers: {
      aipm: {
        command: 'python',
        args: ['C:/Users/你的用户名/.aipm-hub/launcher.py', 'mcp'],
        env: envObj,
      },
    },
  }, null, 2);
  const hook = host => `python "${launcher}" hook-config --host ${host}`;

  let scope = 'workspace';
  let host = 'auto';
  let customToken = '';
  const promptPre = h('pre', {class: 'code connect-prompt'});
  const promptToggle = h('button', {type: 'button', class: 'btn mini connect-prompt-toggle', 'aria-expanded': 'false'});
  const promptBox = h('div', {class: 'connect-prompt-box'}, promptPre, promptToggle);
  const labelPromptToggle = () => {
    const open = promptBox.classList.contains('open');
    promptToggle.textContent = open ? '收起' : `展开全部（共 ${promptPre.textContent.split('\n').length} 行）`;
    promptToggle.setAttribute('aria-expanded', String(open));
  };
  promptToggle.addEventListener('click', () => {
    promptBox.classList.toggle('open');
    labelPromptToggle();
  });
  const tokenInput = h('input', {
    type: 'password', autocomplete: 'off', spellcheck: false,
    placeholder: '可选：粘贴你的个人令牌（留空则保留占位符，安全可转发给同事）',
    oninput: () => {
      customToken = tokenInput.value;
      renderPrompt();
    },
  });
  const revealBtn = h('button', {
    class: 'btn mini', type: 'button',
    onclick: () => {
      const show = tokenInput.type === 'password';
      tokenInput.type = show ? 'text' : 'password';
      revealBtn.textContent = show ? '隐藏' : '显示';
    },
  }, '显示');

  const scopeBtns = [
    ['workspace', '仅当前工作区（推荐）'],
    ['global', '本机全局（所有项目）'],
  ].map(([value, label]) => {
    const btn = h('button', {
      type: 'button', class: value === scope ? 'on' : '',
      onclick: () => {
        scope = value;
        for (const [v, b] of scopeMap) b.classList.toggle('on', v === scope);
        renderPrompt();
      },
    }, label);
    return [value, btn];
  });
  const scopeMap = scopeBtns;

  const hostBtns = [
    ['auto', '自动识别'],
    ['claude-code', 'Claude Code'],
    ['codex', 'Codex'],
    ['antigravity', 'Antigravity'],
    ['cursor', 'Cursor'],
  ].map(([value, label]) => {
    const btn = h('button', {
      type: 'button', class: value === host ? 'on' : '',
      onclick: () => {
        host = value;
        for (const [v, b] of hostMap) b.classList.toggle('on', v === host);
        renderPrompt();
      },
    }, label);
    return [value, btn];
  });
  const hostMap = hostBtns;

  let currentPrompt = '';
  function renderPrompt() {
    currentPrompt = buildAgentInstallPrompt({origin, scope, host, tokenValue: customToken});
    promptPre.textContent = currentPrompt;
    labelPromptToggle();
  }
  renderPrompt();

  const step = (number, title, ...children) => h('section', {class: 'card'},
    h('div', {class: 'row'}, h('span', {class: 'stepno'}, number), h('h3', null, title)), children);

  const verifyPhrase = '用 aipm 的 platform_status 看看我连上的是谁，再用 find_tasks 看看派给我的活。';

  const node = h('div', {class: 'page narrow'},
    h('div', {class: 'head'},
      h('h1', {class: 'grow'}, '接入 Agent（MCP）'),
      h('a', {class: 'btn', href: '#/members'}, '去成员页签发令牌')),
    !isHttps && !loopback
      ? h('div', {class: 'banner warn'}, '当前地址不是 HTTPS 也不是本机地址，客户端不会连接。')
      : null,
    h('section', {class: 'card connect-hero'},
      h('div', {class: 'row'},
        h('span', {class: 'stepno'}, '1'),
        h('h3', {class: 'grow'}, '复制提示词，让你的 Agent 自动装到工作区（推荐）'),
        h('button', {
          class: 'btn primary', type: 'button',
          onclick: () => copy(currentPrompt, customToken.trim() ? 'Agent 安装提示词（含个人令牌）' : 'Agent 安装提示词'),
        }, '一键复制提示词')),
      h('div', {class: 'small muted'},
        '在你的项目工作区打开 Claude Code / Codex / Antigravity / Cursor，直接把下面提示词发给 Agent，它会自动保存令牌到本机、安装客户端并增量写入 MCP 配置（不覆盖其它 MCP，也不把令牌写进仓库）。'),
      h('div', {class: 'connect-controls'},
        h('div', {class: 'row'},
          h('span', {class: 'small muted'}, '生效范围'),
          h('div', {class: 'seg mini'}, scopeBtns.map(([, b]) => b))),
        h('div', {class: 'row'},
          h('span', {class: 'small muted'}, '目标 Agent'),
          h('div', {class: 'seg mini'}, hostBtns.map(([, b]) => b))),
        h('div', {class: 'row connect-token-row'},
          h('span', {class: 'small muted'}, '个人令牌'),
          h('span', {class: 'grow'}, tokenInput),
          revealBtn,
          h('a', {class: 'btn mini', href: '#/members'}, '签发令牌'))),
      promptBox),
    step(2, '新开一个 Agent 会话，发这句话验收',
      code(verifyPhrase, '验收口令', {wrap: true})),
    card(null, h('details', null,
      h('summary', {class: 'small muted'}, '手动安装步骤（不用 Agent 时展开）'),
      h('div', {class: 'stack'},
        h('div', {class: 'small muted'}, '步骤 A：先在「成员页 → 我的令牌」签发令牌并保存到 `~/.aipm-hub/token`。'),
        h('div', {class: 'small muted'}, '步骤 B：安装客户端（Windows PowerShell）'),
        code(installWin),
        h('div', {class: 'small muted'}, '步骤 B：安装客户端（macOS Terminal）'),
        code(installMac),
        h('div', {class: 'small muted'}, '步骤 C：登记到 Agent（Claude Code / Codex / JSON 配置）'),
        code(`claude mcp add --scope project aipm ${settings}`),
        code(`codex mcp add aipm ${settings}`),
        code(json, 'JSON 配置'),
        h('div', {class: 'small muted'}, '步骤 D（只有 Antigravity 要做）：把这段规则加进 `~/.gemini/GEMINI.md`，已有内容保留'),
        code(antigravityRule(), 'Antigravity 常驻规则', {wrap: true})))),
    card(null, h('details', null,
      h('summary', {class: 'small muted'}, '脚本和命令行'),
      h('div', {class: 'stack'},
        h('div', {class: 'small muted'}, '给人、脚本和钩子用，Agent 仍走 MCP。先重跑一次步骤 B 的安装。'),
        h('div', {class: 'small muted'}, 'Windows PowerShell'), code(cliWin),
        h('div', {class: 'small muted'}, 'macOS Terminal'), code(cliMac)))),
    card(null, h('details', null,
      h('summary', {class: 'small muted'}, '过程计数（可选）'),
      h('div', {class: 'stack'},
        h('div', {class: 'small muted'}, '只在本机数工具用了几次、错了几次，交付时附上。先跑一次客户端 install，再把命令打印出的配置并进它说的文件。'),
        h('div', {class: 'small muted'}, 'Claude Code'), code(hook('claude-code')),
        h('div', {class: 'small muted'}, 'Codex'), code(hook('codex')),
        h('div', {class: 'small muted'}, 'Antigravity'), code(hook('antigravity'))))),
    card(null, h('details', null,
      h('summary', {class: 'small muted'}, `Agent 能用的工具（${TOOLS.reduce((sum, [, tools]) => sum + tools.length, 0)}）`),
      h('div', {class: 'stack'},
        TOOLS.map(([group, tools]) => [
          h('div', {class: 'card-title'}, group),
          h('ul', {class: 'list'}, tools.map(([name, what]) =>
            h('li', null, h('span', {class: 'id toolname'}, name), h('span', {class: 'grow'}, what)))),
        ]),
        h('div', {class: 'small faint'}, HUMAN_ONLY)))));
  return {node, refresh: async () => {}};
}
