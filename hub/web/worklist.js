import {copy, h, since} from './ui.js';
import {
  ITEM_STATUSES, flags, hands, itemButton, revisionCell, statusTag, stepLabel, table, tagPills, versionTag,
} from './parts.js';
import {icon} from './icons.js';

export const optionalColumns = [
  ['tags', '标签'], ['assignee', '执行者'], ['version', '版本'],
  ['start', '开始日期'], ['revisions', '修订号'], ['updated', '最近更新'],
];
export const defaultColumns = ['tags', 'assignee', 'version', 'updated'];

function tableSections(rows, group) {
  if (!group) return [{items: rows}];
  const groups = new Map();
  const labels = new Map(ITEM_STATUSES);
  for (const item of rows) {
    const key = group === 'status' ? item.status : item.assignee?.id || '';
    const label = group === 'status' ? labels.get(key) || key : item.assignee?.name || '未指派';
    if (!groups.has(key)) groups.set(key, {key, label, items: []});
    groups.get(key).items.push(item);
  }
  const order = [...labels.keys()];
  return [...groups.values()].sort((a, b) => group === 'status'
    ? order.indexOf(a.key) - order.indexOf(b.key)
    : Number(!!a.key) - Number(!!b.key) || a.label.localeCompare(b.label, 'zh-CN'));
}

// 只在同一结果分组内排树。同级沿用接口顺序，筛选掉的上级不占工作项行。
function taskOutline(items) {
  const ids = new Set(items.map(item => item.id));
  const children = new Map();
  const roots = [];
  for (const item of items) {
    if (ids.has(item.parent_id)) {
      if (!children.has(item.parent_id)) children.set(item.parent_id, []);
      children.get(item.parent_id).push(item);
    } else {
      roots.push(item);
    }
  }
  const ordered = [];
  const seen = new Set();
  // 也兜住旧数据里的环：每项最多出现一次，不让一整支从表中消失。
  for (const root of [...roots, ...items]) {
    if (seen.has(root.id)) continue;
    const stack = [{item: root, parent: null, guides: root.parent_id ? ['detached'] : []}];
    while (stack.length) {
      const task = stack.pop();
      if (seen.has(task.item.id)) continue;
      seen.add(task.item.id);
      ordered.push(task);
      task.childCount = 0;
      if (task.parent) task.parent.childCount++;
      const kids = children.get(task.item.id) || [];
      for (let i = kids.length - 1; i >= 0; i--) {
        // 深层任务只画最近四层连线，给标题留出宽度。
        stack.push({item: kids[i], parent: task, guides: [...task.guides.slice(-3), i === kids.length - 1 ? 'end' : 'branch']});
      }
    }
  }
  return ordered;
}

export function itemTable(
  rows,
  columns = defaultColumns,
  {group = '', collapsed = new Set(), order, sort, onSort, pick = null, onTagClick = null} = {},
) {
  const activeSort = sort || (order === 'start' ? 'starts_on' : order) || 'id';
  const fields = optionalColumns.filter(([key]) => columns.includes(key));
  const sections = tableSections(rows, group);
  const titles = new Map(rows.map(item => [item.id, item.title]));
  const branches = [];
  const boxes = [];
  let lastPick = -1;
  let foldAll = true;
  const allButton = h('button', {class: 'tree-all', 'data-focus-key': 'fold-all-items', onclick: () => {
    for (const task of branches) {
      if (foldAll) collapsed.add(task.key); else collapsed.delete(task.key);
    }
    update();
  }});
  function toggle(key) {
    if (collapsed.has(key)) collapsed.delete(key); else collapsed.add(key);
    update();
  }

  const markPick = (id, box, on) => {
    box.checked = on;
    box.closest('tr')?.classList.toggle('is-picked', on);
    if (on) pick.picked.add(id);
    else pick.picked.delete(id);
  };
  const syncPick = () => {
    if (!pick) return;
    const checked = boxes.filter(([, box]) => box.checked).length;
    allPick.checked = checked > 0 && checked === boxes.length;
    allPick.indeterminate = checked > 0 && checked < boxes.length;
  };
  const allPick = pick ? h('input', {
    type: 'checkbox', 'aria-label': '全选列出的工作项', title: '全选列出的工作项',
    onchange: () => {
      const on = allPick.checked;
      for (const [id, box] of boxes) markPick(id, box, on);
      syncPick();
      pick.changed();
    },
  }) : null;
  const pickCell = item => {
    const at = boxes.length;
    const box = h('input', {
      type: 'checkbox', checked: pick.picked.has(item.id), 'aria-label': `选中 ${item.id}`,
      onclick: event => {
        const [from, to] = event.shiftKey && lastPick >= 0 ? [Math.min(at, lastPick), Math.max(at, lastPick)] : [at, at];
        const on = box.checked;
        for (const [id, other] of boxes.slice(from, to + 1)) markPick(id, other, on);
        lastPick = at;
        syncPick();
        pick.changed();
      },
    });
    boxes.push([item.id, box]);
    return h('td', {class: 'col-pick'}, box);
  };

  const cell = (item, key) => {
    switch (key) {
      case 'tags': return tagPills(item.tags, {max: 2, onclick: onTagClick, empty: true});
      case 'assignee': return h('div', {class: 'row'}, hands(item));
      case 'version': return versionTag(item.version) || h('span', {class: 'faint'}, '未排期');
      case 'start': return item.starts_on ? h('time', {dateTime: item.starts_on, title: item.starts_on}, item.starts_on.slice(5)) : '—';
      case 'revisions': return revisionCell(item.revisions);
      case 'updated': return since(item.updated_at);
    }
  };
  function row(task) {
    const {item, parent, guides, childCount} = task;
    task.key = 'task/' + item.id;
    const total = Math.max(item.children || 0, childCount);
    const parentTitle = parent?.item.title || titles.get(item.parent_id) || item.parent_title;
    const title = itemButton(item, item.pipeline_step != null ? stepLabel(item, parentTitle) : item.title);
    title.title = item.title;
    title.dataset.focusKey = 'table-title-' + item.id;
    const kind = item.parent_id ? '子任务' : total ? '主任务' : '独立工作项';
    title.setAttribute('aria-description', item.parent_id ? kind + '，上级 ' + item.parent_id : kind);
    if (childCount) {
      task.button = h('button', {class: 'task-disclosure', 'data-focus-key': 'table-fold-' + item.id,
        onclick: () => toggle(task.key)}, icon('chevron', 14));
      branches.push(task);
    }
    const count = total ? h('span', {class: 'child-count', title: '当前分组显示 ' + childCount + ' 个直接子项，共 ' + total + ' 个'},
      (childCount === total ? total : '显示 ' + childCount + '/' + total) + ' 个子项') : null;
    const outside = item.parent_id && !parent ? itemButton({id: item.parent_id},
      '上级 ' + item.parent_id + (parentTitle ? ' · ' + parentTitle : '')) : null;
    if (outside) {
      outside.className = 'task-parent-link';
      outside.dataset.focusKey = 'table-parent-' + item.id;
    }
    const marks = flags(item);
    const keyBtn = h('button', {
      type: 'button', class: 'issue-key id id-copy', title: '点一下复制编号',
      onclick: () => copy(item.id, '编号'),
    }, item.id);
    const cls = [
      total ? 'task-parent' : item.parent_id ? 'task-child' : 'task-single',
      item.blocker ? 'is-blocked' : '',
      pick && pick.picked.has(item.id) ? 'is-picked' : '',
    ].filter(Boolean).join(' ');
    task.tr = h('tr', {class: cls, 'data-item-id': item.id, 'data-scroll-row': item.id},
      pick ? pickCell(item) : null,
      h('td', {class: 'subject-cell', style: '--task-depth:' + guides.length},
        h('span', {class: 'tree-guides', 'aria-hidden': 'true'}, guides.map((guide, i) =>
          h('i', {class: i === guides.length - 1 ? 'twig ' + guide : guide === 'branch' ? 'through' : ''}))),
        h('div', {class: 'tree-content'},
          h('span', {class: 'tree-slot'}, task.button,
            !childCount && total ? icon('pipelines', 14) : null),
          h('div', {class: 'tree-copy'},
            h('div', {class: 'issue-subject'}, keyBtn, title, count),
            outside || marks.length ? h('div', {class: 'issue-notes'}, outside, marks) : null))),
      h('td', null, statusTag(item)),
      fields.map(([key]) => h('td', {class: 'field-' + key}, cell(item, key))));
    return task.tr;
  }
  function update() {
    let openVisible = false;
    let hasVisible = false;
    for (const section of sections) {
      const groupClosed = !!section.button && collapsed.has(section.foldKey);
      section.button?.setAttribute('aria-expanded', String(!groupClosed));
      for (const task of section.outline) {
        task.tr.hidden = groupClosed || !!(task.parent && (task.parent.tr.hidden || collapsed.has(task.parent.key)));
        if (!task.button) continue;
        const open = !collapsed.has(task.key);
        const label = (open ? '收起' : '展开') + ' ' + task.item.id + ' 的子任务';
        task.button.setAttribute('aria-expanded', String(open));
        task.button.setAttribute('aria-label', label);
        task.button.title = label;
        task.tr.classList.toggle('branch-open', open);
        if (!task.tr.hidden) { hasVisible = true; if (open) openVisible = true; }
      }
    }
    foldAll = openVisible;
    allButton.hidden = !hasVisible;
    allButton.textContent = foldAll ? '收起全部子项' : '展开全部子项';
  }

  const sortHead = (label, sortKey) => (onSort ? h('button', {
    type: 'button', class: activeSort === sortKey ? 'th-sort on' : 'th-sort',
    title: `按${label}排序`, onclick: () => onSort(sortKey),
  }, label) : label);
  const fieldHeading = ([key, label]) => {
    if (key === 'start') return sortHead(label, 'starts_on');
    if (key === 'updated') return sortHead(label, 'updated');
    return label;
  };
  const headings = [
    ...(pick ? [allPick] : []),
    [sortHead('工作项', 'id'), allButton],
    sortHead('状态', 'status'),
    ...fields.map(fieldHeading),
  ];
  const grid = table(headings, []);
  grid.dataset.scrollKey = 'item-table';
  grid.tabIndex = 0;
  grid.setAttribute('role', 'region');
  grid.setAttribute('aria-label', '工作项列表');
  const tbl = grid.firstElementChild;
  const colKeys = [...(pick ? ['_pick'] : []), 'id', 'status', ...fields.map(([key]) => (key === 'start' ? 'starts_on' : key))];
  const sortedColumn = colKeys.indexOf(activeSort);
  if (sortedColumn >= 0) tbl.tHead.rows[0].cells[sortedColumn].setAttribute('aria-sort', activeSort === 'updated' ? 'descending' : 'ascending');
  if (pick) tbl.tHead.rows[0].cells[0].classList.add('col-pick');
  const bodies = sections.map(section => {
    section.outline = taskOutline(section.items);
    if (group) {
      section.foldKey = group + '/' + section.key;
      section.button = h('button', {class: 'issue-group-toggle', 'data-focus-key': section.foldKey, onclick: () => toggle(section.foldKey)},
        icon('chevron', 13), section.label, h('span', {class: 'count'}, section.items.length));
    }
    return h('tbody', null, section.button ? h('tr', {class: 'issue-group'},
      h('th', {scope: 'rowgroup', colSpan: headings.length}, section.button)) : null, section.outline.map(row));
  });
  tbl.tBodies[0].replaceWith(...bodies);
  update();
  syncPick();
  return h('div', {class: 'issue-table'}, grid);
}
