// 和平台的 JSON 接口通信。每个请求都带登录者的个人令牌，平台据此认人。

const KEY = 'aipm.token';
let held = '';
let signedOut = () => {};

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export function token() {
  try {
    return localStorage.getItem(KEY) || held;
  } catch {
    return held;
  }
}

export function remember(value) {
  held = value;
  try {
    if (value) localStorage.setItem(KEY, value);
    else localStorage.removeItem(KEY);
  } catch {
    // 浏览器禁用了本地存储时，令牌只留在这个页面里。
  }
}

export function whenSignedOut(callback) {
  signedOut = callback;
}

// 路径里的编号可能含中文或符号（成员编号、技能名），逐段转义。
export const path = (...parts) => '/' + parts.map(encodeURIComponent).join('/');

function search(query) {
  const pairs = new URLSearchParams();
  for (const [key, value] of Object.entries(query || {})) {
    for (const entry of Array.isArray(value) ? value : [value]) {
      if (entry != null && entry !== '' && entry !== false) pairs.append(key, entry);
    }
  }
  const text = pairs.toString();
  return text ? '?' + text : '';
}

function reason(data, status) {
  const detail = data && data.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail.map(entry => `${(entry.loc || []).slice(1).join('.')}：${entry.msg}`).join('；');
  }
  return `请求没有成功（${status}）`;
}

async function call(method, url, body, signal) {
  const credential = token();
  const headers = {Authorization: 'Bearer ' + credential};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let response;
  try {
    response = await fetch('/api/v1' + url, {
      method, headers, signal, body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new ApiError(0, '连不上平台，稍后再试');
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    // 没有正文或不是 JSON，下面按状态码处理。
  }
  if (response.status === 401) {
    if (credential === token()) signedOut();
    throw new ApiError(401, '令牌无效或已停用，请重新登录');
  }
  if (!response.ok) throw new ApiError(response.status, reason(data, response.status));
  return data;
}

export const get = (url, query, signal) => call('GET', url + search(query), undefined, signal);
export const post = (url, body = {}) => call('POST', url, body);
export const patch = (url, body) => call('PATCH', url, body);
export const put = (url, body) => call('PUT', url, body);
export const del = url => call('DELETE', url);

export async function getText(url, query) {
  let response;
  try {
    response = await fetch('/api/v1' + url + search(query), {
      method: 'GET', headers: {Authorization: 'Bearer ' + token()},
    });
  } catch {
    throw new ApiError(0, '连不上平台，稍后再试');
  }
  if (response.status === 401) {
    signedOut();
    throw new ApiError(401, '令牌无效或已停用，请重新登录');
  }
  const text = await response.text();
  if (!response.ok) {
    let data = null;
    try { data = JSON.parse(text); } catch { /* plain text error */ }
    throw new ApiError(response.status, reason(data, response.status));
  }
  return text;
}

export async function getBlob(url, query) {
  let response;
  try {
    response = await fetch('/api/v1' + url + search(query), {
      method: 'GET', headers: {Authorization: 'Bearer ' + token()},
    });
  } catch {
    throw new ApiError(0, '连不上平台，稍后再试');
  }
  if (response.status === 401) {
    signedOut();
    throw new ApiError(401, '令牌无效或已停用，请重新登录');
  }
  if (!response.ok) {
    let data = null;
    try { data = await response.json(); } catch { /* ignore */ }
    throw new ApiError(response.status, reason(data, response.status));
  }
  return response.blob();
}

export async function postForm(url, formData) {
  let response;
  try {
    response = await fetch('/api/v1' + url, {
      method: 'POST', headers: {Authorization: 'Bearer ' + token()}, body: formData,
    });
  } catch {
    throw new ApiError(0, '连不上平台，稍后再试');
  }
  let data = null;
  try { data = await response.json(); } catch { /* ignore */ }
  if (response.status === 401) {
    signedOut();
    throw new ApiError(401, '令牌无效或已停用，请重新登录');
  }
  if (!response.ok) throw new ApiError(response.status, reason(data, response.status));
  return data;
}
