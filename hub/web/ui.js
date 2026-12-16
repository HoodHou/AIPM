// 通用界面工具：造节点、时间、提示、对话框、复制。
// 全站不用 innerHTML：接口返回的任何文字都只当文字显示，不会被当成页面代码执行。

function append(parent, children) {
  for (const child of children) {
    if (child == null || child === false || child === true) continue;
    if (Array.isArray(child)) append(parent, child);
    else parent.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

export function h(tag, props, ...children) {
  const node = document.createElement(tag);
  if (tag === 'button') node.type = 'button'; // 表单里的普通按钮不应该顺手提交表单。
  for (const [key, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else if (key in node && key !== 'list') node[key] = value;
    else node.setAttribute(key, value === true ? '' : value);
  }
  append(node, children);
  return node;
}

export function fill(node, ...children) {
  node.replaceChildren();
  append(node, children);
  return node;
}

export function select(options, value, props) {
  const node = h('select', props, options.map(([key, label]) => h('option', {value: key}, label)));
  node.value = value ?? '';
  return node;
}

// ---- 时间

const two = number => String(number).padStart(2, '0');

export function stamp(iso) {
  if (!iso) return '';
  const moment = new Date(iso);
  const today = new Date();
  const time = `${two(moment.getHours())}:${two(moment.getMinutes())}`;
  if (moment.toDateString() === today.toDateString()) return time;
  const day = `${two(moment.getMonth() + 1)}-${two(moment.getDate())}`;
  return moment.getFullYear() === today.getFullYear() ? `${day} ${time}` : `${moment.getFullYear()}-${day}`;
}

// 带时刻的输入框只认当地时间的 YYYY-MM-DDTHH:MM：存下来的时刻换成它，读出来的再换回带时区的写法。
export const toLocalInput = iso => (iso ? fullTime(iso).replace(' ', 'T') : '');
export const fromLocalInput = value => (value ? new Date(value).toISOString() : null);

export function fullTime(iso) {
  if (!iso) return '';
  const moment = new Date(iso);
  return `${moment.getFullYear()}-${two(moment.getMonth() + 1)}-${two(moment.getDate())} ${two(moment.getHours())}:${two(moment.getMinutes())}`;
}

export function ago(iso) {
  if (!iso) return '';
  const minutes = Math.floor((Date.now() - new Date(iso).getTime()) / 60000);
  if (minutes < 1) return '刚刚';
  if (minutes < 60) return `${minutes} 分钟前`;
  if (minutes < 60 * 24) return `${Math.floor(minutes / 60)} 小时前`;
  if (minutes < 60 * 24 * 30) return `${Math.floor(minutes / 1440)} 天前`;
  return stamp(iso);
}

// 「几分钟前」这样的时间自己会走，页面不用为它重画。
export function since(iso, suffix = '', style = 'small faint') {
  return h('span', {class: `${style} nowrap`, title: fullTime(iso), 'data-at': iso, 'data-suffix': suffix}, ago(iso) + suffix);
}

setInterval(() => {
  for (const node of document.querySelectorAll('[data-at]')) {
    node.textContent = ago(node.dataset.at) + (node.dataset.suffix || '');
  }
}, 30000);

// 键帽：快捷键的提示就写在用到它的地方。
export const keycap = text => h('kbd', {class: 'key'}, text);

// 取数时先摆几条灰条占位：比一行「加载中」更像马上要出现的内容，数据到了页面也不会跳一下。
// 取得快（一两百毫秒内）时它还没显出来就被换掉了，不会闪。
export const loading = (rows = 5, titled = false) => h('div', {class: 'skeleton', role: 'status', 'aria-label': '加载中'},
  titled ? h('div', {class: 'skeleton-head'}) : null,
  Array.from({length: rows}, () => h('div', {class: 'skeleton-row'}, h('i'), h('i'), h('i'))));

// 没取到数据：说清原因，旁边给一个「重试」（retry 重新取数，返回 Promise）。
export function failed(error, retry) {
  const again = retry ? h('button', {type: 'button', class: 'btn mini', onclick: async () => {
    again.disabled = true;
    again.textContent = '重试中…';
    await retry();
  }}, '重试') : null;
  return h('div', {class: 'banner bad failed', role: 'alert'}, h('span', null, error.message || '没取到数据'), again);
}

// ---- 提示和复制

let toasts;

// action 是 {label, run}：提示上多一个按钮（比如「撤销」），带按钮的提示多留一会儿。每条提示都能手动关掉。
export function toast(message, bad = false, action = null) {
  if (!toasts) toasts = document.body.appendChild(h('div', {class: 'toasts', role: 'status'}));
  const node = h('div', {class: bad ? 'toast bad' : 'toast'},
    h('span', {class: 'toast-text'}, message),
    action ? h('button', {class: 'toast-act', onclick: () => {
      node.remove();
      action.run();
    }}, action.label) : null,
    h('button', {class: 'toast-x', 'aria-label': '关闭提示', title: '关闭', onclick: () => node.remove()}, '×'));
  toasts.append(node);
  setTimeout(() => node.remove(), action ? 8000 : bad ? 6000 : 2600);
}

export async function copy(text, what = '内容') {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // 非 HTTPS 的内网地址没有剪贴板接口，退回到选中再复制。打开的对话框之外不能获得焦点。
    const host = document.querySelector('dialog[open]') || document.body;
    const before = document.activeElement;
    const area = host.appendChild(h('textarea', {value: text, style: 'position:fixed;top:0;opacity:0'}));
    area.select();
    const done = document.execCommand('copy');
    area.remove();
    if (before?.isConnected) before.focus({preventScroll: true});
    if (!done) {
      toast('没能复制，请手动选中后复制', true);
      return;
    }
  }
  toast(`${what}已复制`);
}

export function code(text, what = '命令', {wrap = false} = {}) {
  return h('div', {class: 'codewrap'},
    h('pre', {class: wrap ? 'code wrap' : 'code'}, text),
    h('button', {class: 'btn mini', onclick: () => copy(text, what)}, '复制'));
}

// ---- 从清单里挑几项

// 打开清单让人勾选。返回选好的值，取消返回 undefined。value 里不在清单中的项照旧留着。
function choose({title, options, value}) {
  return new Promise(resolve => {
    const known = new Set(options.map(option => option.value));
    const picked = new Set(value.filter(name => known.has(name)));
    const count = h('span', {class: 'small muted grow'});
    const tally = () => {
      count.textContent = picked.size ? `已选 ${picked.size}` : '';
    };
    const rows = options.map(option => {
      const box = h('input', {type: 'checkbox', checked: picked.has(option.value), onchange: () => {
        if (box.checked) picked.add(option.value);
        else picked.delete(option.value);
        tally();
      }});
      return {
        text: [option.label, option.hint || '', ...(option.tags || [])].join(' ').toLowerCase(),
        node: h('label', {class: 'choice'}, box, h('span', {class: 'choice-text'},
          h('span', {class: 'choice-name'}, option.label, (option.tags || []).map(tag => h('span', {class: 'tag'}, tag))),
          option.hint ? h('span', {class: 'choice-hint'}, option.hint) : null)),
      };
    });
    const none = h('div', {class: 'small muted', hidden: true}, '没有匹配的');
    const search = h('input', {
      type: 'search', placeholder: '搜索', autocomplete: 'off',
      oninput: () => {
        const words = search.value.toLowerCase().split(/\s+/).filter(Boolean);
        let shown = 0;
        for (const row of rows) {
          row.node.hidden = !words.every(word => row.text.includes(word));
          if (!row.node.hidden) shown++;
        }
        none.hidden = shown > 0;
      },
      // 在搜索框里按回车不该把清单关掉。
      onkeydown: event => {
        if (event.key === 'Enter') event.preventDefault();
      },
    });
    // 取消或按 Esc 关掉时返回 undefined。已经点了「完成」的话，这一下不起作用。
    const dialog = h('dialog', {class: 'chooser', 'aria-label': title, onclose: () => {
      dialog.remove();
      resolve(undefined);
    }});
    dialog.append(h('form', {onsubmit: event => {
      event.preventDefault();
      // 原来的顺序不动，新选的排在后面。选好就交回去，不等对话框的关闭事件。
      resolve([
        ...value.filter(name => picked.has(name) || !known.has(name)),
        ...options.map(option => option.value).filter(name => picked.has(name) && !value.includes(name)),
      ]);
      dialog.close();
    }},
      h('h2', null, title),
      options.length > 6 ? search : null,
      options.length ? h('div', {class: 'choices'}, rows.map(row => row.node)) : h('div', {class: 'muted'}, '暂无'),
      none,
      h('div', {class: 'foot'}, count, h('button', {class: 'btn', onclick: () => dialog.close()}, '取消'),
        h('button', {type: 'submit', class: 'btn primary'}, '完成'))));
    tally();
    document.body.append(dialog);
    dialog.showModal();
  });
}

// 一个看起来像输入框的选择栏：选中的排在里面，点一下打开清单。options 是 {value, label, hint, tags}。
export function picker({title, options, value = []}) {
  const known = new Map(options.map(option => [option.value, option]));
  let chosen = [...value];
  const open = async () => {
    const picked = await choose({title, options, value: chosen});
    if (picked) {
      chosen = picked;
      draw();
    }
  };
  const node = h('div', {class: 'picker', tabIndex: 0, role: 'button', onclick: open, onkeydown: event => {
    if (event.target === node && (event.key === 'Enter' || event.key === ' ')) {
      event.preventDefault();
      open();
    }
  }});
  const draw = () => fill(node,
    chosen.map(name => {
      const option = known.get(name);
      return h('span', {class: option ? 'chip platform' : 'chip none', title: option ? option.hint : '已不在清单里'},
        option ? option.label : name,
        h('button', {class: 'chip-x', title: '去掉', onclick: event => {
          event.stopPropagation();
          chosen = chosen.filter(other => other !== name);
          draw();
        }}, '×'));
    }),
    h('span', {class: 'picker-add'}, chosen.length ? '+' : '选择'));
  draw();
  return {node, read: () => [...chosen]};
}

// ---- 对话框

const WORDS = /[\s,，、;；]+/;
let listNumber = 0;

function control(field) {
  if (field.node) return {node: field.node, read: field.read}; // 自带节点的项，例如会随选择变化的那几行。
  const kind = field.kind || 'text';
  const caption = h('span', null, field.label, field.hint ? h('span', {class: 'hint'}, '　' + field.hint) : null);
  if (kind === 'check') {
    const box = h('input', {type: 'checkbox', checked: !!field.value});
    return {node: h('label', {class: 'check'}, box, field.label), read: () => box.checked};
  }
  if (kind === 'picks') {
    // 用 div 不用 label：label 会把点标题也算成点里面的第一个按钮。
    const made = picker({title: field.title || field.label, options: field.options, value: field.value || []});
    return {node: h('div', {class: 'field'}, caption, made.node), read: made.read};
  }
  let input;
  let read;
  let extra = null;
  if (kind === 'area' || kind === 'lines') {
    const value = kind === 'lines' ? (field.value || []).join('\n') : field.value || '';
    input = h('textarea', {rows: field.rows || 3, value, placeholder: field.placeholder, required: field.required});
    read = kind === 'lines'
      ? () => input.value.split('\n').map(line => line.trim()).filter(Boolean)
      : () => input.value;
  } else if (kind === 'select') {
    input = select(field.options, field.value, {required: field.required});
    read = () => input.value;
  } else {
    const value = kind === 'words' ? (field.value || []).join(' ') : field.value || '';
    if (field.suggest) {
      extra = h('datalist', {id: `suggest-${++listNumber}`}, field.suggest.map(entry => h('option', {value: entry})));
    }
    input = h('input', {
      type: kind === 'date' ? 'date' : kind === 'moment' ? 'datetime-local' : 'text', value, placeholder: field.placeholder,
      required: field.required, list: extra && extra.id, autocomplete: 'off',
    });
    read = kind === 'words' ? () => input.value.split(WORDS).filter(Boolean) : () => input.value;
  }
  return {node: h('label', {class: 'field'}, caption, input, extra), read};
}

// 弹出一个表单。submit(values) 成功后关闭并返回它的结果；取消返回 undefined；失败把原因留在表单里。
// fields 里的数组表示并排的两项。
export function ask({title, intro, fields = [], submitLabel = '保存', danger = false, wide = false, submit}) {
  return new Promise(resolve => {
    let outcome;
    const controls = [];
    const build = field => {
      const made = control(field);
      controls.push([field.name, made]);
      return made.node;
    };
    const rows = fields.filter(Boolean).map(field =>
      Array.isArray(field) ? h('div', {class: 'two'}, field.filter(Boolean).map(build)) : build(field));
    const error = h('span', {class: 'error'});
    const confirm = h('button', {type: 'submit', class: danger ? 'btn danger' : 'btn primary'}, submitLabel);
    const dialog = h('dialog', {class: wide ? 'wide' : null, 'aria-label': title, onclose: () => {
      dialog.remove();
      resolve(outcome);
    }});
    dialog.append(h('form', {onsubmit: async event => {
      event.preventDefault();
      const values = Object.fromEntries(controls.map(([name, made]) => [name, made.read()]));
      confirm.disabled = true;
      error.textContent = '';
      try {
        outcome = (await submit(values)) ?? true;
        dialog.close();
      } catch (failure) {
        error.textContent = failure.message || '没有成功';
      } finally {
        confirm.disabled = false;
      }
    }},
      h('h2', null, title),
      intro ? h('p', {class: 'muted pre'}, intro) : null,
      rows,
      h('div', {class: 'foot'}, error, h('button', {class: 'btn', onclick: () => dialog.close()}, '取消'), confirm)));
    document.body.append(dialog);
    dialog.showModal();
  });
}

// 一个内容自定的对话框。返回放内容的容器。
export function panel(title) {
  const body = h('div', {class: 'stack'});
  const dialog = h('dialog', {class: 'wide', 'aria-label': title, onclose: () => dialog.remove()},
    h('div', {class: 'panel'},
      h('div', {class: 'head'}, h('h2', {class: 'grow'}, title), h('button', {class: 'btn ghost', onclick: () => dialog.close()}, '关闭')),
      body));
  document.body.append(dialog);
  dialog.showModal();
  return body;
}
