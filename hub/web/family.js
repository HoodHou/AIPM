// 主项和子项之间怎么走，以及长页面里怎么跳到某一块。工作项的抽屉和单独页面共用。
// 只用页面本来就取回来的数据；子项页多取一次主项（为了知道兄弟有哪些），半分钟内不重复取。

import {get, path} from './api.js';
import {h, since} from './ui.js';
import {chain, count, flags, hooks, ITEM_STATUSES, keep, kept, personChip, statusTag, stepLabel} from './parts.js';

const number = item => Number(String(item.id).replace(/\D+/g, '')) || 0;
const place = item => (item.pipeline_step != null ? item.pipeline_step : Infinity);
// 和流程图同一个次序：有步骤的按步骤，其余按编号。
export const inOrder = items => [...items].sort((left, right) => place(left) - place(right) || number(left) - number(right));
const statusName = key => (ITEM_STATUSES.find(([value]) => value === key) || [key, key])[1];

// 抽屉里换一项就地换；单独页面上是换地址，这样浏览器的后退、在新标签页打开都照常。
function itemLink(id, props, ...children) {
  return h('a', {
    href: '#/items/' + encodeURIComponent(id), ...props,
    onclick: event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.button) return;
      if (event.currentTarget.closest('.drawer')) {
        event.preventDefault();
        hooks.open(id);
      }
    },
  }, children);
}

// ---- 一家子的进度条：比全站那条多画草案和放弃的，子项常常还是草案。

const BAR_ORDER = ['live', 'done', 'reviewing', 'doing', 'todo', 'draft', 'shelved', 'dropped'];

function tally(items) {
  const by = {};
  for (const item of items) by[item.status] = (by[item.status] || 0) + 1;
  return BAR_ORDER.filter(key => by[key]).map(key => [key, by[key]]);
}

function familyBar(items) {
  const parts = tally(items);
  const words = parts.map(([key, amount]) => `${statusName(key)} ${amount}`).join(' · ');
  return h('span', {class: 'spread family-bar', role: 'img', 'aria-label': words, title: words},
    parts.map(([key, amount]) => h('i', {class: 's-' + key, style: `width:${amount / items.length * 100}%`})));
}

const tallyWords = items => h('span', {class: 'small muted family-tally'},
  tally(items).map(([key, amount], at) => [at ? ' · ' : '', statusName(key), ' ', h('b', {class: 'num'}, amount)]));

// ---- 子项页顶上：主项是谁、这是第几个、上一个和下一个

const families = new Map(); // 主项编号 → {at, list}
const FRESH = 30_000;

function siblings(parentId) {
  const had = families.get(parentId);
  if (had && Date.now() - had.at < FRESH) return had.list instanceof Promise ? had.list : Promise.resolve(had.list);
  const asked = get(path('items', parentId)).then(parent => {
    const list = inOrder(parent.subitems || []);
    families.set(parentId, {at: Date.now(), list});
    return list;
  }).catch(() => {
    families.delete(parentId);
    return null;
  });
  families.set(parentId, {at: Date.now(), list: asked});
  return asked;
}

function childStrip(item) {
  const parent = item.parent;
  const stepBox = h('div', {class: 'family-step'});
  const listBox = h('div', {class: 'family-sibs', hidden: true});
  const strip = h('nav', {class: 'family is-child', 'aria-label': '主项和同级子项'},
    h('div', {class: 'family-up'},
      h('span', {class: 'family-label'}, '主项'),
      itemLink(parent.id, {class: 'family-parent', 'data-family': 'up', title: `回到主项 ${parent.id}（按 U）`},
        h('span', {class: 'id'}, parent.id), h('span', {class: 'family-parent-title'}, parent.title)),
      parent.status ? statusTag(parent) : null),
    stepBox,
    listBox);

  const show = list => {
    if (!list) return;
    const at = list.findIndex(other => other.id === item.id);
    if (at < 0 || list.length < 2) return;
    const step = (delta, label, key) => {
      const other = list[at + delta];
      const text = delta < 0 ? ['‹ ', label] : [label, ' ›'];
      return other
        ? itemLink(other.id, {class: 'btn mini ghost', 'data-family': delta < 0 ? 'prev' : 'next',
          title: `${other.id} ${stepLabel(other, parent.title)}（按 ${key}）`}, text)
        : h('button', {class: 'btn mini ghost', type: 'button', disabled: true}, text);
    };
    const toggle = h('button', {
      class: 'family-at', type: 'button', 'aria-expanded': 'false', title: '看全部同级子项',
      onclick: () => {
        const open = listBox.hidden;
        listBox.hidden = !open;
        toggle.setAttribute('aria-expanded', String(open));
        if (open) listBox.querySelector('[aria-current]')?.scrollIntoView({block: 'nearest'});
      },
    }, '第 ', h('b', {class: 'num'}, at + 1), ` / ${list.length} 项`, h('span', {class: 'family-caret', 'aria-hidden': 'true'}, '▾'));
    stepBox.replaceChildren(step(-1, '上一个', '['), toggle, step(1, '下一个', ']'));
    listBox.replaceChildren(
      h('div', {class: 'row family-sibs-head'}, h('span', {class: 'small muted'}, '同级子项'), familyBar(list), tallyWords(list)),
      h('ul', {class: 'list family-list'}, list.map(other => h('li', {'aria-current': other.id === item.id ? 'true' : null},
        h('span', {class: 'id'}, other.id),
        other.id === item.id
          ? h('span', {class: 'title grow'}, h('b', null, stepLabel(other, parent.title)), h('span', {class: 'small faint'}, '　正在看'))
          : itemLink(other.id, {class: 'title grow family-sib'}, stepLabel(other, parent.title)),
        flags(other), personChip(other.assignee), statusTag(other)))));
  };

  const had = families.get(parent.id);
  if (had && !(had.list instanceof Promise)) show(had.list); // 已经取过：和这一屏一起画出来，定时重画时不闪。
  siblings(parent.id).then(show);
  return strip;
}

// ---- 主项页顶上：子项清单。原来排在页面最下面，长的工作项要滚好几屏才看得到。

function parentPanel(item, addChild) {
  const list = inOrder(item.subitems);
  const sequenced = (() => {
    const ids = new Set(list.map(sub => sub.id));
    return list.some(sub => sub.pipeline_step != null || (sub.depends_on_ids || []).some(id => ids.has(id)));
  })();
  const name = 'family.' + item.id;
  let open = kept(name, list.length <= 8 ? 'open' : 'shut') === 'open';
  const body = h('div', {class: 'family-body', hidden: !open},
    sequenced ? chain(item.subitems, item.title) : null,
    h('ul', {class: 'list family-list'}, list.map(sub => h('li', null,
      h('span', {class: 'id'}, sub.id),
      itemLink(sub.id, {class: 'title grow family-sib'}, stepLabel(sub, item.title)),
      flags(sub), personChip(sub.assignee), statusTag(sub), since(sub.updated_at)))));
  const toggle = h('button', {
    class: 'family-toggle', type: 'button', 'aria-expanded': String(open),
    onclick: () => {
      open = !open;
      body.hidden = !open;
      toggle.setAttribute('aria-expanded', String(open));
      keep(name, open ? 'open' : 'shut');
    },
  }, h('span', {class: 'family-caret', 'aria-hidden': 'true'}, '▾'), '子项', count(list.length));
  // 还没做完的里面排最前的一个：打开主项多半是为了去看它。
  const next = list.find(sub => ['reviewing', 'doing', 'todo'].includes(sub.status));
  const panel = h('section', {class: 'card family is-parent'},
    h('div', {class: 'family-head'},
      toggle, familyBar(list), tallyWords(list),
      h('span', {class: 'grow'}),
      next ? h('span', {class: 'small muted family-next'}, '接下来 ',
        itemLink(next.id, {class: 'family-sib', title: `${next.id} ${next.title}`},
          h('span', {class: 'id'}, next.id), ' ', stepLabel(next, item.title))) : null,
      addChild ? h('button', {class: 'btn mini family-add', type: 'button', title: `在 ${item.id} 下面新建一个子项`, onclick: addChild}, '＋ 子项') : null),
    body);
  panel.dataset.sect = '子项';
  return panel;
}

// 工作项标题下面那一条：有主项的画主项和兄弟，有子项的画子项清单，两样都有就都画。
export function family(item, {addChild = null} = {}) {
  return [
    item.parent ? childStrip(item) : null,
    item.subitems && item.subitems.length ? parentPanel(item, addChild) : null,
  ];
}

// 「工作项 / 主项 / 这一项」里中间那一段。
export const parentCrumb = parent => itemLink(parent.id, {title: parent.title},
  parent.id + ' ' + (parent.title.length > 22 ? parent.title.slice(0, 22) + '…' : parent.title));

// [ ] 在兄弟之间走，U 回主项。正在打字、开着对话框时不管。
document.addEventListener('keydown', event => {
  if (event.metaKey || event.ctrlKey || event.altKey || event.isComposing) return;
  const want = {'[': 'prev', ']': 'next', u: 'up', U: 'up'}[event.key];
  if (!want) return;
  const at = event.target;
  if (at instanceof Element && (at.closest('input, textarea, select, [contenteditable]') || document.querySelector('dialog[open]'))) return;
  const strips = [...document.querySelectorAll('.drawer .family.is-child')];
  const strip = strips.length ? strips.at(-1) : document.querySelector('.family.is-child');
  const link = strip && strip.querySelector(`[data-family="${want}"]`);
  if (!link) return;
  event.preventDefault();
  link.click();
});

// ---- 本页目录：长页面顶上一排，点一下跳到那一块，滚到哪一块哪一个亮。

// 给一块内容起个名字，目录里就有它。
export function section(label, node, amount = 0) {
  if (node && node.dataset) {
    node.dataset.sect = label;
    if (amount) node.dataset.sectCount = String(amount);
  }
  return node;
}

export function sectionNav(nodes) {
  const found = [];
  const walk = list => {
    for (const node of list.flat(Infinity)) {
      if (!(node instanceof Element)) continue;
      if (node.dataset.sect) found.push(node);
      else if (node.matches('.detail, .detail > .stack, .review-flow')) walk([...node.children]);
    }
  };
  walk(nodes);
  if (found.length < 4) return null;
  const links = new Map();
  const nav = h('nav', {class: 'sect-nav', 'aria-label': '本页目录'}, found.map(target => {
    const link = h('button', {type: 'button', class: 'sect-link', onclick: () => {
      // 折起来的那块（子项清单）先展开再过去。
      const shut = target.querySelector(':scope > .family-head > .family-toggle[aria-expanded="false"]');
      if (shut) shut.click();
      target.scrollIntoView({block: 'start', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'});
    }}, target.dataset.sect, target.dataset.sectCount ? h('span', {class: 'count'}, target.dataset.sectCount) : null);
    links.set(target, link);
    return link;
  }), h('button', {type: 'button', class: 'sect-link sect-top', title: '回到顶上', onclick: () => {
    const scroller = nav.closest('.drawer');
    (scroller || window).scrollTo({top: 0, behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'});
  }}, '↑ 顶部'));

  // 画完、挂上页面之后再开始看滚到了哪里。
  requestAnimationFrame(() => {
    if (!nav.isConnected || typeof IntersectionObserver !== 'function') return;
    const visible = new Set();
    const watcher = new IntersectionObserver(entries => {
      if (!nav.isConnected) {
        watcher.disconnect();
        return;
      }
      for (const entry of entries) {
        if (entry.isIntersecting) visible.add(entry.target);
        else visible.delete(entry.target);
      }
      const current = found.find(target => visible.has(target));
      for (const [target, link] of links) link.classList.toggle('on', target === current);
    }, {root: nav.closest('.drawer'), rootMargin: '-110px 0px -55% 0px'});
    for (const target of found) watcher.observe(target);
  });
  return nav;
}

// ---- 往下开的小菜单：把不常用的按钮收进去。

export function dropMenu(label, buttons, {title = ''} = {}) {
  const menu = h('div', {class: 'item-more-menu', role: 'menu'});
  const box = h('details', {class: 'item-more down'},
    h('summary', {class: 'btn mini', title: title || null}, label, h('span', {class: 'family-caret', 'aria-hidden': 'true'}, '▾')), menu);
  for (const button of buttons.filter(Boolean)) {
    button.classList.add('item-more-btn');
    button.addEventListener('click', () => { box.open = false; });
    menu.append(button);
  }
  const outside = event => {
    if (!box.isConnected) {
      document.removeEventListener('pointerdown', outside);
      document.removeEventListener('keydown', escape);
    } else if (box.open && !box.contains(event.target)) box.open = false;
  };
  const escape = event => {
    if (!box.isConnected) {
      document.removeEventListener('pointerdown', outside);
      document.removeEventListener('keydown', escape);
    } else if (box.open && event.key === 'Escape') {
      event.preventDefault();
      box.open = false;
      box.querySelector('summary').focus({preventScroll: true});
    }
  };
  document.addEventListener('pointerdown', outside);
  document.addEventListener('keydown', escape);
  return box;
}
