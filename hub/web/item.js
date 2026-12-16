// 一个工作项的全部内容，和当前登录者可以对它做的事。抽屉和单独页面共用。
// 能不能做由平台的规则决定；这里只是不把明显做不了的按钮摆出来。

import {del, get, getBlob, getText, patch, path, post, postForm} from './api.js';
import {ask, copy, failed, fill, h, loading, since, stamp, toast} from './ui.js';
import {documentView, markdown} from './md.js';
import {diffViewer, downloadText, looksLikeDiff} from './diff.js';
import {
  agentChip, canEdit, canReview, canWrite, card, count, editItem, formatRevision, hands, hooks, isContainer, itemButton, lessonList,
  loadTags, manages, memberOptions, personChip, processLine, session, skillChangeList, skillLink, statusTag,
  tagBadge, tagInputField, timeline, versionTag,
} from './parts.js';
import {applyPipeline} from './flow.js';
import {dropMenu, family, section, sectionNav} from './family.js';
import {canRaiseIssue, issueStrip, issuesOf, openIssuesOf, raiseIssue} from './issues.js';

// 和服务端的单文件上限一致：超过的文件在浏览器里就拦下，不用传完了才被拒。
const MAX_UPLOAD_BYTES = 20 * 1024 * 1024;

function oversized(files) {
  return files.filter(file => file.size > MAX_UPLOAD_BYTES);
}

function oversizeMessage(files) {
  return `单个文件最大 20 MB，这些太大了：${files.map(file => `${file.name}（${(file.size / 1024 / 1024).toFixed(1)} MB）`).join('、')}`;
}

const FACTS = [
  ['goal', '目标'], ['inputs', '输入'], ['deliverables', '交付物'], ['acceptance', '验收标准'],
  ['pipeline_notes', '流程说明'],
];
const LESSON_HINT = '下次做的人该知道什么，每行一条';
const IMAGE_URL_CACHE = new Map();

function revokeCachedImage(attId) {
  const pending = IMAGE_URL_CACHE.get(attId);
  if (!pending) return;
  IMAGE_URL_CACHE.delete(attId);
  Promise.resolve(pending).then(url => url && URL.revokeObjectURL(url)).catch(() => {});
}

export function clearImageCache() {
  for (const attId of [...IMAGE_URL_CACHE.keys()]) revokeCachedImage(attId);
}

function fetchImageUrl(attId) {
  if (!IMAGE_URL_CACHE.has(attId)) {
    const promise = getBlob(path('attachments', attId, 'download'), {inline: 1})
      .then(blob => URL.createObjectURL(blob))
      .catch(error => {
        IMAGE_URL_CACHE.delete(attId);
        throw error;
      });
    IMAGE_URL_CACHE.set(attId, promise);
  }
  return IMAGE_URL_CACHE.get(attId);
}

function openImageLightbox(att, src, onDownload) {
  const box = h('dialog', {class: 'att-lightbox', onclick: event => {
    if (event.target === box) box.close();
  }},
    h('div', {class: 'att-lightbox-bar'},
      h('div', {class: 'row grow'},
        h('strong', {class: 'att-name'}, att.filename),
        h('span', {class: 'small faint num'}, `#${att.id}`),
        att.note ? h('span', {class: 'small muted'}, '· ' + att.note) : null),
      h('div', {class: 'row'},
        h('button', {class: 'btn mini', type: 'button', onclick: onDownload}, '下载原图'),
        h('button', {class: 'btn mini', type: 'button', onclick: () => box.close()}, '关闭'))),
    h('div', {class: 'att-lightbox-stage'},
      h('img', {src, alt: att.filename})));
  box.addEventListener('close', () => box.remove());
  document.body.append(box);
  box.showModal();
}

// 视频不整段下载：先领一张短时播放地址交给 <video>，由浏览器按 Range 分段取，所以能拖进度条。
// 地址十五分钟过期，播到一半失效时重新领一张，从原位置接着播。
function openVideoLightbox(att, onDownload) {
  const video = h('video', {controls: true, playsinline: true, preload: 'metadata'});
  const stage = h('div', {class: 'att-lightbox-stage'}, h('span', {class: 'small muted'}, '视频加载中…'));
  let retries = 0;
  let closed = false;
  let expiresAt = 0;
  let lastTime = 0;  // 出错时浏览器可能已经把 currentTime 清零，所以自己记着播到哪了
  const giveUp = message => fill(stage, h('div', {class: 'stack att-video-failed'},
    h('span', {class: 'small bad'}, message),
    h('button', {class: 'btn mini', type: 'button', onclick: onDownload}, '下载视频')));
  async function load(resumeAt = 0) {
    try {
      const ticket = await post(path('attachments', att.id, 'play'), {});
      if (closed) return;
      expiresAt = Date.now() + (ticket.expires_in - 5) * 1000;
      video.src = ticket.url;
      if (resumeAt > 0) {
        video.addEventListener('loadedmetadata', () => { video.currentTime = resumeAt; }, {once: true});
      }
      fill(stage, video);
      video.play().catch(() => {});  // 浏览器不让自动播放时，等人自己点
    } catch (error) {
      if (!closed) giveUp(error.message || '视频加载失败');
    }
  }
  video.addEventListener('playing', () => { retries = 0; });
  video.addEventListener('timeupdate', () => { if (video.currentTime > 0) lastTime = video.currentTime; });
  video.addEventListener('error', () => {
    if (closed) return;
    const code = video.error && video.error.code;
    // 地址过期了，或者取数据中途失败（代码 2），值得重领一次；地址还有效却解不了码（3、4），重试没有用。
    if ((code === 2 || Date.now() >= expiresAt) && retries < 2) {
      retries += 1;
      load(lastTime);
    } else {
      giveUp(code === 2 ? '视频加载中断，请关闭后重试或下载查看' : '这个浏览器播不了该视频的编码，请下载后查看');
    }
  });
  const box = h('dialog', {class: 'att-lightbox att-lightbox-video', onclick: event => {
    if (event.target === box) box.close();
  }},
    h('div', {class: 'att-lightbox-bar'},
      h('div', {class: 'row grow'},
        h('strong', {class: 'att-name'}, att.filename),
        h('span', {class: 'small faint num'}, `#${att.id}`),
        att.note ? h('span', {class: 'small muted'}, '· ' + att.note) : null),
      h('div', {class: 'row'},
        h('button', {class: 'btn mini', type: 'button', onclick: onDownload}, '下载视频'),
        h('button', {class: 'btn mini', type: 'button', onclick: () => box.close()}, '关闭'))),
    stage);
  box.addEventListener('close', () => {
    closed = true;
    video.pause();
    video.removeAttribute('src');
    video.load();  // 让浏览器放掉还在取的分段
    box.remove();
  });
  document.body.append(box);
  box.showModal();
  load();
}

function stampName(ext = 'png') {
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  return `screenshot-${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}.${ext}`;
}

// 子项之间有先后（按管线生成，或者互相等）时，才值得画成一串。
export function itemView(id, {loaded = null} = {}) {
  const node = h('div', {class: 'stack'}, loading(5, true));
  // 留言框不随刷新重建，写到一半的话不会丢。
  const remark = h('textarea', {rows: 2, placeholder: '留言', 'aria-label': '留言'});
  let serial = 0;
  let shown = '';

  async function refresh(quiet = false) {
    const turn = ++serial;
    try {
      const item = await get(path('items', id));
      const text = JSON.stringify(item);
      if (turn !== serial || (quiet && text === shown)) return; // 没有变化就不重画，正在看的位置和选中的文字都留着。
      shown = text;
      hooks.seen({kind: 'item', id: item.id, title: item.title});
      fill(node, draw(item));
      if (loaded) loaded(item);
    } catch (error) {
      if (turn === serial && !(quiet && shown)) fill(node, failed(error, () => refresh()));
    }
  }

  // 直接执行的动作：做完说一声，成败都重新取数。
  async function run(request, done) {
    try {
      await request();
      if (done) toast(done);
    } catch (error) {
      toast(error.message, true);
    }
    hooks.changed();
  }

  // 先弹表单的动作。
  async function form(options) {
    if (await ask(options)) hooks.changed();
  }

  function canUploadAttachment(item) {
    if (!canWrite() || ['live', 'dropped'].includes(item.status) || isContainer(item)) return false;
    const me = session.me.id;
    return manages() || !item.assignee || item.assignee.id === me
      || (item.claim && item.claim.member.id === me)
      || (item.created_by && item.created_by.id === me);
  }

  function actions(item) {
    if (!canWrite()) return [];
    const base = path('items', item.id);
    const me = session.me.id;
    const boss = manages();
    const mine = item.assignee && item.assignee.id === me;
    const holding = item.claim && item.claim.member.id === me;
    const closed = item.status === 'live' || item.status === 'dropped';
    const container = isContainer(item);
    const buttons = [];
    const add = (label, onclick, style = '', {minor = false} = {}) => {
      const btn = h('button', {class: `btn ${style}`.trim(), onclick}, label);
      if (minor) btn.dataset.minor = '1';
      buttons.push(btn);
    };
    const because = (title, verb, {required = false, danger = false, intro} = {}) => () => form({
      title: `${title} ${item.id}`, intro, danger, submitLabel: title,
      fields: [{name: 'reason', label: '原因', kind: 'area', required}],
      submit: values => post(`${base}/${verb}`, {reason: values.reason}),
    });

    if (item.status === 'draft' && boss) {
      add('确认草案', () => run(() => post(`${base}/confirm`), '已确认'), 'primary');
    }
    if (item.status === 'todo' && (!item.assignee || mine) && !container) {
      add(item.returned ? '认领返工' : '我来做', () => run(() => post(`${base}/claim`), '已认领'), 'primary');
    }
    if (item.status === 'doing' && holding) {
      add(item.returned ? '补充交付' : '交付', () => form({
        title: `交付 ${item.id}`, submitLabel: '交付', wide: true,
        fields: [
          {name: 'summary', label: '交付结论', kind: 'area', rows: 5, required: true,
            placeholder: '推荐 Markdown：结论、关键改动、验证结果'},
          {name: 'changes', label: '改动说明', kind: 'area', rows: 3},
          {name: 'diff', label: '代码补丁 .diff（可选）', kind: 'area', rows: 5,
            placeholder: '粘贴 git diff / svn diff，也可点击顶部「上传 .diff」或通过远端 curl 上传'},
          {name: 'revisions', label: '提交修订号 / Commit', hint: '可之后补登', kind: 'words',
            placeholder: session.platform?.vcs === 'git' ? 'a1b2c3d e4f5a6b' : 'a1b2c3d 或 r48213'},
          {name: 'lessons', label: '经验', hint: LESSON_HINT, kind: 'lines', rows: 2},
        ],
        submit: values => post(`${base}/submit`, values),
      }), 'primary');
      add('上报进度', () => form({
        title: `上报 ${item.id} 的进度`, submitLabel: '上报',
        fields: [
          {name: 'note', label: '进度', kind: 'area', rows: 4, required: true},
          {name: 'diff', label: '阶段 .diff 补丁（可选）', kind: 'area', rows: 4,
            placeholder: '可选：附带当前工作区 git diff / svn diff 方便其他人接手'},
        ],
        submit: values => post(`${base}/progress`, {note: values.note, diff: values.diff || ''}),
      }));
      if (item.blocker) {
        add('解除阻塞', () => run(() => post(`${base}/progress`, {blocker: ''}), '阻塞已解除'));
      } else {
        add('上报阻塞', () => form({
          title: `上报 ${item.id} 的阻塞`, submitLabel: '上报阻塞',
          fields: [{name: 'blocker', label: '卡在哪里', kind: 'area', required: true}],
          submit: values => post(`${base}/progress`, {blocker: values.blocker}),
        }));
      }
    }
    if (item.status === 'doing' && (holding || boss) && !container) {
      add('释放认领', because('释放认领', 'unclaim'));
    }
    // 做不下去直接转给别人，不用等管理者；接手的人认领时先读到这份交接说明。
    const handing = (item.status === 'doing' && (holding || boss)) || (item.status === 'todo' && (mine || boss));
    if (handing && !container) {
      const current = item.claim ? item.claim.member.id : item.assignee && item.assignee.id;
      add('转交', () => form({
        title: `转交 ${item.id}`, submitLabel: '转交',
        fields: [
          {name: 'to', label: '转给', kind: 'select', required: true,
            options: [['', '选一位成员'], ...memberOptions().filter(([id]) => id !== current)]},
          {name: 'note', label: '交接说明', kind: 'area', rows: 6, required: true,
            placeholder: '推荐 Markdown：做到哪了、改了哪些文件、提交了哪些修订号、没提交的改动在哪、还剩什么'},
          {name: 'diff', label: '附带 .diff 补丁（可选）', kind: 'area', rows: 5,
            placeholder: '粘贴 git diff / svn diff，接手的成员或 Agent 可直接查看和下载'},
        ],
        submit: values => post(`${base}/hand-over`, {to: values.to, note: values.note, diff: values.diff || ''}),
      }));
    }
    // 管理者在网页上可以手动审核工作项（包含自己交付的，动态里会标出“自审”）。
    // 点了审核员的，只有其中一位（或管理员代审）看得到这两个按钮。
    if (item.status === 'reviewing' && canReview(item)) {
      add('退回修改', because('退回', 'reject', {required: true, danger: true}), 'review-return');
    }
    // 功能还有别的毛病、又不是这张单子没做对：不退回，另提一张挂在它下面的问题单。已通过的也可以补提。
    if (canRaiseIssue(item)) {
      add('提问题', async () => {
        if (await raiseIssue(item)) hooks.changed();
      }, 'review-issue');
    }
    if (item.status === 'reviewing' && canReview(item)) {
      const unsolved = openIssuesOf(item);
      add('通过验收', () => form({
        title: `通过 ${item.id}`, submitLabel: '通过',
        intro: unsolved.length ? `还有 ${unsolved.length} 个问题没解决：${unsolved.map(issue => issue.id).join('、')}。通过不影响它们。` : undefined,
        fields: [{name: 'note', label: '审核意见', kind: 'area'}],
        submit: values => post(`${base}/approve`, {note: values.note}),
      }), 'primary');
    }
    if (item.status === 'done' && boss && !container) {
      if (item.selected) add('移出发布清单', () => run(() => post(`${base}/unselect`)));
      else add('勾进发布清单', () => run(() => post(`${base}/select`), '已勾进发布清单'), 'primary');
    }
    if (['shelved', 'dropped', 'done'].includes(item.status) && boss && !(container && item.status === 'done')) {
      const passed = item.status === 'done';
      add('重新打开', because('重新打开', 'reopen', {required: passed}), passed ? '' : 'primary');
    }
    if (['doing', 'reviewing', 'done'].includes(item.status) && (mine || boss) && !container) {
      add('登记修订号', () => form({
        title: `登记 ${item.id} 的提交修订号`, submitLabel: '登记',
        fields: [{name: 'revisions', label: '修订号 / Commit 哈希', kind: 'words', required: true,
          placeholder: session.platform?.vcs === 'git' ? 'a1b2c3d e4f5a6b' : 'a1b2c3d 或 r48213'}],
        submit: values => post(`${base}/revisions`, values),
      }), '', {minor: true});
    }
    if (canUploadAttachment(item)) {
      add('上传附件', () => uploadAttachmentDialog(item), '', {minor: true});
    }
    // 开工以后，做的人和管理者随时可以记经验。上级工作项上记的算整条管线的。
    if (!['draft', 'todo', 'shelved', 'dropped'].includes(item.status) && (mine || holding || boss)) {
      add('记经验', () => form({
        title: `${item.id} 的经验`, submitLabel: '记下',
        fields: [{name: 'lessons', label: '经验', hint: LESSON_HINT, kind: 'lines', required: true}],
        submit: values => post(`${base}/lessons`, {lessons: values.lessons}),
      }), '', {minor: true});
    }
    if (canEdit(item)) {
      add('编辑', async () => {
        if (await editItem(item)) hooks.changed();
      });
    } else if (mine && ['todo', 'doing'].includes(item.status)) {
      // 别人建的、派给自己的工作项，内容改不了，哪天开始可以自己排。
      add('开始日期', () => form({
        title: `${item.id} 的开始日期`, submitLabel: '保存',
        fields: [{name: 'starts_on', label: '开始日期', kind: 'date', value: item.starts_on || ''}],
        submit: values => patch(base, {starts_on: values.starts_on || null}),
      }));
    }
    // 拆子项和套用管线：管理者、创建它的人和它的执行者都可以。派给别人的部分会先成为草案。
    const own = boss || mine || (item.created_by && item.created_by.id === me);
    if (!closed && own) {
      add('添加子项', async () => {
        if (await editItem(null, {parent: item.id, version: item.version ? item.version.id : ''})) hooks.changed();
      }, '', {minor: true});
      if (!item.pipeline) {
        add('套用管线', async () => {
          if (await applyPipeline(item)) hooks.changed();
        }, '', {minor: true});
      }
    }
    // 按管线分步的工作项：搁置或放弃它，会带上还没做完的步骤，动手前说一声。
    const along = verb => (container ? `还没做完的步骤会一起${verb}。` : undefined);
    if (boss && !['live', 'shelved', 'dropped'].includes(item.status)) {
      add('搁置', because('搁置', 'shelve', {required: true, intro: along('搁置')}), 'ghost', {minor: true});
    }
    if (boss && !closed) {
      add('放弃', because('放弃', 'drop', {required: true, danger: true, intro: along('放弃')}), 'ghost danger', {minor: true});
    }
    return buttons;
  }

  function brief(item, compared) {
    const rows = FACTS.filter(([key]) => item[key] && !(compared && key === 'acceptance'))
      .map(([key, name]) => [h('dt', null, name), h('dd', null, markdown(item[key]))]);
    if (!compared && item.checks.length) {
      rows.push([h('dt', null, '检查项'), h('dd', null, h('ul', {class: 'checks'}, item.checks.map(check => h('li', null, check))))]);
    }
    if (item.skills.length) {
      rows.push([h('dt', null, '适用技能'), h('dd', null, h('div', {class: 'row'}, item.skills.map(skill => skill.available
        ? h('a', {class: 'chip platform', href: '#/skills/' + encodeURIComponent(skill.name), title: skill.description}, skill.name)
        : h('span', {class: 'chip none', title: '技能库里没有这个技能'}, skill.name + '（缺失）'))))]);
    }
    // 该读还没读的：技能包的开工必读，或者改动的文件归它管。平台没升级时没有这一项。
    if ((item.skill_gaps || []).length) {
      rows.push([h('dt', null, '还没读的技能'), h('dd', null, h('div', {class: 'row'}, item.skill_gaps.map(gap =>
        h('a', {class: 'chip none', href: '#/skills/' + encodeURIComponent(gap.skill),
          title: gap.why === 'pack' ? (gap.skill === gap.pack ? '工作项选的技能包' : `技能包 ${gap.pack} 的开工必读`)
            : `改动里有它管的文件：${(gap.files || []).join('、')}`}, gap.skill))),
        h('div', {class: 'small muted'}, '按技能包或改动的文件该读，这项工作还没有读取记录。'))]);
    }
    return rows.length ? card('工作说明', h('dl', {class: 'facts'}, rows)) : null;
  }

  function formatBytes(bytes) {
    if (!bytes) return '0 B';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function expiryBadge(att) {
    if (att.expired) return h('span', {class: 'tag bad att-expiry'}, '已过期清理');
    if (!att.expires_at) {
      return h('span', {
        class: 'tag att-expiry',
        title: `任务未归档期间长期保留；完成/上线/放弃归档后保留 ${att.retention_days || 7} 天自动清理`,
      }, '归档后保留 7 天');
    }
    const leftMs = new Date(att.expires_at).getTime() - Date.now();
    const leftDays = Math.max(0, Math.ceil(leftMs / 86400000));
    const label = leftDays <= 1 ? '即将过期（<1天）' : `约 ${leftDays} 天后过期`;
    return h('span', {
      class: `tag ${leftDays <= 2 ? 'warn' : 'info'} att-expiry`,
      title: `自动清理时间：${stamp(att.expires_at)}`,
    }, label);
  }

  async function downloadAttachment(att) {
    try {
      const blob = await getBlob(path('attachments', att.id, 'download'));
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = att.filename;
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1500);
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function uploadFilesBatch(item, fileList, {note = '', kind = 'auto', customName = ''} = {}) {
    const base = path('items', item.id);
    const files = [...fileList];
    const tooBig = oversized(files);
    if (tooBig.length) throw new Error(oversizeMessage(tooBig));
    const results = [];
    for (let i = 0; i < files.length; i++) {
      const file = files[i];
      const name = files.length === 1 && customName ? customName : (file.name || stampName('png'));
      const fd = new FormData();
      fd.append('file', file, name);
      fd.append('filename', name);
      if (note) fd.append('note', note);
      if (kind && kind !== 'auto') fd.append('kind', kind);
      results.push(await postForm(`${base}/attachments`, fd));
    }
    return results;
  }

  async function uploadAttachmentDialog(item) {
    const base = path('items', item.id);
    let queued = [];
    const previewUrls = [];
    const nameInput = h('input', {type: 'text', placeholder: `${item.id}-screenshot.png / ${item.id}.diff / ${item.id}.md`});
    const kindSelect = h('select', null,
      h('option', {value: 'auto'}, '自动识别（推荐）'),
      h('option', {value: 'image'}, '图片（PNG / JPG / WebP / GIF）'),
      h('option', {value: 'diff'}, '.diff / .patch 代码补丁'),
      h('option', {value: 'markdown'}, '.md / .markdown 文档'),
      h('option', {value: 'text'}, '纯文本 / 日志 / JSON'),
      h('option', {value: 'binary'}, '其他文件（PDF / ZIP / Excel 等）'));
    const area = h('textarea', {
      rows: 7, class: 'mono-input',
      placeholder: '也可直接粘贴 .diff / .md / 日志文本；若已选择或粘贴图片/文件，则直接上传文件…',
    });
    const queueBox = h('div', {class: 'att-queue'});
    const dropHint = h('span', {class: 'small muted'},
      '支持图片（PNG/JPG/GIF/WebP）、.diff、.md、PDF、ZIP、Excel 等任意文件（单文件最大 20 MB）；支持多选、拖拽或直接 Ctrl+V / Cmd+V 粘贴截图');

    function renderQueue() {
      for (const u of previewUrls.splice(0)) URL.revokeObjectURL(u);
      if (!queued.length) {
        fill(queueBox, null);
        return;
      }
      if (queued.length === 1 && !nameInput.value.trim()) nameInput.value = queued[0].name;
      fill(queueBox, queued.map((file, idx) => {
        const isImg = (file.type || '').startsWith('image/') || /\.(png|jpe?g|gif|webp|bmp|avif)$/i.test(file.name);
        let thumb = null;
        if (isImg) {
          const url = URL.createObjectURL(file);
          previewUrls.push(url);
          thumb = h('img', {class: 'att-queue-thumb', src: url, alt: file.name});
        }
        return h('div', {class: 'att-queue-chip'},
          thumb,
          h('span', {class: 'att-queue-name'}, file.name),
          h('span', {class: 'small faint num'}, formatBytes(file.size)),
          h('button', {
            class: 'btn mini ghost', type: 'button',
            onclick: () => {
              queued.splice(idx, 1);
              renderQueue();
            },
          }, '×'));
      }));
    }

    async function addFiles(list) {
      const picked = [...list].filter(Boolean);
      const tooBig = oversized(picked);
      if (tooBig.length) toast(oversizeMessage(tooBig), true);
      const incoming = picked.filter(file => !tooBig.includes(file));
      if (!incoming.length) return;
      for (const file of incoming) {
        const named = file.name && file.name !== 'image.png'
          ? file
          : new File([file], stampName((file.type || 'image/png').split('/')[1] || 'png'), {type: file.type || 'image/png'});
        queued.push(named);
      }
      if (queued.length === 1) {
        nameInput.value = queued[0].name;
        if (queued[0].size <= 256 * 1024 && /\.(diff|patch|md|markdown|txt|log|json|ya?ml|xml|cs|lua|erl|py|js|ts|css|html)$/i.test(queued[0].name)) {
          area.value = await queued[0].text();
        }
      }
      renderQueue();
    }

    const filePicker = h('input', {
      type: 'file', multiple: true,
      onchange: () => addFiles(filePicker.files || []),
    });
    const dropZone = h('div', {
      class: 'diff-upload-drop stack tight',
      ondragover: event => {
        event.preventDefault();
        dropZone.classList.add('att-drop-active');
      },
      ondragleave: () => dropZone.classList.remove('att-drop-active'),
      ondrop: event => {
        event.preventDefault();
        dropZone.classList.remove('att-drop-active');
        if (event.dataTransfer && event.dataTransfer.files) addFiles(event.dataTransfer.files);
      },
    }, filePicker, dropHint, queueBox);

    const onPaste = event => {
      const items = event.clipboardData && event.clipboardData.items;
      if (!items) return;
      const files = [];
      for (const entry of items) {
        if (entry.kind === 'file') {
          const f = entry.getAsFile();
          if (f) files.push(f);
        }
      }
      if (files.length) {
        event.preventDefault();
        addFiles(files);
        toast(`已从剪贴板加入 ${files.length} 个文件`);
      }
    };
    window.addEventListener('paste', onPaste);

    const remoteCmd = `curl -X POST -H "Authorization: Bearer <令牌>" -F "file=@screenshot.png" -F "note=界面截图" "${location.origin}/api/v1/items/${item.id}/attachments"`;
    const fileField = {
      name: '_file',
      node: h('div', {class: 'field'},
        h('span', null, '选择 / 拖拽 / 粘贴图片或文件', h('span', {class: 'hint'}, '　支持多文件与 Ctrl+V 贴图')),
        dropZone),
      read: () => null,
    };
    const nameField = {
      name: 'filename',
      node: h('label', {class: 'field'}, h('span', null, '文件名（单文件或粘贴文本时生效）'), nameInput),
      read: () => nameInput.value.trim(),
    };
    const kindField = {
      name: 'kind',
      node: h('label', {class: 'field'}, h('span', null, '类型'), kindSelect),
      read: () => kindSelect.value,
    };
    const contentField = {
      name: 'content',
      node: h('label', {class: 'field'}, h('span', null, '文本内容（未选文件时直接粘贴 .diff / .md / 日志）'), area),
      read: () => area.value,
    };
    const tipField = {
      name: '_tip',
      node: h('div', {class: 'diff-remote-tip'},
        h('div', {class: 'row small muted'},
          h('span', {class: 'grow'}, 'Agent 可通过 MCP upload_attachment 上传：截图、录屏填本机路径 path，由本机接入程序直接读文件（最大 20 MB）。命令行也支持远端上传（归档后保留 7 天）：'),
          h('button', {class: 'btn mini', type: 'button', onclick: () => copy(remoteCmd, '远端上传命令')}, '复制 curl')),
        h('pre', {class: 'code'}, remoteCmd)),
      read: () => null,
    };
    let saved = null;
    try {
      saved = await ask({
        title: `上传 ${item.id} 附件（图片 / .diff / .md / 任意文件）`, submitLabel: '上传附件', wide: true,
        fields: [
          fileField,
          nameField,
          kindField,
          {name: 'note', label: '传达说明', placeholder: '一句话说明这张图或文件要传达的关键信息'},
          contentField,
          tipField,
        ],
        submit: async values => {
          if (queued.length) {
            return uploadFilesBatch(item, queued, {
              note: values.note || '',
              kind: values.kind || 'auto',
              customName: values.filename || '',
            });
          }
          const filename = values.filename || (values.kind === 'diff' ? `${item.id}.diff` : values.kind === 'markdown' ? `${item.id}.md` : `${item.id}.txt`);
          if (!values.content || !values.content.trim()) throw new Error('请选择/拖拽/粘贴图片或文件，或在下方填写正文');
          return [await post(`${base}/attachments`, {
            filename,
            content: values.content,
            encoding: 'utf-8',
            note: values.note || '',
            kind: values.kind || 'auto',
          })];
        },
      });
    } finally {
      window.removeEventListener('paste', onPaste);
      for (const u of previewUrls.splice(0)) URL.revokeObjectURL(u);
    }
    if (saved) {
      const n = Array.isArray(saved) ? saved.length : 1;
      toast(n > 1 ? `已上传 ${n} 个附件` : `已上传附件 ${(saved[0] && saved[0].filename) || ''}`);
      hooks.changed();
    }
  }

  function fileBadgeLabel(att) {
    if (att.kind === 'diff') return '.diff';
    if (att.kind === 'markdown') return '.md';
    if (att.kind === 'text') return '.txt';
    if (att.kind === 'image') return '图片';
    const ext = (att.filename.match(/\.([a-z0-9]+)$/i) || [])[1];
    return ext ? '.' + ext.toLowerCase() : '文件';
  }

  async function deleteAttachmentWithConfirm(att, label) {
    const done = await ask({
      title: `删除${label}`,
      intro: `确定删除${label}「${att.filename}」？删除后无法恢复。`,
      submitLabel: '删除', danger: true,
      submit: () => del(path('attachments', att.id)),
    });
    if (!done) return;
    if (att.kind === 'image') revokeCachedImage(att.id);
    toast(`已删除${label}`);
    hooks.changed();
  }

  function imageTile(item, att) {
    const me = session.me.id;
    const canDelete = canWrite() && item.status !== 'live' && (manages() || (att.by && att.by.id === me));
    const stage = h('div', {class: 'att-thumb-stage'}, h('span', {class: 'small muted'}, '图片加载中…'));
    let loadedUrl = '';
    fetchImageUrl(att.id).then(url => {
      loadedUrl = url;
      const img = h('img', {class: 'att-thumb', src: url, alt: att.filename, loading: 'lazy'});
      const trigger = h('button', {
        class: 'att-thumb-btn', type: 'button', title: '点击查看大图',
        onclick: () => openImageLightbox(att, url, () => downloadAttachment(att)),
      }, img);
      fill(stage, trigger);
    }).catch(error => {
      fill(stage, h('span', {class: 'small bad'}, error.message || '图片加载失败'));
    });

    return h('figure', {class: 'att-tile'},
      stage,
      h('figcaption', {class: 'att-tile-foot stack tight'},
        h('div', {class: 'row'},
          h('strong', {class: 'att-name grow', title: att.filename}, att.filename),
          h('span', {class: 'small faint num'}, formatBytes(att.size_bytes))),
        att.note ? h('div', {class: 'small att-note'}, att.note) : null,
        h('div', {class: 'row small muted'},
          personChip(att.by),
          att.agent ? agentChip(att.agent) : null,
          since(att.created_at, '上传', 'small faint')),
        h('div', {class: 'row'},
          expiryBadge(att),
          h('span', {class: 'grow'}),
          h('button', {
            class: 'btn mini', type: 'button',
            onclick: () => loadedUrl && openImageLightbox(att, loadedUrl, () => downloadAttachment(att)),
          }, '大图'),
          h('button', {class: 'btn mini', type: 'button', onclick: () => downloadAttachment(att)}, '下载'),
          canDelete
            ? h('button', {
              class: 'btn mini ghost', type: 'button',
              onclick: () => deleteAttachmentWithConfirm(att, '图片'),
            }, '删除')
            : null)));
  }

  function videoTile(item, att) {
    const me = session.me.id;
    const canDelete = canWrite() && item.status !== 'live' && (manages() || (att.by && att.by.id === me));
    const open = () => openVideoLightbox(att, () => downloadAttachment(att));
    return h('figure', {class: 'att-tile'},
      h('div', {class: 'att-thumb-stage'},
        h('button', {class: 'att-thumb-btn att-video-btn', type: 'button', title: '点击播放', onclick: open},
          h('span', {class: 'att-play', 'aria-hidden': 'true'}),
          h('span', {class: 'small'}, '点击播放'))),
      h('figcaption', {class: 'att-tile-foot stack tight'},
        h('div', {class: 'row'},
          h('strong', {class: 'att-name grow', title: att.filename}, att.filename),
          h('span', {class: 'small faint num'}, formatBytes(att.size_bytes))),
        att.note ? h('div', {class: 'small att-note'}, att.note) : null,
        h('div', {class: 'row small muted'},
          personChip(att.by),
          att.agent ? agentChip(att.agent) : null,
          since(att.created_at, '上传', 'small faint')),
        h('div', {class: 'row'},
          expiryBadge(att),
          h('span', {class: 'grow'}),
          h('button', {class: 'btn mini', type: 'button', onclick: open}, '播放'),
          h('button', {class: 'btn mini', type: 'button', onclick: () => downloadAttachment(att)}, '下载'),
          canDelete
            ? h('button', {
              class: 'btn mini ghost', type: 'button',
              onclick: () => deleteAttachmentWithConfirm(att, '视频'),
            }, '删除')
            : null)));
  }

  function attachmentRow(item, att) {
    const me = session.me.id;
    const canDelete = canWrite() && item.status !== 'live' && (manages() || (att.by && att.by.id === me));
    const stats = att.meta && att.meta.diff_stats;
    const previewBox = h('div', {class: 'att-preview', hidden: true});
    let loaded = false;
    const toggleBtn = h('button', {
      class: 'btn mini', type: 'button',
      onclick: async () => {
        if (!previewBox.hidden) {
          previewBox.hidden = true;
          toggleBtn.textContent = '预览';
          return;
        }
        previewBox.hidden = false;
        toggleBtn.textContent = '收起';
        if (loaded) return;
        fill(previewBox, h('div', {class: 'small muted'}, '加载中…'));
        try {
          const data = await get(path('attachments', att.id));
          if (data.binary) {
            fill(previewBox, h('div', {class: 'small muted'}, '该文件为二进制附件，请点击「下载」查看。'));
          } else if (data.kind === 'diff') {
            fill(previewBox,
              diffViewer(data.content || '', {filename: data.filename, defaultOpen: true}),
              data.truncated ? h('div', {class: 'small muted'}, `仅展示前 ${data.end_line} / ${data.total_lines} 行，完整内容请下载查看。`) : null);
          } else if (data.kind === 'markdown') {
            fill(previewBox,
              documentView(data.content || '', {filename: data.filename.replace(/\.(md|markdown)$/i, '')}),
              data.truncated ? h('div', {class: 'small muted'}, `仅展示前 ${data.end_line} / ${data.total_lines} 行，完整内容请下载查看。`) : null);
          } else {
            fill(previewBox,
              h('div', {class: 'doc-surface'},
                h('div', {class: 'doc-toolbar'},
                  h('span', {class: 'small muted'}, `${data.filename} · ${data.total_lines || 0} 行`),
                  h('div', {class: 'row'},
                    h('button', {class: 'btn mini', type: 'button', onclick: () => copy(data.content || '', data.filename)}, '复制'))),
                h('pre', {class: 'doc-raw'}, data.content || '')),
              data.truncated ? h('div', {class: 'small muted'}, `仅展示前 ${data.end_line} / ${data.total_lines} 行，完整内容请下载查看。`) : null);
          }
          loaded = true;
        } catch (error) {
          fill(previewBox, h('div', {class: 'banner bad'}, error.message));
        }
      },
    }, '预览');

    return h('div', {class: 'att-row'},
      h('div', {class: 'att-head row'},
        h('span', {class: `tag att-kind att-kind-${att.kind}`}, fileBadgeLabel(att)),
        h('strong', {class: 'att-name'}, att.filename),
        h('span', {class: 'small faint num'}, `#${att.id}`),
        h('span', {class: 'small muted num'}, formatBytes(att.size_bytes)),
        stats && stats.file_count
          ? h('span', {class: 'diff-summary-nums small'},
            h('span', {class: 'muted'}, `${stats.file_count} 文件`),
            h('span', {class: 'diff-stat-add'}, `+${stats.additions || 0}`),
            h('span', {class: 'diff-stat-del'}, `-${stats.deletions || 0}`))
          : null,
        h('span', {class: 'grow'}),
        expiryBadge(att),
        att.kind !== 'binary' ? toggleBtn : null,
        h('button', {class: 'btn mini', type: 'button', onclick: () => downloadAttachment(att)}, '下载'),
        canDelete
          ? h('button', {
            class: 'btn mini ghost', type: 'button',
            onclick: () => deleteAttachmentWithConfirm(att, '附件'),
          }, '删除')
          : null),
      h('div', {class: 'att-meta row small muted'},
        personChip(att.by),
        att.agent ? agentChip(att.agent) : null,
        since(att.created_at, '上传', 'small faint'),
        att.note ? h('span', {class: 'att-note'}, '· ' + att.note) : null),
      previewBox);
  }

  function attachmentsCard(item) {
    const list = item.attachments || [];
    const canUpload = canUploadAttachment(item);
    if (!list.length && !canUpload) return null;
    const images = list.filter(att => att.kind === 'image');
    const videos = list.filter(att => att.playable);
    const files = list.filter(att => att.kind !== 'image' && !att.playable);
    const section = h('section', {class: 'card att-card'},
      h('div', {class: 'card-title row'},
        h('span', null, '附件与图片'),
        list.length ? count(list.length) : null,
        h('span', {class: 'small faint grow'}, '归档后保留 7 天自动清理 · 支持拖拽上传'),
        canUpload
          ? h('button', {class: 'btn mini', type: 'button', onclick: () => uploadAttachmentDialog(item)}, '+ 上传图片 / 文件')
          : null),
      images.length || videos.length
        ? h('div', {class: 'att-gallery'},
          images.map(att => imageTile(item, att)), videos.map(att => videoTile(item, att)))
        : null,
      files.length ? h('div', {class: 'att-list'}, files.map(att => attachmentRow(item, att))) : null,
      // 走到这里一定能上传（不能上传又没有附件的，整张卡片不出现）：空着的时候就是一块拖放区，点一下也能选文件。
      !list.length
        ? h('button', {class: 'att-empty', type: 'button', onclick: () => uploadAttachmentDialog(item)},
          h('strong', null, '把图片或文件拖到这里，或点一下选择'),
          h('span', {class: 'small'}, '上传窗口里可以 Ctrl+V 粘贴截图；Agent 可以用 MCP 的 upload_attachment 上传'))
        : null);
    if (canUpload) {
      section.addEventListener('dragover', event => {
        if (event.dataTransfer && [...event.dataTransfer.types].includes('Files')) {
          event.preventDefault();
          section.classList.add('att-drop-active');
        }
      });
      section.addEventListener('dragleave', event => {
        if (event.target === section) section.classList.remove('att-drop-active');
      });
      section.addEventListener('drop', async event => {
        section.classList.remove('att-drop-active');
        const dropped = event.dataTransfer && event.dataTransfer.files;
        if (!dropped || !dropped.length) return;
        event.preventDefault();
        const tooBig = oversized([...dropped]);
        if (tooBig.length) {
          toast(oversizeMessage(tooBig), true);
          return;
        }
        try {
          toast(`正在上传 ${dropped.length} 个文件…`);
          await uploadFilesBatch(item, dropped);
          toast(`已上传 ${dropped.length} 个附件`);
          hooks.changed();
        } catch (error) {
          toast(error.message, true);
        }
      });
    }
    return section;
  }

  async function exportItemFile(item, format, mode = 'download') {
    try {
      const content = await getText(path('items', item.id, 'export'), {format});
      if (mode === 'copy') {
        await copy(content, format === 'diff' ? '.diff 补丁' : `工作项 ${format.toUpperCase()} 文档`);
      } else {
        const mime = format === 'md' ? 'text/markdown;charset=utf-8'
          : format === 'diff' ? 'text/x-diff;charset=utf-8' : 'text/plain;charset=utf-8';
        downloadText(`${item.id}.${format}`, content, mime);
        toast(`已导出 ${item.id}.${format}`);
      }
    } catch (error) {
      toast(error.message, true);
    }
  }

  function acceptanceCard(item) {
    if (!item.acceptance && !item.checks.length) {
      return h('section', {class: 'card acceptance-strip'},
        h('div', {class: 'card-title'}, '验收标准'),
        h('span', {class: 'small muted'}, '未填写'));
    }
    return h('section', {class: 'card acceptance-strip'},
      h('div', {class: 'card-title'}, '验收标准', item.checks.length ? count(item.checks.length) : null),
      item.acceptance ? markdown(item.acceptance) : null,
      item.checks.length ? h('ul', {class: 'checks'}, item.checks.map(check => h('li', null, check))) : null);
  }

  function delivery(item, label) {
    const me = session.me.id;
    const allowed = canWrite() && ((item.assignee && item.assignee.id === me) || manages());
    const removable = allowed && item.status !== 'live';
    const made = item.delivery;
    if (!made && !item.revisions.length) return null;
    const base = path('items', item.id);
    const changesText = made ? (made.changes || '') : '';
    const changesIsDiff = looksLikeDiff(changesText);
    const primaryDiff = made && made.diff ? made.diff : (changesIsDiff ? changesText : '');
    const primaryDiffName = `${item.id}-delivery.diff`;
    return h('section', {class: 'card delivery-card'},
      h('div', {class: 'card-title row'},
        h('span', {class: 'grow'}, label),
        made ? h('div', {class: 'row small muted'},
          personChip(made.by), made.agent ? agentChip(made.agent) : null,
          since(made.at, '交付', 'small muted')) : null),
      made ? [
        documentView(made.summary, {filename: `${item.id}-delivery`}),
        changesText && !changesIsDiff
          ? h('details', {class: 'delivery-changes', open: changesText.length <= 800 || null},
            h('summary', {class: 'small muted'}, '改动说明'),
            documentView(changesText, {filename: `${item.id}-changes`}))
          : null,
        primaryDiff
          ? h('div', {class: 'stack tight'},
            h('div', {class: 'small muted'}, '代码改动（.diff）'),
            diffViewer(primaryDiff, {filename: primaryDiffName, defaultOpen: true}))
          : null,
        processLine(made.process),
      ] : null,
      h('div', {class: 'revs'},
        h('span', {class: 'small muted'}, '提交修订号'),
        item.revisions.length
          ? item.revisions.map(revision => {
            const label = formatRevision(revision);
            const full = formatRevision(revision, {short: false});
            return h('span', {class: 'rev', title: full}, label, removable
              ? h('button', {
                title: `移除 ${full}`,
                'aria-label': `移除修订号 ${label}`,
                onclick: async () => {
                  const removed = await ask({
                    title: `移除提交 ${label}`,
                    intro: `确定从 ${item.id} 移除提交记录 ${full}？移除后可随时重新登记。`,
                    submitLabel: '移除', danger: true,
                    submit: () => del(`${base}/revisions/${encodeURIComponent(revision)}`),
                  });
                  if (removed) {
                    toast(`已移除 ${label}`);
                    hooks.changed();
                  }
                },
              }, '×')
              : h('span', null, ' '));
          })
          : h('span', {class: 'small faint'}, '未登记')));
  }

  function uploadedDiffsCard(item) {
    const deliveredDiff = (item.delivery && item.delivery.diff) || '';
    const handedDiff = (item.handover && item.handover.diff) || '';
    const extras = (item.diffs || []).filter(entry =>
      entry.kind === 'diff.uploaded' || (entry.diff && entry.diff !== deliveredDiff && entry.diff !== handedDiff));
    if (!extras.length) return null;
    return card(['代码补丁（.diff）', count(extras.length)],
      h('div', {class: 'stack'}, extras.map((entry, idx) => h('div', {class: 'diff-entry stack tight'},
        h('div', {class: 'row small muted'},
          h('span', {class: 'id'}, entry.filename || `${item.id}-${entry.id}.diff`),
          personChip(entry.by),
          entry.agent ? agentChip(entry.agent) : null,
          since(entry.at, entry.kind === 'diff.uploaded' ? '上传' : '附带', 'small muted')),
        entry.note ? markdown(entry.note) : null,
        diffViewer(entry.diff, {
          filename: entry.filename || `${item.id}-${entry.id}.diff`,
          defaultOpen: idx === 0,
        })))));
  }

  // 这一项自己留下的经验，和同一步以前留下的（认领时 Agent 拿到的就是后面这些）。
  function lessons(item) {
    const own = item.lessons || [];
    const earlier = item.step_lessons || [];
    if (!own.length && !earlier.length) return null;
    return card(['经验', count(own.length + earlier.length)],
      own.length ? lessonList(own, {withItem: false}) : null,
      earlier.length ? [h('div', {class: 'small muted'}, '这一步以前留下的'), lessonList(earlier)] : null);
  }

  // 随交付提上来的技能改动，管理者在这里对着前后对比采纳或不采纳。
  function skillChanges(item) {
    const changes = item.skill_changes || [];
    if (!changes.length) return null;
    const waiting = changes.filter(change => change.status === 'open').length;
    return card(['技能改动', count(waiting || changes.length)], skillChangeList(changes, {withItem: false}));
  }

  function holder(item) {
    const claim = item.claim;
    return card('谁在做',
      h('div', {class: 'row'}, h('span', {class: 'small muted'}, '执行者'), personChip(item.assignee)),
      (item.reviewers || []).length
        ? h('div', {class: 'row', title: '交付后由其中任意一位审核；管理员可以代审'},
          h('span', {class: 'small muted'}, '审核员'), item.reviewers.map(personChip),
          item.status === 'reviewing' && !canReview(item) ? h('span', {class: 'small faint'}, '等他们审核') : null)
        : null,
      item.starts_on
        ? h('div', {class: 'row'}, h('span', {class: 'small muted'}, '开始日期'), h('span', {class: 'num'}, item.starts_on),
          item.start_due ? h('span', {class: 'tag warn'}, '该开工') : null)
        : null,
      claim
        ? h('div', {class: 'row'},
          h('span', {class: 'small muted'}, '正在做'), hands(item),
          since(claim.since, '认领', 'small muted'),
          claim.session ? h('span', {class: 'small faint', title: '会话标识'}, claim.session) : null)
        : null,
      h('div', {class: 'small faint'}, `${item.created_by ? item.created_by.name : ''} 创建于 ${stamp(item.created_at)}`));
  }

  function related(item) {
    if (!item.depends_on.length && !item.needed_by.length) return null;
    const lines = others => h('ul', {class: 'list'}, others.map(other =>
      h('li', null, h('span', {class: 'id'}, other.id), h('span', {class: 'title grow'}, itemButton(other)), statusTag(other))));
    return card('依赖',
      item.depends_on.length ? [h('div', {class: 'small muted'}, '它要等'), lines(item.depends_on)] : null,
      item.needed_by.length ? [h('div', {class: 'small muted'}, '等它的'), lines(item.needed_by)] : null);
  }

  async function editTagsQuick(item) {
    const catalog = await loadTags();
    const control = tagInputField(catalog, item.tags || []);
    const saved = await ask({
      title: `管理 ${item.id} 的标签`, submitLabel: '保存标签',
      fields: [{name: 'tags', ...control}],
      submit: async values => {
        const res = await patch(path('items', item.id), {tags: values.tags || []});
        loadTags().catch(() => {});
        return res;
      },
    });
    if (saved) {
      toast('标签已更新');
      hooks.changed();
    }
  }

  function draw(item) {
    const base = path('items', item.id);
    const send = async () => {
      const body = remark.value.trim();
      if (!body) return;
      try {
        await post(`${base}/comment`, {body});
        remark.value = '';
      } catch (error) {
        toast(error.message, true);
        return;
      }
      hooks.changed();
    };
    const buttons = actions(item);
    const mainActions = buttons.filter(button => button.matches('.primary, .review-return, .review-issue'));
    if (buttons.length && !mainActions.length) mainActions.push(buttons[0]);
    const secondary = buttons.filter(button => !mainActions.includes(button));
    const compared = !!(item.delivery || item.returned || item.status === 'reviewing');
    const delivered = delivery(item, item.returned ? '上次交付' : '本次交付');
    const exchanges = item.events.filter(event => ['claimed', 'submitted', 'approved', 'rejected', 'reopened', 'blocked', 'unblocked', 'unclaimed', 'handed'].includes(event.kind)).slice(0, 3);
    const handed = item.handover;
    const hasAnyDiff = !!(
      (item.diffs && item.diffs.length)
      || (item.attachments && item.attachments.some(att => att.kind === 'diff' && !att.expired))
      || (item.delivery && (item.delivery.diff || looksLikeDiff(item.delivery.changes || '')))
      || (item.handover && item.handover.diff)
    );
    // 标题下面先交代它在哪一家里：主项是谁、兄弟有几个；它自己有子项的，清单也提到前面。
    // 能拆子项的人（管理者、创建它的人、它的执行者）在子项清单上直接新建，不用到底下「更多」里找。
    const me = session.me && session.me.id;
    const splittable = canWrite() && !['live', 'dropped'].includes(item.status)
      && (manages() || (item.assignee && item.assignee.id === me) || (item.created_by && item.created_by.id === me));
    // 审核时提的问题在标题下面的问题条里单独列，子项清单里不再重复。
    const raised = issuesOf(item);
    const [upStrip, subPanel] = family(raised.length ? {...item, subitems: item.subitems.filter(sub => !raised.includes(sub))} : item, {
      addChild: splittable ? async () => {
        if (await editItem(null, {parent: item.id, version: item.version ? item.version.id : ''})) hooks.changed();
      } : null,
    });
    const parts = [
      h('div', {class: 'stack'},
        h('div', {class: 'row small muted'},
          h('button', {class: 'id id-copy', type: 'button', title: '点一下复制编号', onclick: () => copy(item.id, '编号')}, item.id),
          statusTag(item),
          h('button', {class: 'btn mini ghost item-link-copy', type: 'button', title: '复制这个工作项的网址，发给别人点开就是它',
            onclick: () => copy(`${location.origin}${location.pathname}#/items/${encodeURIComponent(item.id)}`, '链接')}, '复制链接'),
          h('span', {class: 'grow'}),
          h('div', {class: 'row item-export-bar'},
            h('button', {class: 'btn mini', type: 'button', title: '复制整份工作项交接 Markdown，方便直接贴给下一个 Agent',
              onclick: () => exportItemFile(item, 'md', 'copy')}, '复制交接 .md'),
            dropMenu('导出', [
              h('button', {class: 'btn', type: 'button', onclick: () => exportItemFile(item, 'md', 'download')}, '导出 .md'),
              h('button', {class: 'btn', type: 'button', onclick: () => exportItemFile(item, 'txt', 'download')}, '导出 .txt'),
              hasAnyDiff
                ? h('button', {class: 'btn', type: 'button', onclick: () => exportItemFile(item, 'diff', 'download')}, '导出 .diff')
                : null,
            ], {title: '把这个工作项存成文件'}))),
        h('div', {class: 'head'}, h('h1', null, item.title)),
        h('div', {class: 'row'},
          personChip(item.assignee),
          item.selected && item.status === 'done' ? h('span', {class: 'tag info'}, '✓ 发布清单') : null,
          item.kind ? h('span', {class: 'tag'}, item.kind) : null,
          versionTag(item.version),
          item.pipeline ? h('a', {class: 'tag', href: '#/pipelines/' + encodeURIComponent(item.pipeline.id)},
            [item.pipeline.name, item.pipeline.revision ? `第 ${item.pipeline.revision} 版` : '',
              item.pipeline_step ? `第 ${item.pipeline_step} 步` : ''].filter(Boolean).join(' · ')) : null),
        (item.tags && item.tags.length) || canEdit(item)
          ? h('div', {class: 'row item-tags-bar'},
            (item.tags || []).map(name => tagBadge(name)),
            canEdit(item)
              ? h('button', {
                type: 'button', class: 'btn mini ghost',
                onclick: () => editTagsQuick(item),
              }, item.tags && item.tags.length ? '改标签' : '+ 打标签')
              : null)
          : null),
      upStrip,
      issueStrip(item),
      item.blocker ? h('div', {class: 'banner bad pre'}, '阻塞：' + item.blocker) : null,
      item.returned ? h('section', {class: 'return-note'}, h('h3', null, '退回意见'), h('div', {class: 'pre'}, item.returned)) : null,
      handed ? h('section', {class: 'handover-note stack'},
        h('h3', {class: 'row'}, '交接说明',
          h('span', {class: 'small muted'}, `${(handed.from || handed.by).name} → ${handed.to.name}`),
          since(handed.at, '转交', 'small faint')),
        documentView(handed.note, {filename: `${item.id}-handover`}),
        handed.diff ? h('div', {class: 'stack tight'},
          h('div', {class: 'small muted'}, '交接代码补丁（.diff）'),
          diffViewer(handed.diff, {filename: `${item.id}-handover.diff`, defaultOpen: true})) : null) : null,
      item.waiting_on.length
        ? h('div', {class: 'banner warn row'}, '要等',
          item.waiting_on.map(other => itemButton(other, `${other.id} ${other.title}`)))
        : null,
      subPanel,
      compared ? section('验收与交付', h('div', {class: 'review-flow'},
        acceptanceCard(item),
        delivered || card('交付', h('span', {class: 'muted'}, '暂无交付')))) : null,
      section('补丁', uploadedDiffsCard(item)),
      section('附件', attachmentsCard(item), (item.attachments || []).length),
      compared ? section('技能改动', skillChanges(item)) : null,
      compared && exchanges.length ? section('交接记录', card('交接记录', timeline(exchanges, {withItem: false}))) : null,
      h('div', {class: 'detail'},
        h('div', {class: 'stack'},
          section('工作说明', brief(item, compared)),
          compared ? null : section('交付', delivered),
          compared ? null : section('技能改动', skillChanges(item)),
          section('经验', lessons(item), (item.lessons || []).length),
          section('依赖', related(item))),
        h('div', {class: 'stack'},
          section('谁在做', holder(item)),
          item.skill_reads.length
            ? section('读过的技能', card('读过的技能', h('ul', {class: 'list'}, item.skill_reads.map(read => h('li', null,
              h('span', {class: 'chip platform'}, read.skill),
              h('a', {class: 'id title grow', href: skillLink(read)}, `${read.file} @${read.version}`),
              personChip(read.by),
              since(read.at))))))
            : null,
          section('动态', card('动态',
            canWrite() ? h('div', {class: 'stack'}, remark, h('div', {class: 'row'}, h('button', {class: 'btn', onclick: send}, '发送'))) : null,
            timeline(item.events, {withItem: false})), (item.events || []).length))),
      // 操作栏停在面板底边，内容在它上面滚：读到哪里都能确认、编辑、审核。
      // 左边写清是哪一项、什么状态；次要与破坏性操作多于一项时收纳到「更多 ⋯」，保证窄屏与手机端始终单行紧凑。
      buttons.length ? (() => {
        const minor = secondary.filter(button => button.dataset.minor === '1');
        const foldMinor = buttons.length > 4 && minor.length >= 2;
        const directSecondary = foldMinor ? secondary.filter(button => button.dataset.minor !== '1') : secondary;
        let moreMenu = null;
        if (foldMinor) {
          const regular = minor.filter(button => !button.matches('.ghost'));
          const quiet = minor.filter(button => button.matches('.ghost'));
          const menu = h('div', {class: 'item-more-menu', role: 'menu'});
          for (const btn of regular) {
            btn.classList.add('item-more-btn');
            btn.addEventListener('click', () => { moreMenu.open = false; });
            menu.append(btn);
          }
          if (regular.length && quiet.length) menu.append(h('hr', {class: 'item-more-sep'}));
          for (const btn of quiet) {
            btn.classList.add('item-more-btn');
            btn.addEventListener('click', () => { moreMenu.open = false; });
            menu.append(btn);
          }
          moreMenu = h('details', {class: 'item-more'},
            h('summary', {class: 'btn', title: '更多操作'}, '更多 ⋯'),
            menu);
          const closeOnOutside = event => {
            if (!moreMenu.isConnected) {
              document.removeEventListener('pointerdown', closeOnOutside);
              document.removeEventListener('keydown', closeOnEsc);
              return;
            }
            if (moreMenu.open && !moreMenu.contains(event.target)) moreMenu.open = false;
          };
          const closeOnEsc = event => {
            if (!moreMenu.isConnected) {
              document.removeEventListener('pointerdown', closeOnOutside);
              document.removeEventListener('keydown', closeOnEsc);
              return;
            }
            if (moreMenu.open && event.key === 'Escape') {
              event.preventDefault();
              moreMenu.open = false;
              moreMenu.querySelector('summary')?.focus({preventScroll: true});
            }
          };
          document.addEventListener('pointerdown', closeOnOutside);
          document.addEventListener('keydown', closeOnEsc);
        }
        return h('div', {class: 'item-actions'},
          h('div', {class: 'row item-actions-which'}, h('span', {class: 'id'}, item.id), statusTag(item)),
          h('div', {class: 'row end item-actions-do'},
            moreMenu,
            directSecondary.filter(button => button.matches('.ghost')),
            directSecondary.filter(button => !button.matches('.ghost')),
            mainActions));
      })() : null,
    ];
    // 内容多的工作项顶上摆一排目录，点一下跳到那一块。
    parts.splice(2, 0, sectionNav(parts));
    return parts;
  }

  return {node, refresh};
}
