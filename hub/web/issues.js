// 审核时提出的问题：发现这张单子对应的功能还有别的毛病时，不退回原单，另记一张挂在它下面的单子。
// 带着「审核问题」这个标签的工作项就是问题；问题看板把它们按处理进度摆出来，并写明是审哪张单子时发现的。
// 提问题像在原单下面回一句话：只写哪里不对，版本、工种、模块标签、技能包、修订号和交付结论都从原单带过来。

import {get, patch, path, post, postForm} from './api.js';
import {ask, fill, h, select, since, toast} from './ui.js';
import {
  OPEN_SCOPE, canReview, canWrite, exampleItem, flags, hands, hooks, isContainer, keep, kept, loadTags, manages, memberOptions,
  page, personChip, session, statusTag, tagPills,
} from './parts.js';

export const ISSUE_TAG = '审核问题';
const BUG_TAG = '缺陷/BUG';
const MAX_SHOT = 20 * 1024 * 1024;

// 能审这张单子的人，在它待审核或已通过时可以提问题。按管线分步的主项本身不审，问题提在具体步骤上。
export const canRaiseIssue = item =>
  canWrite() && ['reviewing', 'done'].includes(item.status) && !isContainer(item) && canReview(item);

// ---- 截图：选文件，或者对话框开着时直接粘贴

function shotField() {
  let queued = [];
  const list = h('div', {class: 'att-queue'});
  const draw = () => fill(list, queued.map((file, at) => h('div', {class: 'att-queue-chip'},
    h('span', {class: 'att-queue-name'}, file.name),
    h('button', {class: 'btn mini ghost', type: 'button', 'aria-label': `去掉 ${file.name}`, onclick: () => {
      queued.splice(at, 1);
      draw();
    }}, '×'))));
  const add = files => {
    for (const file of files) {
      if (file.size > MAX_SHOT) {
        toast(`${file.name} 超过 20 MB，没有加上`, true);
        continue;
      }
      const ext = (file.type || 'image/png').split('/')[1] || 'png';
      queued.push(file.name && file.name !== 'image.png' ? file : new File([file], `screenshot-${Date.now()}.${ext}`, {type: file.type}));
    }
    draw();
  };
  const picker = h('input', {type: 'file', multiple: true, accept: 'image/*,video/*', onchange: () => {
    add([...picker.files]);
    picker.value = '';
  }});
  const node = h('div', {class: 'field'},
    h('span', null, '截图', h('span', {class: 'hint'}, '　可直接粘贴')),
    h('div', {class: 'issue-shots'}, picker, list));
  const onPaste = event => {
    if (!node.isConnected) {
      window.removeEventListener('paste', onPaste);
      return;
    }
    const files = [...(event.clipboardData ? event.clipboardData.items : [])]
      .filter(entry => entry.kind === 'file').map(entry => entry.getAsFile()).filter(Boolean);
    if (files.length) {
      event.preventDefault();
      add(files);
    }
  };
  window.addEventListener('paste', onPaste);
  return {name: 'shots', node, read: () => [...queued]};
}

// ---- 提问题

const clip = (text, limit) => (text.length > limit ? text.slice(0, limit).trimEnd() + '…' : text);
const TYPE_CATEGORY = '类型'; // 需求、优化这类标签说的是原单是什么活，问题不跟着带。

// 原单的关键信息，写进问题的「输入」：接手的人不用回头翻原单，也知道是哪次改动、改了什么。
function carried(item) {
  const lines = [`来源：${item.id} ${item.title}`];
  const facts = [
    item.status_label, item.assignee ? '执行者 ' + item.assignee.name : '', item.version ? item.version.label : '',
  ].filter(Boolean);
  if (facts.length) lines.push('原单：' + facts.join('，'));
  if ((item.revisions || []).length) lines.push('修订号：' + item.revisions.map(revision => 'r' + revision).join(' '));
  const summary = item.delivery && (item.delivery.summary || '').trim();
  if (summary) lines.push('', '原单交付结论（节选）：', clip(summary, 800));
  return lines.join('\n');
}

// 原单不动：还在待审核的继续等通过或退回，已通过的也不用重新打开。问题记成它下面的一张单子。
// 不带原单（从问题看板上提）时可以填一个来源单编号，也可以不填。
export async function raiseIssue(item = null) {
  const [versions, catalog] = await Promise.all([get('/versions'), loadTags()]);
  const boss = manages();
  const openVersion = source => {
    const version = source && source.version ? versions.find(entry => entry.id === source.version.id) : null;
    return version && OPEN_SCOPE.includes(version.status) ? version : null;
  };
  const version = openVersion(item);
  const owner = item && item.assignee ? item.assignee.id : '';
  return ask({
    title: item ? `在 ${item.id} 上提问题` : '提问题', submitLabel: '提问题',
    fields: [
      item ? null : {name: 'source', label: '来源单', hint: '可不填', placeholder: exampleItem(62)},
      {name: 'text', label: '问题', kind: 'area', rows: 4, required: true, placeholder: '哪里不对。第一行作标题'},
      shotField(),
      [
        {name: 'assignee', label: '谁来修', kind: 'select', value: owner,
          hint: boss ? '' : '派给别人需管理者确认', options: [['', '未指派，谁有空谁认领'], ...memberOptions(owner)]},
        // 排进同一个版本的，版本要等它做完才能标记发布；范围已定的版本不收新内容，只能之后再排。
        item && item.version ? {
          name: 'when', label: '什么时候修', kind: 'select', value: version ? 'same' : 'later',
          options: [...(version ? [['same', `随 ${version.label} 一起`]] : []), ['later', '之后再排期']],
        } : null,
      ],
    ],
    submit: async values => {
      const text = values.text.trim();
      if (!text) throw new Error('写一下哪里不对');
      const wanted = (values.source || '').trim().toUpperCase();
      const source = item || (wanted ? await get(path('items', wanted)) : null);
      const sameVersion = item ? (values.when === 'same' ? version : null) : openVersion(source);
      const carriedTags = source ? (source.tags || []).filter(name => {
        const entry = catalog.find(tag => tag.name === name);
        return name !== ISSUE_TAG && name !== BUG_TAG && !(entry && entry.category === TYPE_CATEGORY);
      }) : [];
      const body = {
        title: clip(text.split('\n')[0].trim(), 60), goal: text,
        kind: source ? source.kind || '' : '', assignee: values.assignee || null,
        tags: [ISSUE_TAG, BUG_TAG, ...carriedTags],
        skills: source ? (source.skills || []).filter(skill => skill.available !== false).map(skill => skill.name) : [],
        inputs: source ? carried(source) : '',
        acceptance: '问题不再出现，附修复后的截图或录屏。',
      };
      let made;
      if (source && source.version && !sameVersion) {
        // 带着上级建的单子，平台会自动排进上级的版本（版本范围已定时还会拒绝）。要它先不排期：先建，再挂到原单下面。
        made = await post('/items', body);
        made = await patch(path('items', made.id), {parent_id: source.id}).catch(() => {
          toast(`${made.id} 已提，但没挂到 ${source.id} 下面，请打开它补上上级`, true);
          return made;
        });
      } else {
        made = await post('/items', {...body, parent_id: source ? source.id : null, version_id: sameVersion ? sameVersion.id : null});
      }
      loadTags().catch(() => {});
      let missed = 0;
      for (const file of values.shots || []) {
        const form = new FormData();
        form.append('file', file, file.name);
        form.append('filename', file.name);
        form.append('note', '提问题时附的截图');
        await postForm(path('items', made.id, 'attachments'), form).catch(() => { missed += 1; });
      }
      if (missed) toast(`${made.id} 已提，但有 ${missed} 个文件没传上，可以打开它再传`, true);
      else toast(made.status === 'draft' ? `已提问题 ${made.id}，等管理者确认` : `已提问题 ${made.id}`);
      return made;
    },
  });
}

// ---- 原单上的问题条：这张单子审出了哪些问题、还剩几个没解决。排在标题下面，不用翻到子项清单里找。

const settled = item => item.status === 'done' || item.status === 'live';
const dismissed = item => item.status === 'shelved' || item.status === 'dropped';
export const issuesOf = item => (item.subitems || []).filter(sub => (sub.tags || []).includes(ISSUE_TAG));
export const openIssuesOf = item => issuesOf(item).filter(sub => !settled(sub) && !dismissed(sub));

export function issueStrip(item) {
  const issues = issuesOf(item);
  if (!issues.length) return null;
  const open = openIssuesOf(item);
  const rest = issues.filter(issue => !open.includes(issue));
  return h('section', {class: open.length ? 'issue-strip has-open' : 'issue-strip'},
    h('div', {class: 'row issue-strip-head'},
      h('strong', null, open.length ? `${open.length} 个问题没解决` : `${issues.length} 个问题都处理完了`),
      h('span', {class: 'grow'}),
      canRaiseIssue(item) ? h('button', {class: 'btn mini', type: 'button', onclick: async () => {
        if (await raiseIssue(item)) hooks.changed();
      }}, '＋ 提问题') : null,
      h('a', {class: 'small', href: '#/issues'}, '问题看板')),
    h('ul', {class: 'list'}, [...open, ...rest].map(issue => h('li', {class: open.includes(issue) ? null : 'is-settled'},
      h('span', {class: 'id'}, issue.id),
      h('span', {class: 'title grow'}, h('button', {class: 'linklike', type: 'button', onclick: () => hooks.open(issue.id)}, issue.title)),
      flags(issue), hands(issue), statusTag(issue)))));
}

// 导航上「问题」旁边的数：还没解决的有几个。和定时刷新一起问，十几秒内不重复问。
let counted = {at: 0, value: null};
export async function openIssueCount() {
  if (Date.now() - counted.at < 15000) return counted.value;
  counted.at = Date.now();
  try {
    const data = await get('/issues');
    counted.value = data.issues.filter(issue => !settled(issue) && !dismissed(issue)).length;
  } catch {
    counted.value = null; // 平台还没有这个接口时不显示数。
  }
  return counted.value;
}

// ---- 问题看板

// 问题自己的说法：草案是还没人点头的，待审核是修完等验证的，已完成和已上线都算解决了。
const LANES = [
  ['draft', '待确认', item => item.status === 'draft'],
  ['todo', '待处理', item => item.status === 'todo'],
  ['doing', '处理中', item => item.status === 'doing'],
  ['reviewing', '待验证', item => item.status === 'reviewing'],
  ['solved', '已解决', item => item.status === 'done' || item.status === 'live'],
];
const SET_ASIDE = ['shelved', 'dropped'];
const SOLVED_SHOWN = 6;
const solved = item => item.status === 'done' || item.status === 'live';
const pending = item => !solved(item) && !SET_ASIDE.includes(item.status);
const LAYOUTS = [['board', '看板'], ['source', '按来源单']];
const WHOSE = [['all', '全部'], ['raised', '我提的'], ['mine', '派给我的']];

// 来源单：审哪张单子时发现的。点它打开那张单子。
function sourceLine(issue) {
  const source = issue.source;
  if (!source) return h('div', {class: 'issue-from none'}, '没有来源单');
  return h('button', {class: 'issue-from', type: 'button', title: `审这张单子时发现的：${source.id} ${source.title || ''}`,
    onclick: () => hooks.open(source.id)},
    h('span', {class: 'issue-from-id'}, '↳ ' + source.id), source.title ? h('span', {class: 'issue-from-title'}, source.title) : null);
}

function issueCard(issue) {
  const marks = flags(issue);
  const shown = (issue.tags || []).filter(tag => tag !== ISSUE_TAG);
  return h('div', {class: ['ticket issue-card', issue.blocker ? 'is-blocked' : ''].join(' ').trim()},
    h('div', {class: 'row'},
      h('span', {class: 'id'}, issue.id),
      h('span', {class: 'grow'}),
      issue.raised_at ? since(issue.raised_at, '提出') : null),
    h('button', {class: 'linklike t', type: 'button', onclick: () => hooks.open(issue.id)}, issue.title),
    sourceLine(issue),
    shown.length ? tagPills(shown, {max: 3}) : null,
    marks.length ? h('div', {class: 'row'}, marks) : null,
    h('div', {class: 'row issue-people'},
      issue.raised_by ? [personChip(issue.raised_by), h('span', {class: 'faint', 'aria-label': '提给'}, '→')] : null,
      hands(issue),
      h('span', {class: 'grow'}),
      issue.version ? h('span', {class: 'tag issue-when', title: `排在 ${issue.version.label}，没修完这个版本不能标记发布`}, issue.version.label)
        : pending(issue) ? h('span', {class: 'tag issue-when', title: '还没排进版本'}, '未排期') : null));
}

const expanded = new Set(); // 「已解决」一栏展开着没有：定时重画不收回去

function board(issues, redraw) {
  const lanes = LANES.filter(([key, , has]) => key !== 'draft' || issues.some(has));
  return h('div', {class: 'board issue-board', style: `--lanes:${lanes.length}`}, lanes.map(([key, label, has]) => {
    const list = issues.filter(has);
    const clipped = key === 'solved' && !expanded.has(key) && list.length > SOLVED_SHOWN;
    return h('div', {class: 'lane lane-' + key},
      h('div', {class: 'lane-title'}, label, h('span', {class: 'num'}, list.length)),
      (clipped ? list.slice(0, SOLVED_SHOWN) : list).map(issueCard),
      clipped ? h('button', {class: 'btn ghost', onclick: () => {
        expanded.add(key);
        redraw();
      }}, `更早解决的 ${list.length - SOLVED_SHOWN} 条`) : null,
      list.length ? null : h('div', {class: 'empty'}, '暂无'));
  }));
}

// 一张来源单一块：它审出了几个问题、还剩几个没解决。还有没解决的排前面。
function bySource(issues) {
  const groups = new Map();
  for (const issue of issues) {
    const key = issue.source ? issue.source.id : '';
    if (!groups.has(key)) groups.set(key, {source: issue.source, list: []});
    groups.get(key).list.push(issue);
  }
  const left = group => group.list.filter(pending).length;
  const ordered = [...groups.values()].sort((a, b) => !a.source - !b.source || left(b) - left(a));
  return h('div', {class: 'stack'}, ordered.map(({source, list}) => {
    const open = left({list});
    return h('section', {class: 'card issue-group'},
      h('div', {class: 'card-title row'},
        source ? [h('span', {class: 'id'}, source.id),
          h('button', {class: 'linklike grow', type: 'button', onclick: () => hooks.open(source.id)}, source.title || source.id),
          source.status ? statusTag(source) : null]
          : h('span', {class: 'grow'}, '没有来源单'),
        h('span', {class: open ? 'tag warn' : 'tag ok'}, open ? `${open} 个没解决` : '都解决了'),
        h('span', {class: 'small faint num'}, `共 ${list.length}`)),
      h('ul', {class: 'list'}, list.map(issue => h('li', null,
        h('span', {class: 'id'}, issue.id),
        h('span', {class: 'title grow'}, h('button', {class: 'linklike', type: 'button', onclick: () => hooks.open(issue.id)}, issue.title)),
        flags(issue), hands(issue), statusTag(issue)))));
  }));
}

export function issuesPage() {
  const me = session.me.id;
  let layout = LAYOUTS.some(([key]) => key === kept('issues', 'board')) ? kept('issues', 'board') : 'board';
  let whose = 'all';
  let version = '';
  // 平台还没升级到带这个接口的版本时，退回去按标签查：来源单只有编号，没有标题和提出人。
  const load = () => get('/issues').catch(async error => {
    if (error.status !== 404) throw error;
    const items = await get('/items', {tag: ISSUE_TAG, limit: 200});
    return {tag: ISSUE_TAG, issues: items.map(item => ({...item, source: item.parent_id ? {id: item.parent_id} : null}))};
  });
  const seg = (options, value, choose, label) => h('div', {class: 'seg', role: 'group', 'aria-label': label},
    options.map(([key, text]) => h('button', {class: key === value ? 'on' : '', 'aria-pressed': String(key === value),
      onclick: () => choose(key)}, text)));
  return page(load, (data, redraw) => {
    const all = data.issues;
    const versions = [...new Map(all.filter(issue => issue.version).map(issue => [issue.version.id, issue.version.label]))];
    if (version && version !== '-' && !versions.some(([id]) => id === version)) version = '';
    const issues = all.filter(issue =>
      (whose === 'all' || (whose === 'raised' ? issue.raised_by && issue.raised_by.id === me : issue.assignee && issue.assignee.id === me))
      && (!version || (version === '-' ? !issue.version : issue.version && issue.version.id === version)));
    const aside = issues.filter(issue => SET_ASIDE.includes(issue.status));
    const open = issues.filter(pending);
    const oldest = open.map(issue => issue.raised_at).filter(Boolean).sort()[0];
    const versionPick = select([['', '全部版本'], ...versions, ['-', '未排期']], version, {onchange: () => {
      version = versionPick.value;
      redraw();
    }});
    return [
      h('div', {class: 'head'},
        h('h1', {class: 'grow'}, '问题看板'),
        all.length ? seg(LAYOUTS, layout, key => {
          layout = key;
          keep('issues', key);
          redraw();
        }, '看法') : null,
        canWrite() ? h('button', {class: 'btn primary', onclick: async () => {
          if (await raiseIssue()) hooks.changed();
        }}, '提问题') : null),
      all.length ? h('div', {class: 'filters issue-filters'},
        seg(WHOSE, whose, key => {
          whose = key;
          redraw();
        }, '范围'),
        versionPick,
        h('span', {class: 'grow'}),
        h('span', {class: 'small muted'},
          '没解决 ', h('b', {class: 'num'}, open.length), ' · 已解决 ', h('b', {class: 'num'}, issues.filter(solved).length),
          oldest ? [' · 最早的一条 ', since(oldest, '提出', 'small muted')] : null)) : null,
      !all.length ? h('div', {class: 'empty'}, '还没有问题')
        : !issues.length ? h('div', {class: 'empty'}, '这个范围里没有问题')
          : layout === 'source' ? bySource(issues.filter(issue => !SET_ASIDE.includes(issue.status))) : board(issues, redraw),
      aside.length ? h('section', {class: 'card'},
        h('div', {class: 'card-title'}, '搁置和不修的', h('span', {class: 'count'}, aside.length)),
        h('ul', {class: 'list'}, aside.map(issue => h('li', null,
          h('span', {class: 'id'}, issue.id),
          h('span', {class: 'title grow'}, h('button', {class: 'linklike', type: 'button', onclick: () => hooks.open(issue.id)}, issue.title)),
          issue.source ? h('span', {class: 'small faint'}, '来自 ' + issue.source.id) : null, statusTag(issue))))) : null,
    ];
  });
}
