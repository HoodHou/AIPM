import {patch} from './api.js';
import {h} from './ui.js';
import {canWrite, session} from './parts.js';

const options = {
  tint: ['背景着色', [['neutral', '无'], ['soft', '淡'], ['strong', '浓']]],
  theme: ['明暗主题', [['system', '跟随系统'], ['light', '浅色'], ['dark', '深色']]],
  density: ['信息密度', [['normal', '标准'], ['compact', '紧凑']]],
  sidebar: ['桌面导航', [['auto', '自动'], ['labels', '图标和文字'], ['icons', '仅图标']]],
  motion: ['动效', [['subtle', '轻量'], ['off', '关闭']]],
};
const presets = [
  ['#303030', '石墨'], ['#2563eb', '海蓝'], ['#5653ab', '靛紫'],
  ['#16816f', '青绿'], ['#a33e68', '莓红'], ['#bd692d', '琥珀'],
];
const narrow = matchMedia('(max-width: 890px)');
const defaults = {
  ...Object.fromEntries(Object.entries(options).map(([key, [, choices]]) => [key, choices[0][0]])),
  accent: presets[0][0], tint: 'soft',
};
let current = {...defaults};

// 界面版本（新版 / 经典）只记在这台浏览器上：网址带 ?look=next 或 ?look=classic 可以直接指定。
const LOOKS = [['next', '新版'], ['classic', '经典']];
const LOOK_KEY = 'aipm.look';
const DEFAULT_LOOK = 'next';
const knownLook = value => LOOKS.some(([name]) => name === value);
function storedLook() {
  try {
    const asked = new URLSearchParams(location.search).get('look');
    if (knownLook(asked)) {
      localStorage.setItem(LOOK_KEY, asked);
      return asked;
    }
    const saved = localStorage.getItem(LOOK_KEY);
    return knownLook(saved) ? saved : DEFAULT_LOOK;
  } catch {
    return DEFAULT_LOOK;
  }
}
let look = storedLook();
document.documentElement.dataset.look = look;
export const currentLook = () => look;
export function setLook(value, {save = true} = {}) {
  if (!knownLook(value)) return;
  look = value;
  document.documentElement.dataset.look = look;
  if (!save) return;
  try {
    localStorage.setItem(LOOK_KEY, look);
  } catch {
    // 浏览器禁用了本地存储时仅当前会话生效。
  }
}
export const toggleLook = () => setLook(look === 'next' ? 'classic' : 'next');

const localKey = id => 'aipm.appearance.' + id;
export function readLocalAppearance(id) {
  if (!id) return {};
  try {
    const parsed = JSON.parse(localStorage.getItem(localKey(id)) || '{}');
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}
function saveLocalAppearance(id, value) {
  if (!id) return;
  try {
    localStorage.setItem(localKey(id), JSON.stringify(value));
  } catch {
    // 浏览器禁用了本地存储时仅当前会话生效。
  }
}

// 为浅色纸面和深色纸面各生成一个可读的强调色，保留原色用于背景混色和色样。
function readableInk(channels, dark) {
  const target = dark ? 255 : 0;
  for (let step = 0; step <= 20; step++) {
    const rgb = channels.map(c => Math.round(c + (target - c) * step / 20));
    const light = rgb.map(c => c / 255).map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4);
    const luminance = light[0] * .2126 + light[1] * .7152 + light[2] * .0722;
    if (dark ? luminance >= .46 : luminance <= .12) return 'rgb(' + rgb.join(' ') + ')';
  }
}

function sizeRail() {
  document.documentElement.dataset.rail = current.sidebar === 'auto' ? (narrow.matches ? 'icons' : 'labels') : current.sidebar;
}
narrow.addEventListener('change', sizeRail);

export function applyAppearance(saved = {}) {
  current = Object.fromEntries(Object.entries(options).map(([key, [, choices]]) =>
    [key, choices.some(([value]) => value === saved[key]) ? saved[key] : defaults[key]]));
  current.accent = /^#[\da-f]{6}$/i.test(saved.accent) ? saved.accent.toLowerCase() : defaults.accent;
  const root = document.documentElement;
  const channels = current.accent.slice(1).match(/../g).map(hex => parseInt(hex, 16));
  root.style.setProperty('--accent-seed', current.accent);
  root.style.setProperty('--accent-light', readableInk(channels, false));
  root.style.setProperty('--accent-dark', readableInk(channels, true));
  const data = root.dataset;
  data.palette = Math.max(...channels) === Math.min(...channels) ? 'mono' : 'color';
  data.tint = current.tint;
  data.theme = current.theme;
  data.density = current.density;
  data.motion = current.motion;
  sizeRail();
}

const prefersDark = matchMedia('(prefers-color-scheme: dark)');
export const isDark = () => current.theme === 'dark' || (current.theme === 'system' && prefersDark.matches);

// 顶栏上一键换深浅：不管现在是跟随系统还是手选的，都换到眼前相反的那一种，并记到账号上（只读账号仅记在本机浏览器）。
export async function toggleTheme() {
  const member = session.me;
  const before = {...current};
  applyAppearance({...current, theme: isDark() ? 'light' : 'dark'});
  if (!canWrite()) {
    saveLocalAppearance(member?.id, current);
    if (member) member.appearance = {...current};
    return;
  }
  try {
    const result = await patch('/me/appearance', {theme: current.theme});
    if (session.me !== member) return;
    member.appearance = result;
    applyAppearance(result);
  } catch (failure) {
    if (session.me === member) applyAppearance(before);
    throw failure;
  }
}

function paletteField() {
  const picker = h('input', {type: 'color', 'aria-label': '自定义主色'});
  const code = h('input', {
    type: 'text', class: 'accent-code', 'aria-label': '主色 HEX 值', maxLength: 7,
    spellcheck: false, autocomplete: 'off', placeholder: '#RRGGBB',
  });
  const swatches = presets.map(([hex, name]) => h('button', {
    class: 'palette-swatch', title: name,
    'aria-label': name, style: '--swatch:' + hex, onclick: () => choose(hex),
  }, h('span', {'aria-hidden': 'true'})));
  function sync() {
    picker.value = current.accent;
    code.value = current.accent.toUpperCase();
    code.setCustomValidity('');
    presets.forEach(([hex], index) => swatches[index].setAttribute('aria-pressed', String(hex === current.accent)));
  }
  function choose(hex) {
    applyAppearance({...current, accent: hex});
    sync();
  }
  picker.addEventListener('input', () => choose(picker.value));
  code.addEventListener('input', () => {
    const value = code.value.trim().replace(/^#/, '');
    if (!/^[\da-f]{6}$/i.test(value)) { code.setCustomValidity('请输入六位十六进制颜色值'); return; }
    choose('#' + value.toLowerCase());
  });
  sync();
  return {
    sync,
    field: h('fieldset', {class: 'appearance-field palette-field'}, h('legend', null, '工作区主色'),
      h('div', {class: 'palette-row'}, h('div', {class: 'palette-presets'}, swatches),
        h('div', {class: 'palette-custom'}, picker, code))),
  };
}

export function appearanceDialog() {
  const member = session.me;
  const before = {...current};
  const lookBefore = look;
  let busy = false;
  const error = h('div', {class: 'error', role: 'alert'});
  const lookField = h('fieldset', {class: 'appearance-field'}, h('legend', null, '界面'),
    h('div', {class: 'appearance-choices'}, LOOKS.map(([value, title]) =>
      h('label', null, h('input', {
        type: 'radio', name: 'look', value, checked: look === value,
        onchange: () => setLook(value, {save: false}),
      }), h('span', null, title)))));
  const palette = paletteField();
  const fields = [palette.field, ...Object.entries(options).map(([key, [label, choices]]) =>
    h('fieldset', {class: 'appearance-field'}, h('legend', null, label),
      h('div', {class: 'appearance-choices'}, choices.map(([value, title]) =>
        h('label', null, h('input', {
          type: 'radio', name: key, value, checked: current[key] === value,
          onchange: () => applyAppearance({...current, [key]: value}),
        }), h('span', null, title))))))];
  function discard() {
    if (busy) return;
    setLook(lookBefore, {save: false});
    if (session.me === member) applyAppearance(before);
    dialog.close();
  }
  const dialog = h('dialog', {
    class: 'appearance-dialog', 'aria-labelledby': 'appearance-title',
    oncancel: event => { event.preventDefault(); discard(); }, onclose: () => dialog.remove(),
  });
  const reset = h('button', {class: 'btn ghost', onclick: () => {
    setLook(DEFAULT_LOOK, {save: false});
    applyAppearance(defaults);
    palette.sync();
    for (const radio of dialog.querySelectorAll('input[type=radio]')) {
      radio.checked = radio.name === 'look' ? radio.value === look : radio.value === current[radio.name];
    }
  }}, '恢复默认');
  const cancel = h('button', {class: 'btn', onclick: discard}, '取消');
  const confirm = h('button', {class: 'btn primary', type: 'submit'}, '保存');
  dialog.append(h('form', {onsubmit: async event => {
    event.preventDefault();
    if (busy) return;
    setLook(look, {save: true});
    const changes = {...current};
    if (!canWrite()) {
      saveLocalAppearance(member?.id, changes);
      if (member) member.appearance = changes;
      dialog.close();
      return;
    }
    busy = true;
    error.textContent = '';
    for (const control of [lookField, ...fields, reset, cancel, confirm]) control.disabled = true;
    try {
      const result = await patch('/me/appearance', changes);
      if (session.me !== member) return;
      member.appearance = result;
      applyAppearance(result);
      dialog.close();
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      busy = false;
      for (const control of [lookField, ...fields, reset, cancel, confirm]) control.disabled = false;
    }
  }}, h('h2', {id: 'appearance-title'}, '界面设置'), lookField, fields, error,
  h('div', {class: 'foot'}, reset, cancel, confirm)));
  document.body.append(dialog);
  dialog.showModal();
}
