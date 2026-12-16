// 流程类的视图：版本的阶段条和工作流程、版本路线图、工作项时间线、管线和它的体检、生产进度表。

import {get, patch, path, post} from './api.js';
import {ask, fill, fullTime, h, panel, picker, since, toast} from './ui.js';
import {
  BEFORE_RELEASE, CRAFTS, PAUSED_VERSIONS, STAGES, act, card, chain, count, flags, flowGraph, hands, hooks, itemButton,
  kindTag, legend, lessonList, manages, page, personChip, pipelineField, reviewerOptions, session, skillOptions, stageTag,
  statusTag, stepLabel,
  stepNode, table, versionTag, waves,
} from './parts.js';

const two = number => String(number).padStart(2, '0');
const monthDay = iso => {
  const moment = new Date(iso);
  return `${two(moment.getMonth() + 1)}-${two(moment.getDate())}`;
};

// ---- 版本阶段与异常状态（阻塞、搁置、取消）

const PAUSE_META = {
  blocked: {
    label: '阻塞中', verb: '标记阻塞', short: '阻塞', resumeLabel: '解除阻塞', tone: 'bad',
    reasonLabel: '阻塞原因', placeholder: '写明卡在哪个外部依赖、严重缺陷或前置条件，以及解除条件',
    intro: '版本内工作项保持原状；阻塞期间暂停发布与新增范围，解除后可随时恢复。',
  },
  shelved: {
    label: '已搁置', verb: '搁置版本', short: '搁置', resumeLabel: '恢复推进', tone: 'warn',
    reasonLabel: '搁置原因', placeholder: '写明此次搁置的原因、背景或预计重新启动的条件',
    intro: '版本内工作项保持原状；搁置期间暂停发布与新增范围，后续可随时恢复。',
  },
  dropped: {
    label: '已取消', verb: '取消版本', short: '取消', resumeLabel: '重新打开', tone: 'hold',
    reasonLabel: '取消原因', placeholder: '写明本次版本或热更取消的原因（如已合入其他版本或方案废弃）',
    intro: '版本内工作项保持原状（可按需改排到其他版本）；取消后不可发布，必要时仍可重新打开。',
    danger: true,
  },
};

const RESUME_OPTIONS = STAGES.filter(([key]) => BEFORE_RELEASE.includes(key));

async function pauseVersion(version, target) {
  const meta = PAUSE_META[target];
  const saved = await ask({
    title: `${meta.verb} · ${version.label}`,
    intro: meta.intro,
    submitLabel: `确认设为「${meta.label}」`,
    danger: !!meta.danger,
    fields: [{
      name: 'reason', label: meta.reasonLabel, kind: 'area', rows: 4, required: true,
      placeholder: meta.placeholder,
    }],
    submit: values => patch(path('versions', version.id), {status: target, reason: values.reason}),
  });
  if (saved) {
    toast(`已设为「${meta.label}」`);
    hooks.changed();
  }
}

async function editPauseReason(version) {
  const meta = PAUSE_META[version.status] || PAUSE_META.shelved;
  const saved = await ask({
    title: `修改${meta.reasonLabel} · ${version.label}`,
    submitLabel: '保存原因',
    fields: [{
      name: 'reason', label: meta.reasonLabel, kind: 'area', rows: 4, required: true,
      value: version.status_reason || '', placeholder: meta.placeholder,
    }],
    submit: values => patch(path('versions', version.id), {reason: values.reason}),
  });
  if (saved) {
    toast('原因已更新');
    hooks.changed();
  }
}

async function resumeVersion(version) {
  const meta = PAUSE_META[version.status] || PAUSE_META.shelved;
  const fallback = version.previous_status && BEFORE_RELEASE.includes(version.previous_status)
    ? version.previous_status : 'planning';
  const saved = await ask({
    title: `${meta.resumeLabel} · ${version.label}`,
    intro: version.previous_status_label
      ? `暂停前处于「${version.previous_status_label}」，可恢复到原阶段或直接切到其他推进阶段。`
      : '选择恢复后进入的版本阶段。',
    submitLabel: meta.resumeLabel,
    fields: [
      {name: 'stage', label: '恢复到阶段', kind: 'select', value: fallback, options: RESUME_OPTIONS},
      {
        name: 'reason', label: '恢复说明（可选）', kind: 'area', rows: 3,
        placeholder: '可选：记录阻塞解除情况、恢复推进的原因或最新排期说明',
      },
    ],
    submit: values => patch(path('versions', version.id), {status: values.stage, reason: values.reason || ''}),
  });
  if (saved) {
    const targetLabel = (RESUME_OPTIONS.find(([key]) => key === saved.version.status) || ['', saved.version.status_label])[1];
    toast(`已恢复到「${targetLabel}」`);
    hooks.changed();
  }
}

// 当版本处于阻塞中、已搁置或已取消时，在顶部醒目展示状态、原因与操作入口。
export function versionStatusBanner(version) {
  if (!PAUSED_VERSIONS.includes(version.status)) return null;
  const meta = PAUSE_META[version.status];
  const boss = manages();
  const actions = boss ? h('div', {class: 'row hold-actions'},
    h('button', {class: 'btn mini primary', onclick: () => resumeVersion(version)}, meta.resumeLabel),
    h('button', {class: 'btn mini', onclick: () => editPauseReason(version)}, '修改原因'),
    version.status === 'blocked'
      ? h('button', {class: 'btn mini ghost', onclick: () => pauseVersion(version, 'shelved')}, '转搁置') : null,
    version.status !== 'dropped'
      ? h('button', {class: 'btn mini ghost', onclick: () => pauseVersion(version, 'dropped')}, '取消版本') : null) : null;
  return h('section', {class: `banner version-hold ${meta.tone}`},
    h('div', {class: 'hold-head'},
      h('div', {class: 'row grow'},
        stageTag(version),
        version.previous_status_label
          ? h('span', {class: 'small muted'}, `暂停前阶段：${version.previous_status_label}`) : null,
        version.status_by ? personChip(version.status_by) : null,
        version.status_at ? since(version.status_at) : null),
      actions),
    h('div', {class: 'hold-reason pre'}, version.status_reason || '（未填写原因）'),
    h('div', {class: 'small muted'}, '版本内工作项保持原状；暂停期间不可新增范围、勾选发布清单或标记发布。'));
}

// 六个阶段连成一条线，走到的阶段下面写进入的日期。管理者可以点前四个阶段来回调，右边是下一步与异常状态入口。
// 「已发布」只能从发布清单走，这样清单一定被记下来。
export function stageTrack(version, {toRelease} = {}) {
  const boss = manages();
  const paused = PAUSED_VERSIONS.includes(version.status);
  const anchor = paused ? (version.previous_status || 'planning') : version.status;
  const at = STAGES.findIndex(([key]) => key === anchor);
  const flow = version.flow || [];
  const move = (key, label) => act(() => patch(path('versions', version.id), {status: key}), `阶段改为「${label}」`);
  const steps = STAGES.map(([key, label], index) => {
    const state = index < at ? ' past' : index === at ? ' now' : '';
    const entered = index <= at && flow[index] && flow[index].at;
    // 还没走到冻结时，在它下面写预期封版的时刻；过了那一刻还没封版就标出来。
    const planned = key === 'frozen' && version.freezes_at ? fullTime(version.freezes_at) : '';
    const expected = planned && !entered;
    const late = expected && !paused && Date.parse(version.freezes_at) < Date.now();
    const inner = [
      h('span', {class: 'pin'}), h('span', {class: 'name'}, label),
      expected
        ? h('span', {class: 'when plan' + (late ? ' late' : ''),
          title: `预期封版 ${planned}` + (late ? '，已过期' : '')}, '预期 ' + planned.slice(5))
        : h('span', {class: 'when', title: planned ? `预期封版 ${planned}` : null}, entered ? monthDay(entered) : ''),
    ];
    const reachable = !paused && (at < 4 ? index < 4 : version.status === 'released' && key === 'reviewed');
    if (!boss || index === at || !reachable) return h('div', {class: 'track-step' + state}, inner);
    return h('button', {class: 'track-step' + state, title: `改到「${label}」`, onclick: () => move(key, label)}, inner);
  });
  let next = null;
  if (!paused && boss && at < 3) {
    const [key, label] = STAGES[at + 1];
    next = h('button', {class: 'btn', onclick: () => move(key, label)}, `进入「${label}」`);
  } else if (!paused && boss && at === 3 && toRelease) {
    next = h('button', {class: 'btn', onclick: toRelease}, '去发布');
  } else if (!paused && boss && at === 4) {
    next = h('button', {class: 'btn', onclick: () => move('reviewed', '已复盘')}, '标记已复盘');
  }
  const holds = !paused && boss && BEFORE_RELEASE.includes(version.status)
    ? h('div', {class: 'track-holds'},
      h('span', {class: 'small faint'}, '遇到状况'),
      ['blocked', 'shelved', 'dropped'].map(key => h('button', {
        class: `btn mini hold-${PAUSE_META[key].tone}`,
        title: `设为「${PAUSE_META[key].label}」并填写原因`,
        onclick: () => pauseVersion(version, key),
      }, PAUSE_META[key].short)))
    : null;
  const actions = next || holds ? h('div', {class: 'track-actions'}, next, holds) : null;
  return h('div', {class: paused ? 'track-wrap paused' : 'track-wrap'}, h('div', {class: 'track'}, steps), actions);
}

// ---- 版本里的工作流程

// 每个上级工作项一行，后面是它的子项按先后排成的一串。
export function flowTab(data) {
  const shown = data.items.filter(item => item.status !== 'shelved' && item.status !== 'dropped');
  if (!shown.length) return h('div', {class: 'empty'}, '暂无');
  const ids = new Set(shown.map(item => item.id));
  const under = item => (item.parent_id && ids.has(item.parent_id) ? item.parent_id : null);
  const kids = new Map();
  for (const item of shown) {
    const parent = under(item);
    if (parent) kids.set(parent, [...(kids.get(parent) || []), item]);
  }
  return [
    h('div', {class: 'lanes'}, shown.filter(item => !under(item)).map(item => {
      const steps = kids.get(item.id) || [];
      const finished = steps.filter(step => step.status === 'done' || step.status === 'live').length;
      return h('div', {class: 'flowrow'},
        h('div', {class: 'flowhead'},
          h('div', {class: 'row'}, h('span', {class: 'id'}, item.id), statusTag(item), flags(item)),
          h('div', {class: 'title'}, itemButton(item)),
          item.assignee || item.claim ? h('div', {class: 'row'}, hands(item)) : null),
        steps.length ? chain(steps, item.title) : h('div'),
        // 按管线分步的，做完几步已经写在状态后面了。
        steps.length && !item.steps ? h('span', {class: 'small muted num'}, `${finished}/${steps.length}`) : null);
    })),
    legend(),
  ];
}

// ---- 时间轴：版本路线图和工作项时间线共用

const DAY = 86400000;
const moment = value => (value ? new Date(value.length === 10 ? value + 'T00:00:00' : value).getTime() : null);
const dayOf = time => monthDay(new Date(time).toISOString());

const WEEKDAYS = ['日', '一', '二', '三', '四', '五', '六'];
const startOfDay = time => new Date(time).setHours(0, 0, 0, 0);
// 两个时刻隔了几个日历日，不看钟点。
const daysApart = (from, to) => Math.round((startOfDay(to) - startOfDay(from)) / DAY);

// 一段时间上的刻度：三周以内一天一格，四个月以内一周一格（周一），再长一月一格。字太挤时隔几格写一个。
// 一天一格时日期下面写星期；一个半月以内的周末铺一层浅底。「今天」单占最下面一行，不和日期抢地方。
function scale(from, to) {
  const days = (to - from) / DAY;
  const daily = days <= 21;
  const ticks = [];
  const cursor = new Date(from);
  cursor.setHours(0, 0, 0, 0);
  const label = () => (days > 120 ? `${cursor.getMonth() + 1} 月` : `${cursor.getMonth() + 1}-${two(cursor.getDate())}`);
  const step = () => {
    if (days > 120) cursor.setMonth(cursor.getMonth() + 1, 1);
    else if (!daily) cursor.setDate(cursor.getDate() + ((8 - cursor.getDay()) % 7 || 7));
    else cursor.setDate(cursor.getDate() + 1);
  };
  for (step(); cursor.getTime() < to; step()) ticks.push([cursor.getTime(), label(), cursor.getDay()]);
  const every = Math.ceil(ticks.length / (daily ? 14 : 9));
  const today = Date.now();
  const at = time => (time - from) / (to - from) * 100;
  // 周六起两天一块；这段时间从周日开始的，那个周日单独一块。
  const weekends = [];
  if (days <= 45) {
    const day = new Date(from);
    day.setHours(0, 0, 0, 0);
    for (let first = true; day.getTime() < to; day.setDate(day.getDate() + 1), first = false) {
      if (day.getDay() === 6) weekends.push([day.getTime(), 2]);
      else if (day.getDay() === 0 && first) weekends.push([day.getTime(), 1]);
    }
  }
  const shade = () => weekends.map(([time, span]) =>
    h('i', {class: 'weekend', style: `left:${at(time)}%;width:${at(time + span * DAY) - at(time)}%`}));
  const thisMorning = startOfDay(today);
  return {
    at,
    lines: () => [
      shade(),
      ticks.map(([time]) => h('i', {class: 'tick', style: `left:${at(time)}%`})),
      h('i', {class: 'today', style: `left:${at(today)}%`}),
    ],
    // corner 是左上角那一格里写的话。
    axis: (corner = null) => h('div', {class: `road-row axis${daily ? ' daily' : ''}`}, h('span', {class: 'road-corner'}, corner),
      // --slot 是相邻两个日期之间占这一行的百分之几：样式按它算出实际有多宽，挤的时候隔一个藏一个（minor）。
      h('div', {class: 'road-lane', style: `--slot:${ticks.length > every ? at(ticks[every][0]) - at(ticks[0][0]) : 100}`},
        shade(),
        ticks.filter((tick, index) => index % every === 0).map(([time, text, weekday], index) => h('span', {
          class: `tick-label${index % 2 ? ' minor' : ''}${daily && time === thisMorning ? ' is-today' : ''}`
            + (daily && (weekday === 0 || weekday === 6) ? ' off' : ''),
          style: `left:${at(time)}%`,
        }, text, daily ? h('small', null, '周' + WEEKDAYS[weekday]) : null)),
        h('i', {class: 'today', style: `left:${at(today)}%`}),
        h('span', {class: 'tick-label now', style: `left:${at(today)}%`}, '今天'))),
  };
}

// ---- 版本路线图

// 每个版本一条横杠：从开始日期（没填就从建立那天）到计划日期或实际发布那天，里面是完成进度。
export function roadmap(list) {
  if (!list.length) return h('div', {class: 'empty'}, '暂无');
  const today = Date.now();
  const rows = list.map(version => {
    const start = moment(version.starts_on) || moment(version.created_at);
    // 计划日期当天还算在内。
    const end = moment(version.released_at) || (version.planned_on ? moment(version.planned_on) + DAY : null);
    return {version, start, end: end && end > start ? end : null, day: version.released_at || version.planned_on};
  });
  const from = Math.min(today, ...rows.map(row => row.start)) - 3 * DAY;
  const to = Math.max(today, ...rows.map(row => row.end || row.start)) + 7 * DAY;
  const time = scale(from, to);
  return h('div', {class: 'roadmap'},
    time.axis(),
    rows.map(({version, start, end, day}) => {
      const progress = version.progress;
      const done = progress.total ? Math.round(progress.finished / progress.total * 100) : 0;
      const until = end || Math.max(today, start + DAY);
      const pausedClass = PAUSED_VERSIONS.includes(version.status) ? ` paused s-${version.status}` : '';
      const freeze = moment(version.freezes_at);
      const tip = [
        `${dayOf(start)} → ${end ? monthDay(day) : '未定'}　${progress.finished} / ${progress.total} 完成`,
        version.freezes_at ? `预期封版 ${fullTime(version.freezes_at)}` : '',
        version.status_reason ? `${version.status_label}：${version.status_reason}` : '',
      ].filter(Boolean).join('\n');
      return h('a', {class: 'road-row', href: '#/versions/' + encodeURIComponent(version.id)},
        h('div', {class: 'road-name'},
          h('div', {class: 'row'}, kindTag(version), stageTag(version),
            version.start_due ? h('span', {class: 'tag warn', title: `开始日期 ${version.starts_on}`}, '该开工') : null),
          h('span', {class: 'title'}, version.label)),
        h('div', {class: 'road-lane'}, time.lines(),
          h('div', {
            class: `road-bar ${version.kind}${end ? '' : ' open'}${pausedClass}`,
            style: `left:${time.at(start)}%;width:${Math.max(1.5, time.at(until) - time.at(start))}%`,
            title: tip,
          }, h('i', {style: `width:${done}%`})),
          freeze ? h('i', {class: 'road-freeze', style: `left:${time.at(freeze)}%`, title: `预期封版 ${fullTime(version.freezes_at)}`}) : null,
          end ? h('span', {class: 'road-date', style: `left:${time.at(end)}%`}, monthDay(day)) : null));
    }));
}

// ---- 工作项时间线

let undatedOpen = false; // 没排期的那几项展开着没有：页面定时重画时保持原样。

const SCHEDULE_LEGEND = [
  ['plan', '计划中，还没开工'], ['plan late', '该开工了还没开工'], ['item s-todo', '开过工，现在待认领'],
  ['item s-doing', '进行中'], ['item s-reviewing', '待审核'], ['item s-done', '已完成'], ['item s-live', '已上线'],
  ['rest', '到版本计划日还剩的时间'], ['over', '超出版本计划日'],
];

// 每个工作项一条横杠。还没开工的，从开始日期画到所在版本的计划日期，虚线；开工了的，从实际开工那一刻画到完成，
// 没完成就画到现在，后面用虚线接到版本的计划日期，过了计划日期的那一段画成红色斜纹。排了开始日期而实际开工不在那天的，
// 在开始日期处留一道记号。横杠下面用一行字写明起止和还剩几天。
// plans 是各版本的计划日期。没排开始日期、也没开工的画不出来，收在下面的折叠列表里。
export function schedule(items, plans = {}) {
  const today = Date.now();
  const rows = [];
  const undated = [];
  for (const item of items) {
    if (item.status === 'shelved' || item.status === 'dropped') continue;
    const planned = moment(item.starts_on);
    const began = moment(item.started_at);
    const start = began || planned;
    if (!start) {
      undated.push(item);
      continue;
    }
    const plan = item.version && plans[item.version.id];
    const due = plan ? moment(plan) + DAY : null;
    const finished = moment(item.finished_at);
    const end = finished || (began ? Math.max(today, began) : due && due > start ? due : start + DAY);
    rows.push({item, start, end, planned, began, finished, due});
  }
  const number = item => Number(item.id.split('-')[1]) || 0;
  rows.sort((left, right) => left.start - right.start || number(left.item) - number(right.item));
  const note = undated.length ? h('details', {
    class: 'road-undated', open: undatedOpen,
    ontoggle: event => { undatedOpen = event.currentTarget.open; },
  },
    h('summary', null, `另有 ${undated.length} 项没排开始日期，也还没开工`),
    h('div', {class: 'undated-list'}, undated.map(item => h('div', {class: 'undated-row'},
      h('span', {class: 'id'}, item.id),
      h('span', {class: 'title'}, itemButton(item)),
      h('div', {class: 'row nowrap'}, statusTag(item), personChip(item.assignee), versionTag(item.version), flags(item)))))) : null;
  if (!rows.length) return [h('div', {class: 'empty'}, '暂无'), note];
  const first = Math.min(today, ...rows.map(row => Math.min(row.start, row.planned || row.start)));
  const last = Math.max(today, ...rows.map(row => Math.max(row.end, row.due || row.end)));
  const pad = Math.max(DAY, (last - first) * 0.04);
  const time = scale(first - pad, last + pad);
  const width = (from, to) => Math.max(0.6, time.at(to) - time.at(from));
  const used = new Set();
  const body = rows.map(({item, start, end, planned, began, finished, due}) => {
    const waiting = !began; // 还没人开工：画的是计划。
    const open = !finished;
    const dueDay = due ? due - DAY : null;
    const over = open && due && today > due ? daysApart(dueDay, today) : 0; // 过了版本计划日几天
    const left = open && due && !over ? daysApart(today, dueDay) : null;
    const look = waiting ? `plan${item.start_due ? ' late' : ''}` : `item s-${item.status}`;
    used.add(look);
    // 横杠下面那行字：什么时候开的工、做了几天，离版本计划日还有几天。
    const words = [];
    if (finished) {
      const took = daysApart(start, finished);
      words.push(...(took ? [`${dayOf(start)} → ${dayOf(finished)}`, `用时 ${took} 天`] : [`${dayOf(start)} 当天完成`]));
    } else if (waiting) {
      words.push(`计划 ${dayOf(start)} 开工`);
      if (item.start_due) {
        const late = daysApart(start, today);
        words.push(h('b', {class: 'cap-warn'}, late ? `已晚 ${late} 天` : '今天该开工'));
      }
    } else {
      const spent = daysApart(began, today);
      words.push(spent ? `${dayOf(began)} 开工` : '今天开工');
      if (spent) words.push(`已 ${spent} 天`);
    }
    if (over) words.push(h('b', {class: 'cap-bad'}, `超出版本计划日 ${dayOf(dueDay)} 已 ${over} 天`));
    else if (left === 0) words.push(h('b', {class: 'cap-warn'}, '今天是版本计划日'));
    else if (left) words.push(`离版本计划日 ${dayOf(dueDay)} 还有 ${left} 天`);
    const caption = words.flatMap((word, index) => (index ? [' · ', word] : [word]));
    const tip = words.map(word => (typeof word === 'string' ? word : word.textContent)).join(' · ');
    // 做到现在还没完的，后面到版本计划日期的这一段是还剩的时间。
    const rest = began && open && due && due > today;
    if (rest) used.add('rest');
    if (over) used.add('over');
    const from = time.at(start);
    const to = time.at(rest ? due : end);
    // 字跟着横杠走：从横杠左端往右写，右边地方不够就改成贴着右端往左写；哪边都写不下时截短，完整的在悬停里。
    const anchor = 100 - from >= to
      ? `left:max(6px, ${from}%);max-width:calc(${100 - from}% - 8px)`
      : `right:max(6px, ${100 - to}%);max-width:calc(${to}% - 8px)`;
    return h('div', {class: 'road-row slim'},
      h('div', {class: 'road-name'},
        h('div', {class: 'row nowrap'}, h('span', {class: 'id'}, item.id),
          h('span', {class: 'title', title: item.title}, itemButton(item))),
        h('div', {class: 'row'}, statusTag(item), personChip(item.assignee), flags(item))),
      h('div', {class: 'road-lane'}, time.lines(),
        rest ? h('div', {class: 'road-bar rest', style: `left:${time.at(today)}%;width:${width(today, due)}%`}) : null,
        h('div', {class: `road-bar ${look}`, title: tip, style: `left:${from}%;width:${width(start, end)}%`}),
        // 开了工的，过了计划日之后的那一段盖成红色；没开工的整条本来就是计划，只在计划日上留记号。
        over && began
          ? h('div', {
            class: 'road-bar over', title: tip,
            style: `left:${time.at(Math.max(due, start))}%;width:${width(Math.max(due, start), end)}%`,
          })
          : null,
        due && open
          ? h('i', {class: `road-due${over ? ' over' : ''}`, style: `left:${time.at(due)}%`, title: `版本计划日 ${dayOf(dueDay)}`})
          : null,
        planned && began && Math.abs(planned - began) > DAY
          ? h('i', {class: 'road-mark', style: `left:${time.at(planned)}%`, title: `开始日期 ${item.starts_on}`})
          : null,
        h('span', {class: 'road-cap', style: anchor, title: tip}, caption)));
  });
  return [
    h('div', {class: 'roadmap work'},
      time.axis(h('span', {class: 'small faint'}, `${rows.length} 项，按开工先后`)),
      body),
    h('div', {class: 'legend road-legend'},
      SCHEDULE_LEGEND.filter(([look]) => used.has(look))
        .map(([look, text]) => h('span', null, h('i', {class: 'swatch ' + look}), text)),
      rows.some(row => row.due && !row.finished) ? h('span', null, h('i', {class: 'swatch due'}), '版本计划日') : null,
      h('span', null, h('i', {class: 'swatch now'}), '今天')),
    note,
  ];
}

// ---- 管线

const memberName = id => (session.members.find(member => member.id === id) || {name: id}).name;
const describeStep = step => [
  step.goal ? '目标：' + step.goal : '', step.deliverables ? '产出：' + step.deliverables : '',
  step.acceptance ? '验收：' + step.acceptance : '', step.checks.length ? '检查项：' + step.checks.join('；') : '',
  step.skills.length ? '技能：' + step.skills.join('、') : '',
  (step.reviewers || []).length ? '审核员：' + step.reviewers.map(memberName).join('、') : '',
].filter(Boolean).join('\n');

// 步骤默认等上一步。这里只把不一样的写出来。
function waits(step) {
  const usual = step.number > 1 ? [step.number - 1] : [];
  const after = step.after || usual;
  if (after.length === usual.length && after.every((value, index) => value === usual[index])) return '';
  return after.length ? after.join(' ') : '-';
}

// 管线的步骤画成流程图：一列一波，同一列的可以同时做，连线是谁等谁。没写等谁的按「等上一步」算。
const stepAfter = step => step.after || (step.number > 1 ? [step.number - 1] : []);
const stepEntries = steps => steps.map(step => ({
  key: String(step.number), after: stepAfter(step).map(String),
  node: h('div', {class: 'node tpl', tabIndex: 0, title: describeStep(step)},
    h('span', {class: 'node-name'}, `${step.number} ${step.name || '（还没起名）'}`),
    h('span', {class: 'node-who'}, step.kind || ' ')),
}));
const templateGraph = steps => flowGraph(stepEntries(steps), {captions: true});
// 一条管线最多有几步能同时做；全是一步接一步的就是 1。
const widest = steps => Math.max(1, ...waves(stepEntries(steps)).map(column => column.length));

// 新建或修改管线。步骤一行一个，细节收在里面。
export async function editPipeline(existing) {
  let catalog;
  try {
    catalog = skillOptions(await get('/skills'));
  } catch (failure) {
    toast(failure.message, true);
    return undefined;
  }
  return new Promise(resolve => {
    let outcome;
    const crafts = h('datalist', {id: 'pipeline-crafts'}, CRAFTS.map(entry => h('option', {value: entry})));
    const name = h('input', {type: 'text', value: existing ? existing.name : '', required: true, placeholder: '功能研发管线', autocomplete: 'off'});
    const kind = h('input', {type: 'text', value: existing ? existing.kind : '', placeholder: '研发', autocomplete: 'off'});
    const description = h('textarea', {rows: 2, value: existing ? existing.description : ''});
    const isDefault = h('input', {type: 'checkbox', checked: !!(existing && existing.is_default)});
    const note = h('input', {type: 'text', maxLength: 500, autocomplete: 'off'});
    const list = h('div', {class: 'stack'});
    const error = h('span', {class: 'error'});
    // 边改边看：步骤排成的流程图，哪几步能同时做、在哪汇合，改一下「等」就跟着变。
    const preview = h('div', {class: 'flow-preview'});
    let rows = [];

    const field = (label, control, hint) =>
      h('label', {class: 'field'}, h('span', null, label, hint ? h('span', {class: 'hint'}, '　' + hint) : null), control);
    const words = value => value.split(/[\s,，、;；]+/).filter(Boolean);
    const drawPreview = () => {
      const steps = rows.map((row, index) => {
        const typed = row.after.value.trim();
        const step = {number: index + 1, name: row.name.value.trim(), kind: row.kind.value.trim(), checks: [], skills: []};
        // 填错的序号（不是它前面的步骤）这里先不画，保存时平台会说哪里不对。
        if (typed === '-') step.after = [];
        else if (typed) step.after = words(typed).map(Number).filter(number => Number.isInteger(number) && number >= 1 && number <= index);
        return step;
      });
      const most = widest(steps);
      fill(preview,
        h('div', {class: 'row small muted'},
          h('span', {class: 'grow'}, '流程预览'),
          h('span', null, most > 1 ? `最多 ${most} 步同时做` : '现在是一步接一步，没有能同时做的')),
        templateGraph(steps));
    };
    const redraw = () => {
      rows.forEach((row, index) => {
        row.number.textContent = index + 1;
        row.after.disabled = !index; // 第一步前面没有步骤可等。
        row.after.placeholder = index ? '上一步' : '';
        row.beside.disabled = !index;
        if (!index) row.after.value = '';
      });
      list.replaceChildren(...rows.map(row => row.node));
      drawPreview();
    };
    list.addEventListener('input', drawPreview);
    // 调顺序、删步骤时，填了序号的「要等的步骤」跟着那一步走；没填的照旧等上一步。
    const rearrange = change => {
      const waited = new Map(rows.map((row, index) => {
        const typed = row.after.value.trim();
        const numbers = typed && typed !== '-' ? words(typed).map(Number) : [];
        return [row, numbers.filter(number => Number.isInteger(number) && number >= 1 && number <= index)
          .map(number => rows[number - 1])];
      }));
      change();
      let lost = false;
      rows.forEach((row, index) => {
        const before = waited.get(row);
        if (!before.length) return;
        const kept = before.map(other => rows.indexOf(other)).filter(at => at >= 0 && at < index)
          .map(at => at + 1).sort((left, right) => left - right);
        if (!kept.length) lost = true;
        row.after.value = kept.join(' ');
      });
      if (lost) toast('有步骤要等的那一步不在它前面了，改回等上一步');
      redraw();
    };
    const addStep = (step = {}) => {
      const text = (value, rows_ = 2) => h('textarea', {rows: rows_, value: value || ''});
      const row = {
        number: h('span', {class: 'stepno'}),
        name: h('input', {type: 'text', value: step.name || '', placeholder: '步骤名', required: true, autocomplete: 'off'}),
        kind: h('input', {type: 'text', value: step.kind || '', placeholder: '工种', list: 'pipeline-crafts', autocomplete: 'off'}),
        goal: text(step.goal), deliverables: text(step.deliverables), acceptance: text(step.acceptance),
        checks: text((step.checks || []).join('\n')),
        skills: picker({title: '技能库', options: catalog, value: step.skills || []}),
        reviewers: picker({title: '选审核员', options: reviewerOptions(step.reviewers || []), value: step.reviewers || []}),
        hadReviewers: (step.reviewers || []).length > 0,
        after: h('input', {type: 'text', value: step.number ? waits(step) : '', placeholder: '上一步', autocomplete: 'off'}),
      };
      // 「并行」：和上一步同时做，也就是上一步等谁，这一步也等谁。再点一次改回等上一步。
      row.beside = h('button', {
        class: 'btn mini ghost', title: '和上一步同时做：上一步等谁，这一步也等谁。再点一次改回等上一步',
        onclick: () => {
          const at = rows.indexOf(row);
          if (at < 1) return;
          const same = rows[at - 1].after.value.trim() || (at === 1 ? '-' : String(at - 1));
          row.after.value = row.after.value.trim() === same ? '' : same;
          drawPreview();
        },
      }, '并行');
      const move = by => () => {
        const from = rows.indexOf(row);
        const to = from + by;
        if (to < 0 || to >= rows.length) return;
        rearrange(() => rows.splice(to, 0, rows.splice(from, 1)[0]));
      };
      row.node = h('div', {class: 'steprow'},
        h('div', {class: 'row'},
          row.number, h('span', {class: 'grow'}, row.name), h('span', {class: 'craft'}, row.kind),
          h('label', {class: 'waits', title: '要等哪几步做完：填序号，可以填好几个；- 表示不用等，一开始就能做'}, '等', row.after),
          row.beside,
          h('button', {class: 'btn mini ghost', title: '上移', onclick: move(-1)}, '↑'),
          h('button', {class: 'btn mini ghost', title: '下移', onclick: move(1)}, '↓'),
          h('button', {class: 'btn mini ghost', title: '删掉这一步', onclick: () => rearrange(() => {
            rows = rows.filter(other => other !== row);
          })}, '×')),
        h('details', null, h('summary', {class: 'small muted'}, '细节'),
          h('div', {class: 'stack'},
            field('目标', row.goal),
            h('div', {class: 'two'}, field('产出', row.deliverables), field('验收标准', row.acceptance)),
            h('div', {class: 'two'}, field('检查项', row.checks, '每行一条'),
              // 技能库是空的、这一步也没填过技能时，没有可选的，不摆这一栏。
              catalog.length || (step.skills || []).length
                ? h('div', {class: 'field'}, h('span', null, '技能'), row.skills.node)
                : null),
            h('div', {class: 'field'},
              h('span', null, '审核员', h('span', {class: 'hint'}, '　这一步交付后由谁审：可多选，任意一位通过即可；不选则任何管理者都能审')),
              row.reviewers.node))));
      rows.push(row);
      redraw();
    };
    const read = () => rows.map(row => {
      const after = row.after.value.trim();
      const step = {
        name: row.name.value, kind: row.kind.value, goal: row.goal.value, deliverables: row.deliverables.value,
        acceptance: row.acceptance.value, skills: row.skills.read(),
        checks: row.checks.value.split('\n').map(line => line.trim()).filter(Boolean),
      };
      // 没选过审核员的步骤不带这一项：还没升级的平台不认识它，带上会整条管线存不了。
      const reviewers = row.reviewers.read();
      if (reviewers.length || row.hadReviewers) step.reviewers = reviewers;
      if (after === '-') step.after = [];
      else if (after) step.after = words(after).map(Number);
      return step;
    });

    for (const step of existing ? existing.steps : [{}]) addStep(step);
    const save = h('button', {type: 'submit', class: 'btn primary'}, existing ? '保存' : '创建');
    const title = existing ? `编辑 ${existing.name}` : '新建管线';
    const dialog = h('dialog', {class: 'wide', 'aria-label': title, onclose: () => {
      dialog.remove();
      resolve(outcome);
    }});
    dialog.append(h('form', {onsubmit: async event => {
      event.preventDefault();
      const body = {name: name.value, kind: kind.value, description: description.value, steps: read()};
      if (!existing) {
        if (isDefault.checked) body.is_default = true;
      } else if (existing.active && isDefault.checked !== !!existing.is_default) {
        body.is_default = isDefault.checked;
      }
      if (existing && note.value.trim()) body.note = note.value.trim();
      save.disabled = true;
      error.textContent = '';
      try {
        outcome = existing ? await patch(path('pipelines', existing.id), body) : await post('/pipelines', body);
        dialog.close();
      } catch (failure) {
        error.textContent = failure.message || '没有成功';
      } finally {
        save.disabled = false;
      }
    }},
      h('h2', null, title),
      crafts,
      h('div', {class: 'two'}, field('名称', name), field('类别', kind)),
      field('说明', description),
      (!existing || existing.active)
        ? h('label', {class: 'check'}, isDefault, '设为默认管线（排在列表首位，没有更对口的专职管线时优先选用）')
        : null,
      preview,
      h('div', {class: 'field'},
        h('span', null, '步骤', h('span', {class: 'hint'}, '　默认一步等上一步；能同时做的点「并行」，或在「等」里填要等的步骤序号')),
        list),
      h('div', {class: 'row'}, h('button', {class: 'btn', onclick: () => addStep()}, '添加步骤')),
      existing ? field('改动说明', note) : null,
      h('div', {class: 'foot'}, error, h('button', {class: 'btn', onclick: () => dialog.close()}, '取消'), save)));
    document.body.append(dialog);
    dialog.showModal();
  });
}

// 给一个已有的工作项套用管线：选管线，给各步指定人。
export async function applyPipeline(item) {
  let list;
  try {
    list = await get('/pipelines');
  } catch (error) {
    toast(error.message, true);
    return undefined;
  }
  if (!list.length) {
    toast('还没有管线', true);
    return undefined;
  }
  return ask({
    title: `${item.id} 套用管线`, submitLabel: '生成子项',
    intro: manages() ? '' : '派给别人的步骤需管理者确认。',
    fields: [{name: 'flow', ...pipelineField(list, {optional: false})}],
    submit: values => post(path('items', item.id, 'pipeline'), values.flow),
  });
}

// ---- 管线体检

// 看多久以内建的工作项、哪几步展开着、每条管线只看按哪一版生成的。页面重画和离开再回来都照这个来。
const healthView = {days: 90, open: new Set(), revision: new Map()};
const RANGES = [[30, '近 30 天'], [90, '近 90 天'], [0, '全部']];

// 一段时间，说到够用的精度：分钟、小时、天。
const rounded = value => String(value >= 10 ? Math.round(value) : Math.round(value * 10) / 10);
function span(seconds) {
  if (seconds == null) return '—';
  const minutes = Math.round(seconds / 60);
  if (minutes < 1) return '不到 1 分钟';
  if (minutes < 60) return `${minutes} 分钟`;
  return minutes < 1440 ? `${rounded(minutes / 60)} 小时` : `${rounded(minutes / 1440)} 天`;
}

const PHASES = [['wait', '等认领', 'wait_seconds'], ['work', '制作', 'work_seconds'], ['review', '等审核', 'review_seconds']];

// 一个技能和读过它的工作项数。这一步列了却没人读的画成虚线。
const skillUse = skill => h('span', {
  class: `chip ${skill.reads ? 'platform' : 'none'}`,
  title: skill.reads ? `${skill.reads} 项工作读过` : '还没有人读过',
}, skill.name, h('span', {class: 'num'}, skill.reads));

// 每一步一行：横杠是这一步通常花的时间，三段分别是等认领、制作、等审核。点开看细节和经验。
function healthCard(health) {
  const boss = manages();
  const steps = health.steps;
  const sum = step => PHASES.reduce((total, [, , key]) => total + (step[key] || 0), 0);
  const longest = Math.max(1, ...steps.map(sum));
  const figure = (value, style = '') => h('span', {class: `num${value ? ' ' + style : ' faint'}`}, value);
  const row = step => {
    const key = `${health.pipeline.id}\n${step.name}`;
    const measured = PHASES.some(([, , field]) => step[field] != null);
    const spelled = PHASES.map(([, label, field]) => `${label} ${span(step[field])}`).join(' · ');
    const {adopted: kept, open: waiting} = step.lesson_counts;
    const claims = step.claims.agent + step.claims.manual;
    const facts = [
      measured ? ['用时', spelled] : null,
      claims ? ['认领', h('div', {class: 'row'},
        `Agent ${step.claims.agent} 次 · 手工 ${step.claims.manual} 次`,
        step.agents.map(agent => h('span', {class: 'chip agent'}, agent.name, h('span', {class: 'num'}, agent.claims))))] : null,
      // 这一步列的技能，和没列却被读过的：前者没人读、后者常被读，都说明步骤里列的技能该改了。
      ...[['技能', true], ['另读了', false]].map(([name, listed]) => {
        const skills = step.skills.filter(skill => skill.listed === listed);
        return skills.length ? [name, h('div', {class: 'row'}, skills.map(skillUse))] : null;
      }),
      step.blockers.length ? ['卡在', h('ul', {class: 'list'}, step.blockers.map(blocker => h('li', null,
        h('span', {class: 'grow pre'}, blocker.text),
        itemButton({id: blocker.item}, blocker.item), since(blocker.at))))] : null,
    ].filter(Boolean);
    return h('details', {
      class: 'hstep', open: healthView.open.has(key),
      ontoggle: event => healthView.open[event.currentTarget.open ? 'add' : 'delete'](key),
    },
      h('summary', null,
        h('span', {class: 'row hname'},
          h('span', {class: step.number ? 'stepno' : 'stepno gone', title: step.number ? null : '现在的管线里没有这一步了'},
            step.number || '–'),
          h('span', {class: 'title grow'}, step.name)),
        h('span', {class: 'row'},
          h('span', {class: 'hbar grow', title: measured ? spelled : null},
            PHASES.map(([style, , field]) => h('i', {class: style, style: `width:${(step[field] || 0) / longest * 100}%`}))),
          h('span', {class: 'small num htime'}, measured ? span(sum(step)) : '—')),
        figure(step.finished), figure(step.active), figure(step.returned, 'warn'), figure(step.blocked, 'bad'),
        h('span', {class: 'row'},
          figure(kept),
          waiting ? h('span', {class: boss ? 'tag warn' : 'tag'}, `${waiting} 待处理`) : null)),
      h('div', {class: 'hbody'},
        facts.length
          ? h('dl', {class: 'facts'}, facts.map(([name, value]) => [h('dt', null, name), h('dd', null, value)]))
          : null,
        step.lessons.length ? lessonList(step.lessons) : null,
        facts.length || step.lessons.length ? null : h('div', {class: 'empty'}, '暂无')));
  };
  const {finished, in_flight: inFlight} = health.items;
  // 管线改过以后，可以只看按某一版生成的工作项，比较改动前后。早先没记下版本的那些选不了。
  const groups = health.revisions || [];
  const chosen = healthView.revision.get(health.pipeline.id) ?? null;
  const offered = groups.filter(group => group.revision != null);
  if (chosen != null && !offered.some(group => group.revision === chosen)) offered.unshift({revision: chosen, items: 0});
  const unknown = groups.find(group => group.revision == null);
  const versions = groups.length > 1 || chosen != null ? h('select', {
    'aria-label': '版本',
    onchange: event => {
      if (event.currentTarget.value) healthView.revision.set(health.pipeline.id, Number(event.currentTarget.value));
      else healthView.revision.delete(health.pipeline.id);
      hooks.changed();
    },
  },
    h('option', {value: ''}, '全部版本'),
    offered.map(group => h('option', {value: String(group.revision), selected: group.revision === chosen},
      `第 ${group.revision} 版 · ${group.items} 项`)),
    unknown ? h('option', {disabled: true}, `没记版本 · ${unknown.items} 项`) : null) : null;
  return card(
    [h('span', {class: 'grow'}, '体检'),
      versions,
      h('div', {class: 'seg mini'}, RANGES.map(([days, label]) => h('button', {
        class: days === healthView.days ? 'on' : '',
        onclick: () => {
          healthView.days = days;
          hooks.changed();
        },
      }, label)))],
    h('div', {class: 'meta'},
      h('span', null, `做完 ${finished} 项`), h('span', null, `在做 ${inFlight} 项`),
      health.lead_seconds == null ? null
        : h('span', {title: '从建单到最后一步通过，取中间那一项'}, `一项通常 ${span(health.lead_seconds)}`)),
    h('div', {class: 'health-wrap'}, h('div', {class: 'health'},
      h('div', {class: 'hhead'},
        h('span', null, '步骤'),
        h('span', {title: '做完的工作项里取中间那一项。按实际经过的时间算，夜里和周末也算在内'}, '通常用时'),
        h('span', null, '做完'), h('span', null, '在做'), h('span', null, '退回'), h('span', null, '阻塞'),
        h('span', null, '经验')),
      steps.map(row))),
    h('div', {class: 'legend'}, PHASES.map(([style, label]) => h('span', null, h('i', {class: style}), label))),
    health.lessons.length ? [h('div', {class: 'small muted'}, '整条管线'), lessonList(health.lessons)] : null);
}

// 留底的各版，新的在上。点开看那一版的步骤；管理者可以把旧的一版恢复成新的一版。
function pipelineHistory(detail) {
  const boss = manages();
  const body = panel(`${detail.name} · 历史`);
  const restore = async version => {
    const made = await ask({
      title: `恢复第 ${version.revision} 版`, submitLabel: '恢复',
      fields: [{name: 'note', label: '改动说明', placeholder: `恢复第 ${version.revision} 版`}],
      submit: values => post(path('pipelines', detail.id, 'restore'),
        {revision: version.revision, note: values.note.trim() || undefined}),
    });
    if (!made) return;
    body.closest('dialog').close();
    toast(made.revision ? `已恢复，现在是第 ${made.revision} 版` : '已恢复');
    hooks.changed();
  };
  const row = version => {
    const what = [version.note, ...version.changes].filter(Boolean).join('；');
    const inside = h('div', {class: 'hbody'}, h('div', {class: 'empty'}, '加载中…'));
    let asked = false;
    const load = async event => {
      if (!event.currentTarget.open || asked) return;
      asked = true;
      try {
        const kept = await get(path('pipelines', detail.id, 'versions', version.revision));
        fill(inside,
          kept.description ? h('p', {class: 'muted pre'}, kept.description) : null,
          templateGraph(kept.steps),
          boss && !version.current
            ? h('div', {class: 'row end'}, h('button', {class: 'btn mini', onclick: () => restore(version)}, '恢复这一版'))
            : null);
      } catch (failure) {
        asked = false;
        fill(inside, h('div', {class: 'banner bad'}, failure.message));
      }
    };
    return h('details', {class: 'kept', ontoggle: load},
      h('summary', null,
        h('span', {class: 'row lead'},
          h('span', {class: 'small muted num nowrap'}, `第 ${version.revision} 版`),
          version.current ? h('span', {class: 'tag info'}, '当前') : null),
        h('span', {class: 'title grow'}, what || null),
        version.items ? h('span', {class: 'small muted nowrap', title: '按这一版生成的工作项'}, `${version.items} 项`) : null,
        version.saved_by ? personChip(version.saved_by) : null,
        since(version.saved_at)),
      inside);
  };
  fill(body, h('div', {class: 'keptlist'}, detail.versions.map(row)));
}

function pipelineDetail(detail, health) {
  const boss = manages();
  const steps = detail.steps;
  const edit = async () => {
    if (await editPipeline(detail)) hooks.changed();
  };
  const toggleDefault = () => act(
    () => patch(path('pipelines', detail.id), {is_default: !detail.is_default}),
    detail.is_default ? '已取消默认' : '已设为默认');
  const archive = () => act(
    () => patch(path('pipelines', detail.id), {active: !detail.active}), detail.active ? '已归档' : '已恢复');
  // 管线改过步骤以后，早先生成的子项不跟着改。所以先按步骤名对列；名字对不上的按原来的序号放，
  // 格子里写它自己的步骤名；连位置也没有的排到最后一列。
  const rows = detail.items.map(row => {
    const slots = new Map();
    const unnamed = [];
    for (const item of row.cells) {
      const own = stepLabel(item, row.item.title);
      const match = steps.find(step => step.name === own && !slots.has(step.number));
      if (match) slots.set(match.number, item);
      else unnamed.push(item);
    }
    const spare = [];
    for (const item of unnamed) {
      if (item.step <= steps.length && !slots.has(item.step)) slots.set(item.step, item);
      else spare.push(item);
    }
    return {...row, slots, spare};
  });
  const spare = rows.some(row => row.spare.length);
  const cell = (row, item, column) => {
    const own = stepLabel(item, row.item.title);
    return stepNode(item, own === column ? item.status_label : own);
  };
  return [
    card(null,
      h('div', {class: 'row'},
        h('h3', null, detail.name),
        detail.is_default ? h('span', {class: 'tag info'}, '默认') : null,
        detail.kind ? h('span', {class: 'tag'}, detail.kind) : null,
        h('span', {class: 'id'}, detail.id),
        h('span', {class: 'small muted num grow'}, `第 ${detail.revision} 版`),
        detail.active ? null : h('span', {class: 'tag'}, '已归档'),
        (detail.versions || []).length > 1
          ? h('button', {class: 'btn mini', onclick: () => pipelineHistory(detail)}, '历史') : null,
        boss && detail.active
          ? h('button', {class: 'btn mini', onclick: toggleDefault}, detail.is_default ? '取消默认' : '设为默认') : null,
        boss ? h('button', {class: 'btn mini', onclick: edit}, '编辑') : null,
        boss ? h('button', {class: 'btn mini', onclick: archive}, detail.active ? '归档' : '恢复') : null),
      detail.description ? h('p', {class: 'muted pre'}, detail.description) : null,
      templateGraph(steps)),
    health ? healthCard(health) : null,
    card(['生产进度', count(detail.items.length)],
      detail.items.length
        ? table(['编号', '工作项', '版本', ...steps.map(step => step.name), ...(spare ? [''] : [])],
          rows.map(row => h('tr', null,
            h('td', null, h('span', {class: 'id'}, row.item.id)),
            h('td', null, h('div', {class: 'row'}, itemButton(row.item), statusTag(row.item))),
            h('td', null, versionTag(row.item.version)),
            steps.map(step => h('td', null, row.slots.has(step.number)
              ? cell(row, row.slots.get(step.number), step.name)
              : h('span', {class: 'faint'}, '—'))),
            spare ? h('td', null, h('div', {class: 'row'}, row.spare.map(item => cell(row, item, '')))) : null)))
        : h('div', {class: 'empty'}, '暂无'),
      detail.items.length ? legend() : null),
  ];
}

export function pipelines(wanted) {
  return page(async () => {
    const list = await get('/pipelines', {archived: manages()});
    const first = list.find(entry => entry.active) || list[0];
    const id = wanted || (first ? first.id : '');
    let detail = null;
    let health = null;
    let failure = '';
    if (id) {
      try {
        // 不采纳的经验只有管理者看得到，方便改主意。体检取不到时，管线照常显示。
        [detail, health] = await Promise.all([
          get(path('pipelines', id)),
          get(path('pipelines', id, 'health'),
            {days: healthView.days, dismissed: manages(), revision: healthView.revision.get(id)}).catch(() => null),
        ]);
      } catch (error) {
        failure = error.message;
      }
    }
    return {list, id, detail, health, failure};
  }, ({list, id, detail, health, failure}) => {
    const create = async () => {
      const made = await editPipeline();
      if (made) location.hash = '#/pipelines/' + encodeURIComponent(made.id);
      hooks.changed();
    };
    return [
      h('div', {class: 'head'},
        h('h1', {class: 'grow'}, '管线'),
        manages() ? h('button', {class: 'btn primary', onclick: create}, '新建管线') : null),
      list.length ? h('div', {class: 'split'},
        h('div', {class: 'stack'}, list.map(entry => h('a', {
          class: `card click${entry.id === id ? ' on' : ''}${entry.active ? '' : ' off'}`,
          href: '#/pipelines/' + encodeURIComponent(entry.id),
        },
          h('div', {class: 'row'},
            h('h3', {class: 'grow'}, entry.name),
            entry.is_default ? h('span', {class: 'tag info'}, '默认') : null,
            entry.active ? null : h('span', {class: 'tag'}, '已归档'),
            entry.kind ? h('span', {class: 'tag'}, entry.kind) : null),
          h('div', {class: 'row small muted'},
            h('span', {class: 'grow'}, [
              `${entry.steps.length} 步`, widest(entry.steps) > 1 ? `最多 ${widest(entry.steps)} 步同时` : '',
              `${entry.in_flight} 项在做`,
            ].filter(Boolean).join(' · ')),
            manages() && entry.open_lessons ? h('span', {class: 'tag warn'}, `${entry.open_lessons} 条经验待处理`) : null)))),
        h('div', {class: 'stack wide-gap'},
          detail ? pipelineDetail(detail, health) : card(null, h('div', {class: 'banner bad'}, failure || '没有这条管线。'))))
        : h('div', {class: 'empty'}, '暂无'),
    ];
  });
}
