// 把 Agent 和人写的 Markdown 排好版显示：标题、嵌套列表、任务清单、引用、表格、代码块（含 diff 专业视图）、路径芯片、图片占位。
// 全程只造节点、不拼 HTML，内容里的任何标签都只会显示成文字。

import {copy, fill, h} from './ui.js';
import {diffViewer, downloadText, looksLikeDiff} from './diff.js';

// 识别粗体、行内代码、以及裸写的长 Windows/Unix 路径（避免路径在窄列里被截成丑陋碎块）。
const INLINE = /(!\[[^\]\n]*\]\([^)\s]+\)|\*\*[^*\n]+\*\*|`[^`\n]+`|(?:[A-Za-z]:\\|\/(?:Users|srv|opt|var|home|tmp)\/)[^\s，。；、）)》」】]+)/;
const FENCE = /^\s*```([^\s`]*)\s*$/;
const HEADING = /^(#{1,4})\s+(.*)$/;
const QUOTE = /^\s*>\s?(.*)$/;
const ITEM = /^(\s*)(?:([-*•])|(\d+)[.、)])\s+(.*)$/;
const CHECKBOX = /^\[([ xX])\]\s+(.*)$/;
const RULE = /^\s*([-*_])\1{2,}\s*$/;
const ROW = /^\s*\|.*\|\s*$/;
const DIVIDER = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

function inline(text) {
  return String(text || '').split(INLINE).filter(Boolean).map(part => {
    // 图片这里只留一个占位，写着说明文字，不去加载任何地址；知道图在哪的页面（技能库）再把它换成真的图。
    const picture = /^!\[([^\]\n]*)\]\(([^)\s]+)\)$/.exec(part);
    if (picture) {
      return h('span', {class: 'md-img', 'data-src': picture[2], 'data-alt': picture[1]}, `[图片：${picture[1] || picture[2]}]`);
    }
    // 粗体里还会套行内代码和路径（**`r4500`**），里面再认一遍，不把反引号原样露出来。
    if (part.length > 4 && part.startsWith('**') && part.endsWith('**')) return h('b', null, inline(part.slice(2, -2)));
    if (part.length > 2 && part.startsWith('`') && part.endsWith('`')) return h('code', null, part.slice(1, -1));
    if (/^(?:[A-Za-z]:\\|\/(?:Users|srv|opt|var|home|tmp)\/)/.test(part)) {
      return h('code', {class: 'md-path', title: part}, part);
    }
    return part;
  });
}

const cells = line => line.trim().replace(/^\||\|$/g, '').split('|').map(cell => cell.trim());

function renderListItem(content) {
  const checked = CHECKBOX.exec(content);
  if (checked) {
    const done = checked[1].toLowerCase() === 'x';
    return h('span', {class: done ? 'md-check done' : 'md-check'},
      h('span', {class: 'md-box', 'aria-hidden': 'true'}, done ? '✓' : ''),
      inline(checked[2]));
  }
  // 识别常见键值结构「字段名：值」，把标签加粗，大幅提升 Agent 汇报的可读性。
  const kv = /^([^\s：:]{2,18})([：:])\s*(.+)$/.exec(content);
  if (kv && !kv[1].includes('`') && !kv[1].includes('*') && !/^https?$/i.test(kv[1])) {
    return [h('span', {class: 'md-kv-k'}, kv[1] + kv[2]), ' ', inline(kv[3])];
  }
  return inline(content);
}

export function markdown(text) {
  const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n');
  const out = h('div', {class: 'md'});
  const tableAt = at => ROW.test(lines[at]) && at + 1 < lines.length && DIVIDER.test(lines[at + 1]);
  const plain = at => lines[at].trim() && !FENCE.test(lines[at]) && !HEADING.test(lines[at])
    && !QUOTE.test(lines[at]) && !ITEM.test(lines[at]) && !RULE.test(lines[at]) && !tableAt(at);
  let at = 0;
  while (at < lines.length) {
    const line = lines[at];
    if (!line.trim()) {
      at++;
    } else if (FENCE.test(line)) {
      const lang = (FENCE.exec(line)[1] || '').toLowerCase();
      const body = [];
      for (at++; at < lines.length && !/^\s*```\s*$/.test(lines[at]); at++) body.push(lines[at]);
      at++;
      const codeText = body.join('\n');
      if (lang === 'diff' || lang === 'patch' || (!lang && looksLikeDiff(codeText))) {
        out.append(diffViewer(codeText, {compact: true}));
      } else {
        out.append(h('div', {class: 'md-code'},
          h('div', {class: 'md-code-bar'},
            h('span', {class: 'small faint'}, lang || 'text'),
            h('button', {class: 'btn mini', onclick: () => copy(codeText, '代码')}, '复制')),
          h('pre', {class: 'code'}, codeText)));
      }
    } else if (HEADING.test(line)) {
      const [, marks, title] = HEADING.exec(line);
      out.append(h('h' + (marks.length + 2), null, inline(title)));
      at++;
    } else if (QUOTE.test(line)) {
      const quoted = [];
      for (; at < lines.length && QUOTE.test(lines[at]); at++) quoted.push(QUOTE.exec(lines[at])[1]);
      out.append(h('blockquote', {class: 'md-quote'}, markdown(quoted.join('\n'))));
    } else if (RULE.test(line)) {
      out.append(h('hr'));
      at++;
    } else if (tableAt(at)) {
      const head = cells(line);
      const rows = [];
      for (at += 2; at < lines.length && ROW.test(lines[at]); at++) rows.push(cells(lines[at]));
      out.append(h('div', {class: 'tbl-wrap'}, h('table', {class: 'tbl'},
        h('thead', null, h('tr', null, head.map(cell => h('th', null, inline(cell))))),
        h('tbody', null, rows.map(row => h('tr', null, head.map((_, column) => h('td', null, inline(row[column] || '')))))))));
    } else if (ITEM.test(line)) {
      const first = ITEM.exec(line);
      const baseIndent = first[1].length;
      const ordered = first[3] !== undefined;
      const list = h(ordered ? 'ol' : 'ul');
      for (; at < lines.length && ITEM.test(lines[at]);) {
        const match = ITEM.exec(lines[at]);
        const indent = match[1].length;
        const isOrdered = match[3] !== undefined;
        if (indent < baseIndent || (indent === baseIndent && isOrdered !== ordered)) break;
        if (indent > baseIndent) {
          const nested = [];
          for (; at < lines.length && (!lines[at].trim() || (ITEM.test(lines[at]) && ITEM.exec(lines[at])[1].length > baseIndent)); at++) {
            nested.push(lines[at].slice(Math.min(indent, lines[at].length)));
          }
          const lastLi = list.lastElementChild;
          const sub = markdown(nested.join('\n'));
          if (lastLi) lastLi.append(sub);
          else out.append(sub);
          continue;
        }
        const [, , , number, content] = match;
        list.append(h('li', ordered ? {value: Number(number)} : null, renderListItem(content)));
        at++;
      }
      out.append(list);
    } else {
      const paragraph = [];
      for (; at < lines.length && plain(at); at++) paragraph.push(paragraph.length ? h('br') : null, inline(lines[at]));
      out.append(h('p', null, paragraph));
    }
  }
  return out;
}

// 文档化阅读块：支持在「排版 (.md)」与「原文 (.txt)」之间一键切换、复制与导出。
export function documentView(text, {filename = 'record', extraActions = []} = {}) {
  const raw = String(text || '');
  let mode = 'md';
  const body = h('div', {class: 'doc-body'});
  const mdBtn = h('button', {class: 'on', type: 'button', onclick: () => setMode('md')}, '排版');
  const rawBtn = h('button', {type: 'button', onclick: () => setMode('raw')}, '原文 .md/.txt');

  const setMode = next => {
    mode = next;
    mdBtn.classList.toggle('on', mode === 'md');
    rawBtn.classList.toggle('on', mode === 'raw');
    if (mode === 'raw') {
      fill(body, h('pre', {class: 'doc-raw'}, raw));
    } else {
      fill(body, markdown(raw));
    }
  };
  setMode('md');

  return h('div', {class: 'doc-surface'},
    h('div', {class: 'doc-toolbar'},
      h('div', {class: 'seg mini'}, mdBtn, rawBtn),
      h('div', {class: 'row'},
        extraActions,
        h('button', {class: 'btn mini', type: 'button', onclick: () => copy(raw, '文档正文')}, '复制'),
        h('button', {class: 'btn mini', type: 'button', onclick: () => downloadText(`${filename}.md`, raw, 'text/markdown;charset=utf-8')}, '存为 .md'),
        h('button', {class: 'btn mini', type: 'button', onclick: () => downloadText(`${filename}.txt`, raw, 'text/plain;charset=utf-8')}, '存为 .txt'))),
    body);
}
