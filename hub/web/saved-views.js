import {fill, h} from './ui.js';
import {icon} from './icons.js';

// 每个名称单独保存。另一个标签页新增或移除其他视图时，不会覆写整份清单。
export function savedViewsDialog(memberId, snapshot, description, apply) {
  const prefix = 'aipm.saved-view.' + encodeURIComponent(memberId) + ':';
  const list = h('div', {class: 'saved-list'});
  const name = h('input', {type: 'text', 'aria-label': '视图名称', placeholder: '视图名称', maxLength: 60,
    autocomplete: 'off', required: true});
  const notice = h('div', {class: 'saved-notice', role: 'status'});
  let removed;
  const undo = h('button', {class: 'btn ghost mini', hidden: true, onclick: () => {
    try {
      if (localStorage.getItem(removed.key) !== null) { notice.textContent = '同名视图已存在'; return; }
      localStorage.setItem(removed.key, removed.raw);
      notice.textContent = '已恢复视图'; removed = null; undo.hidden = true; draw();
    } catch { notice.textContent = '浏览器无法保存视图'; }
  }}, '撤销');
  function entries() {
    const saved = [];
    for (const key of Object.keys(localStorage).filter(k => k.startsWith(prefix))) {
      const raw = localStorage.getItem(key);
      try {
        const data = JSON.parse(raw);
        if (data?.state && typeof data.name === 'string' && typeof data.description === 'string') saved.push({...data, key, raw});
      } catch { /* 其余视图仍可打开。 */ }
    }
    return saved.sort((a, b) => b.at - a.at || a.name.localeCompare(b.name, 'zh-CN'));
  }
  function draw() {
    try {
      const saved = entries();
      fill(list, saved.length ? saved.map(view => h('div', {class: 'saved-row'},
        h('button', {class: 'saved-open', onclick: () => {
          const error = apply(view.state);
          if (error) notice.textContent = error; else dialog.close();
        }}, icon('bookmark', 15), h('span', null, h('strong', null, view.name), h('small', null, view.description))),
        h('button', {class: 'btn ghost mini', 'aria-label': '移除 ' + view.name, onclick: () => {
          try {
            localStorage.removeItem(view.key); removed = view; undo.hidden = false;
            notice.textContent = '已移除「' + view.name + '」'; draw(); undo.focus();
          } catch { notice.textContent = '浏览器未能移除视图'; }
        }}, '移除'))) : h('div', {class: 'empty'}, '暂无常用视图'));
    } catch { fill(list, h('div', {class: 'empty'}, '当前浏览器无法读取常用视图')); }
  }
  function save(event) {
    event.preventDefault();
    const title = name.value.trim();
    if (!title) { name.focus(); notice.textContent = '请输入视图名称'; return; }
    const key = prefix + title;
    try {
      if (localStorage.getItem(key) !== null) { notice.textContent = '已有同名视图'; name.focus(); return; }
      localStorage.setItem(key, JSON.stringify({name: title, description, state: snapshot, at: Date.now()}));
      name.value = ''; notice.textContent = '已保存「' + title + '」'; draw();
    } catch { notice.textContent = '浏览器未能保存视图'; }
  }
  const changed = event => { if (!event.key || event.key.startsWith(prefix)) draw(); };
  const dialog = h('dialog', {class: 'saved-views-dialog', 'aria-labelledby': 'saved-views-title',
    onclose: () => { window.removeEventListener('storage', changed); dialog.remove(); }},
    h('div', {class: 'panel'},
      h('div', {class: 'head'}, h('h2', {class: 'grow', id: 'saved-views-title'}, '常用视图'),
        h('button', {class: 'btn ghost mini', onclick: () => dialog.close()}, '关闭')),
      list,
      h('form', {class: 'save-current', onsubmit: save}, h('div', {class: 'small muted'}, description),
        h('div', {class: 'save-fields'}, name, h('button', {type: 'submit', class: 'btn primary'}, '保存当前视图'))),
      h('div', {class: 'row saved-feedback'}, notice, undo)));
  document.body.append(dialog); window.addEventListener('storage', changed);
  draw(); dialog.showModal();
}
