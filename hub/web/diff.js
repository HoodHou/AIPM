// 专业多文件 unified diff 解析与展示组件（支持 git diff / svn diff / 标准 --- +++ @@ 补丁）。
// 全程只造 DOM 节点、不拼 HTML，行号与符号列禁止选中，复制代码干净无行号。

import {copy, h} from './ui.js';

const GIT_HEADER = /^diff --git a\/(.+?) b\/(.+)$/;
const SVN_INDEX = /^Index:\s+(.+)$/;
const HUNK_HEADER = /^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@(.*)$/;

const STATUS_META = {
  added: ['新增', 'ok'],
  deleted: ['删除', 'bad'],
  renamed: ['重命名', 'warn'],
  modified: ['修改', 'info'],
};

function cleanPath(raw) {
  const path = String(raw || '').split('\t')[0].trim();
  if (path === '/dev/null' || path === 'dev/null') return '';
  if (path.startsWith('a/') || path.startsWith('b/')) return path.slice(2);
  return path;
}

export function looksLikeDiff(text) {
  if (!text || !String(text).trim()) return false;
  const lines = String(text).replace(/\r\n?/g, '\n').split('\n').slice(0, 200);
  let hasOld = false;
  let hasNew = false;
  for (const line of lines) {
    if (GIT_HEADER.test(line) || SVN_INDEX.test(line)) return true;
    if (line.startsWith('--- ')) hasOld = true;
    else if (line.startsWith('+++ ')) hasNew = true;
    else if (HUNK_HEADER.test(line) && (hasOld || hasNew)) return true;
  }
  return false;
}

export function downloadText(filename, text, mime = 'text/plain;charset=utf-8') {
  const blob = new Blob([String(text || '')], {type: mime});
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function parseUnifiedDiff(text) {
  const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n');
  const files = [];
  let current = null;
  let oldLine = 0;
  let newLine = 0;
  let inHunk = false;

  const pushCurrent = () => {
    if (current) files.push(current);
    current = null;
  };
  const ensureFile = (path = '(patch)', status = 'modified') => {
    if (!current) current = {path, oldPath: '', status, additions: 0, deletions: 0, rows: []};
    else if (path && (current.path === '' || current.path === '(patch)')) current.path = path;
    return current;
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (i === lines.length - 1 && line === '' && files.length + (current ? 1 : 0) > 0) break;

    const gitMatch = GIT_HEADER.exec(line);
    if (gitMatch) {
      pushCurrent();
      inHunk = false;
      current = {
        path: gitMatch[2],
        oldPath: gitMatch[1] !== gitMatch[2] ? gitMatch[1] : '',
        status: gitMatch[1] !== gitMatch[2] ? 'renamed' : 'modified',
        additions: 0,
        deletions: 0,
        rows: [],
      };
      continue;
    }
    const svnMatch = SVN_INDEX.exec(line);
    if (svnMatch) {
      pushCurrent();
      inHunk = false;
      current = {path: svnMatch[1].trim(), oldPath: '', status: 'modified', additions: 0, deletions: 0, rows: []};
      continue;
    }
    if (line.startsWith('===================================================================')) continue;
    if (line.startsWith('index ') && !inHunk) continue;
    if (line.startsWith('new file mode ')) {
      ensureFile().status = 'added';
      continue;
    }
    if (line.startsWith('deleted file mode ')) {
      ensureFile().status = 'deleted';
      continue;
    }
    if (line.startsWith('rename from ')) {
      ensureFile().oldPath = line.slice('rename from '.length).trim();
      ensureFile().status = 'renamed';
      continue;
    }
    if (line.startsWith('rename to ')) {
      ensureFile().path = line.slice('rename to '.length).trim();
      ensureFile().status = 'renamed';
      continue;
    }
    if (line.startsWith('Binary files ') && !inHunk) {
      ensureFile().rows.push({kind: 'meta', oldNum: '', newNum: '', sign: '·', text: line});
      continue;
    }
    if (line.startsWith('--- ')) {
      const oldP = cleanPath(line.slice(4));
      inHunk = false;
      if (!current || current.rows.length > 0) {
        pushCurrent();
        current = {
          path: oldP || '(patch)',
          oldPath: '',
          status: oldP ? 'modified' : 'added',
          additions: 0,
          deletions: 0,
          rows: [],
        };
      } else if (!oldP) {
        current.status = 'added';
      }
      continue;
    }
    if (line.startsWith('+++ ')) {
      const newP = cleanPath(line.slice(4));
      const entry = ensureFile(newP || '(patch)');
      if (!newP) entry.status = 'deleted';
      else entry.path = newP;
      continue;
    }
    const hunkMatch = HUNK_HEADER.exec(line);
    if (hunkMatch) {
      const entry = ensureFile();
      oldLine = Number(hunkMatch[1]);
      newLine = Number(hunkMatch[3]);
      inHunk = true;
      entry.rows.push({kind: 'hunk', oldNum: '…', newNum: '…', sign: '@@', text: line});
      continue;
    }
    if (inHunk && current) {
      if (line.startsWith('+')) {
        current.additions += 1;
        current.rows.push({kind: 'add', oldNum: '', newNum: String(newLine++), sign: '+', text: line.slice(1)});
      } else if (line.startsWith('-')) {
        current.deletions += 1;
        current.rows.push({kind: 'del', oldNum: String(oldLine++), newNum: '', sign: '-', text: line.slice(1)});
      } else if (line.startsWith('\\')) {
        current.rows.push({kind: 'meta', oldNum: '', newNum: '', sign: '\\', text: line});
      } else {
        const content = line.startsWith(' ') ? line.slice(1) : line;
        current.rows.push({kind: 'ctx', oldNum: String(oldLine++), newNum: String(newLine++), sign: ' ', text: content});
      }
    }
  }
  pushCurrent();
  const additions = files.reduce((sum, file) => sum + file.additions, 0);
  const deletions = files.reduce((sum, file) => sum + file.deletions, 0);
  return {files, additions, deletions};
}

function statPips(additions, deletions) {
  const total = additions + deletions;
  if (!total) return null;
  const slots = 5;
  const addCount = total <= slots ? additions : Math.round((additions / total) * slots);
  const delCount = total <= slots ? deletions : Math.min(slots - addCount, Math.round((deletions / total) * slots));
  const neutral = Math.max(0, slots - addCount - delCount);
  const pips = [];
  for (let i = 0; i < addCount; i++) pips.push(h('i', {class: 'pip add'}));
  for (let i = 0; i < delCount; i++) pips.push(h('i', {class: 'pip del'}));
  for (let i = 0; i < neutral; i++) pips.push(h('i', {class: 'pip'}));
  return h('span', {class: 'diff-pips', 'aria-hidden': 'true'}, pips);
}

// bare 只留改动的行，不带工具条和文件标题：给已经写着文件名和增删行数的地方用。
export function diffViewer(text, {filename = 'changes.diff', compact = false, defaultOpen = true, bare = false} = {}) {
  const raw = String(text || '').replace(/\r\n?/g, '\n');
  const parsed = parseUnifiedDiff(raw);
  if (!parsed.files.length) {
    return h('div', {class: 'diff-shell'},
      h('div', {class: 'diff-bar'},
        h('span', {class: 'small muted'}, '文本内容'),
        h('div', {class: 'row'},
          h('button', {class: 'btn mini', onclick: () => copy(raw, '内容')}, '复制'),
          h('button', {class: 'btn mini', onclick: () => downloadText(filename, raw)}, '下载'))),
      h('pre', {class: 'code'}, raw));
  }

  const fileNodes = [];
  const toggleAll = open => {
    for (const node of fileNodes) node.open = open;
  };
  const autoOpen = defaultOpen && parsed.files.length <= 8;

  for (const file of parsed.files) {
    const [statusLabel, statusTone] = STATUS_META[file.status] || STATUS_META.modified;
    const title = file.oldPath && file.oldPath !== file.path ? `${file.oldPath} → ${file.path}` : file.path;
    const rows = file.rows.map(row => h('tr', {class: `diff-row diff-${row.kind}`},
      h('td', {class: 'diff-ln', 'aria-hidden': 'true'}, row.oldNum),
      h('td', {class: 'diff-ln', 'aria-hidden': 'true'}, row.newNum),
      h('td', {class: 'diff-sign', 'aria-hidden': 'true'}, row.sign),
      h('td', {class: 'diff-code'}, row.text)));

    if (bare) {
      fileNodes.push(rows.length ? h('div', {class: 'diff-scroll'}, h('table', {class: 'diff-tbl'}, h('tbody', null, rows)))
        : h('div', {class: 'diff-empty small muted'}, '（无文本行变更）'));
      continue;
    }
    const box = h('details', {class: 'diff-file', open: autoOpen || null},
      h('summary', {class: 'diff-file-head'},
        h('span', {class: `tag ${statusTone}`}, statusLabel),
        h('span', {class: 'diff-path grow', title}, title),
        h('span', {class: 'diff-nums'},
          file.additions ? h('span', {class: 'diff-stat-add'}, `+${file.additions}`) : null,
          file.deletions ? h('span', {class: 'diff-stat-del'}, `-${file.deletions}`) : null,
          statPips(file.additions, file.deletions))),
      rows.length
        ? h('div', {class: 'diff-scroll'},
          h('table', {class: 'diff-tbl'}, h('tbody', null, rows)))
        : h('div', {class: 'diff-empty small muted'}, '（无文本行变更）'));
    fileNodes.push(box);
  }

  if (bare) return h('div', {class: 'diff-shell compact bare'}, fileNodes);
  return h('div', {class: compact ? 'diff-shell compact' : 'diff-shell'},
    h('div', {class: 'diff-bar'},
      h('div', {class: 'row'},
        h('span', {class: 'diff-summary-files'}, `${parsed.files.length} 个文件`),
        h('span', {class: 'diff-stat-add'}, `+${parsed.additions}`),
        h('span', {class: 'diff-stat-del'}, `-${parsed.deletions}`)),
      h('div', {class: 'row'},
        parsed.files.length > 1 ? h('button', {class: 'btn mini', onclick: () => toggleAll(true)}, '全部展开') : null,
        parsed.files.length > 1 ? h('button', {class: 'btn mini', onclick: () => toggleAll(false)}, '全部折叠') : null,
        h('button', {class: 'btn mini', onclick: () => copy(raw, '.diff 补丁')}, '复制 .diff'),
        h('button', {class: 'btn mini', onclick: () => downloadText(filename, raw, 'text/x-diff;charset=utf-8')}, '下载 .diff'))),
    h('div', {class: 'diff-files'}, fileNodes));
}
