'use strict';

/* ------------------------------------------------------------------ *
 * MailStack webmail - the mailbox user's "Mail" page.
 * Uses the helpers from app.js (h, api, toast, openForm, ...) at runtime.
 * Message HTML is shown in a sandboxed iframe served with a strict CSP.
 * ------------------------------------------------------------------ */

const M = {
  folders: [],
  folder: 'INBOX',
  page: 1,
  q: '',
  list: null,
  current: null,
  checked: new Set(),
  identities: null,
  showImages: false,
  timer: null,
  root: null,
  el: null,
};

const ROLE_LABEL = { inbox: 'Inbox', drafts: 'Drafts', sent: 'Sent', archive: 'Archive', junk: 'Spam', trash: 'Trash' };
const COMPOSE_LIMIT = 25 * 1024 * 1024;
const enc = encodeURIComponent;

function folderLabel(f) { return ROLE_LABEL[f.role] || f.path; }
function currentFolder() { return M.folders.find((f) => f.path === M.folder) || { path: M.folder, role: null }; }
function addrText(a) { return a ? (a.name || a.email) : ''; }
function addrFull(a) { return a.name ? `"${a.name.replace(/"/g, '')}" <${a.email}>` : a.email; }
function addrList(list) { return (list || []).map(addrFull).join(', '); }

function shortDate(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  const now = new Date();
  if (d.toDateString() === now.toDateString()) return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  if (d.getFullYear() === now.getFullYear()) return d.toLocaleDateString([], { day: 'numeric', month: 'short' });
  return d.toLocaleDateString();
}

/** replaceChildren that, like h(), flattens arrays and skips null/false. */
function fill(el, ...children) {
  el.replaceChildren(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
}

function linkify(text) {
  const out = [];
  const re = /\bhttps?:\/\/[^\s<>"')\]]+/g;
  let last = 0;
  let m;
  while ((m = re.exec(text))) {
    out.push(text.slice(last, m.index));
    out.push(h('a', { href: m[0], target: '_blank', rel: 'noopener noreferrer' }, m[0]));
    last = m.index + m[0].length;
  }
  out.push(text.slice(last));
  return out;
}

// ---------- page ---------------------------------------------------------

async function viewMail() {
  M.el = {
    folders: h('nav', { class: 'mf', 'aria-label': 'Folders' }),
    list: h('section', { class: 'ml', 'aria-label': 'Messages' }),
    view: h('section', { class: 'mv', 'aria-label': 'Message' }),
  };
  M.root = h('div', { class: 'mail' }, M.el.folders, M.el.list, M.el.view);
  M.current = null;
  M.checked.clear();
  await Promise.all([loadFolders(), loadList()]);
  renderView();
  clearInterval(M.timer);
  M.timer = setInterval(() => {
    if (!document.body.contains(M.root)) {
      clearInterval(M.timer);
      document.title = 'MailStack';
      return;
    }
    loadFolders(true);
    if (M.page === 1 && !M.checked.size) loadList(true);
  }, 60000);
  return M.root;
}

async function loadFolders(quiet) {
  try {
    M.folders = await api('GET', '/mail/folders');
  } catch (err) {
    if (!quiet) fail(err);
  }
  renderFolders();
}

async function loadList(quiet) {
  const params = new URLSearchParams({ folder: M.folder, page: M.page });
  if (M.q) params.set('q', M.q);
  try {
    M.list = await api('GET', '/mail/messages?' + params);
  } catch (err) {
    if (!quiet) fail(err);
    M.list = M.list || { messages: [], total: 0, page: 1, per_page: 50 };
  }
  for (const uid of [...M.checked]) if (!M.list.messages.some((m) => m.uid === uid)) M.checked.delete(uid);
  renderList();
}

function openFolder(path) {
  M.folder = path;
  M.page = 1;
  M.q = '';
  M.checked.clear();
  M.current = null;
  M.root.classList.remove('reading', 'folders-open');
  renderFolders();
  renderView();
  loadList();
}

// ---------- folders ------------------------------------------------------

function renderFolders() {
  const items = M.folders.filter((f) => f.selectable).map((f) => {
    let count = null;
    if (f.role === 'drafts' && f.total) count = h('span', { class: 'mf-count muted' }, f.total);
    else if (f.unseen && f.role !== 'sent' && f.role !== 'trash') count = h('span', { class: 'mf-count' }, f.unseen);
    return h('button', {
      class: 'mf-item' + (f.path === M.folder ? ' active' : ''),
      title: f.path,
      onclick: () => openFolder(f.path),
    }, h('span', { class: 'mf-name' }, folderLabel(f)), count);
  });
  fill(M.el.folders, 
    h('button', { class: 'primary mf-compose', onclick: () => openCompose() }, 'Compose'),
    h('div', { class: 'mf-items' }, items),
    h('button', { class: 'link mf-new', onclick: newFolder }, '+ New folder'));
  const inbox = M.folders.find((f) => f.role === 'inbox');
  document.title = inbox && inbox.unseen ? `(${inbox.unseen}) MailStack` : 'MailStack';
}

function newFolder() {
  openForm({
    title: 'New folder', submitLabel: 'Create',
    fields: [{ name: 'name', label: 'Folder name', required: true, help: 'Use "/" for subfolders, e.g. Projects/2026' }],
    onSubmit: async (v) => {
      M.folders = await api('POST', '/mail/folders', v);
      renderFolders();
      toast('Folder created');
    },
  });
}

function deleteFolder(path) {
  confirmAction('Delete folder ' + path, 'The folder and every message in it are deleted permanently.', 'Delete folder', async () => {
    M.folders = await api('DELETE', '/mail/folders?folder=' + enc(path));
    toast('Folder deleted');
    openFolder('INBOX');
  });
}

// ---------- message list --------------------------------------------------

function renderList() {
  const L = M.list || { messages: [], total: 0, page: 1, per_page: 50 };
  const folder = currentFolder();
  const outgoing = folder.role === 'sent' || folder.role === 'drafts';

  const search = h('input', { type: 'search', class: 'ml-search', placeholder: `Search ${folderLabel(folder)}…`, value: M.q });
  const runSearch = () => {
    M.q = search.value.trim();
    M.page = 1;
    loadList();
  };
  search.addEventListener('keydown', (e) => { if (e.key === 'Enter') runSearch(); });
  search.addEventListener('search', runSearch);

  const all = h('input', {
    type: 'checkbox', title: 'Select all',
    checked: L.messages.length > 0 && L.messages.every((m) => M.checked.has(m.uid)),
  });
  all.addEventListener('change', () => {
    for (const m of L.messages) all.checked ? M.checked.add(m.uid) : M.checked.delete(m.uid);
    renderList();
  });

  const selected = [...M.checked];
  const meta = selected.length
    ? h('div', { class: 'ml-bulk' }, h('span', { class: 'muted' }, `${selected.length} selected`), actionButtons(selected, folder, true))
    : h('div', { class: 'ml-meta muted' },
      h('span', {}, M.q ? `${L.total} result(s) for "${M.q}"` : `${L.total} message(s)`),
      folder.role ? null : h('button', { class: 'link danger', onclick: () => deleteFolder(folder.path) }, 'Delete folder'));

  const pages = Math.max(1, Math.ceil(L.total / L.per_page));
  fill(M.el.list, 
    h('div', { class: 'ml-head' },
      h('button', { class: 'small mobile-only', title: 'Folders', onclick: () => M.root.classList.toggle('folders-open') }, '☰'),
      all, search,
      h('button', { class: 'small', title: 'Refresh', onclick: () => { loadFolders(); loadList(); } }, '↻')),
    meta,
    h('div', { class: 'ml-rows' },
      L.messages.length ? L.messages.map((m) => messageRow(m, outgoing)) : h('div', { class: 'empty' }, M.q ? 'No matches.' : 'No messages.')),
    pages > 1 ? h('div', { class: 'ml-pager' },
      h('button', { class: 'small', disabled: M.page <= 1, onclick: () => { M.page--; loadList(); } }, '‹ Newer'),
      h('span', { class: 'muted' }, `${M.page} / ${pages}`),
      h('button', { class: 'small', disabled: M.page >= pages, onclick: () => { M.page++; loadList(); } }, 'Older ›')) : null);
}

function messageRow(m, outgoing) {
  const unread = !m.flags.includes('\\Seen');
  const flagged = m.flags.includes('\\Flagged');
  const people = outgoing ? m.to : m.from;
  const who = people.map(addrText).join(', ') || (outgoing ? '(no recipient)' : '(unknown sender)');
  const box = h('input', { type: 'checkbox', checked: M.checked.has(m.uid), 'aria-label': 'Select message', onclick: (e) => e.stopPropagation() });
  box.addEventListener('change', () => {
    box.checked ? M.checked.add(m.uid) : M.checked.delete(m.uid);
    renderList();
  });
  const isActive = M.current && M.current.uid === m.uid && M.current.folder === M.folder;
  return h('div', {
    class: 'mrow' + (unread ? ' unread' : '') + (isActive ? ' active' : ''),
    onclick: () => openMessage(m.uid),
  },
  box,
  h('button', {
    class: 'star' + (flagged ? ' on' : ''), title: flagged ? 'Unstar' : 'Star',
    onclick: (e) => { e.stopPropagation(); runAction([m.uid], flagged ? 'unflag' : 'flag'); },
  }, flagged ? '★' : '☆'),
  h('div', { class: 'mrow-main' },
    h('div', { class: 'mrow-top' },
      h('span', { class: 'mrow-who' }, outgoing ? 'To: ' + who : who),
      h('span', { class: 'mrow-date' }, shortDate(m.date))),
    h('div', { class: 'mrow-subject' },
      m.flags.includes('\\Answered') ? h('span', { class: 'muted', title: 'Replied' }, '↩ ') : null,
      m.has_attachments ? h('span', { class: 'clip', title: 'Has attachments' }, '📎 ') : null,
      m.subject || '(no subject)')));
}

function actionButtons(uids, folder, bulk) {
  const btn = (label, action, cls = '') => h('button', { class: 'small ' + cls, onclick: () => runAction(uids, action) }, label);
  const out = [];
  if (bulk) out.push(btn('Read', 'seen'), btn('Unread', 'unseen'));
  if (folder.role === 'junk') out.push(btn('Not spam', 'notspam'));
  else if (!['sent', 'drafts', 'trash'].includes(folder.role)) out.push(btn('Spam', 'spam'));
  if (folder.role !== 'archive' && folder.role !== 'trash' && folder.role !== 'drafts') out.push(btn('Archive', 'archive'));
  const move = h('select', { class: 'small-select', title: 'Move to', 'aria-label': 'Move to folder' },
    h('option', { value: '' }, 'Move to…'),
    M.folders.filter((f) => f.selectable && f.path !== folder.path).map((f) => h('option', { value: f.path }, folderLabel(f))));
  move.addEventListener('change', () => { if (move.value) runAction(uids, 'move', move.value); });
  out.push(move);
  out.push(btn(folder.role === 'trash' ? 'Delete forever' : 'Delete', 'delete', 'danger'));
  return out;
}

const ACTION_TOAST = {
  delete: 'Moved to Trash', move: 'Moved', spam: 'Marked as spam - the filter will learn from it',
  notspam: 'Moved to Inbox - the filter will learn from it', archive: 'Archived',
};

async function runAction(uids, action, target) {
  try {
    await api('POST', '/mail/actions', { folder: M.folder, uids, action, target: target || null });
  } catch (err) {
    return fail(err);
  }
  const removes = ['delete', 'move', 'spam', 'notspam', 'archive'].includes(action);
  const cur = M.current && uids.includes(M.current.uid) ? M.current : null;
  if (removes) {
    uids.forEach((u) => M.checked.delete(u));
    toast(action === 'delete' && currentFolder().role === 'trash' ? 'Deleted permanently' : ACTION_TOAST[action]);
    if (cur) {
      M.current = null;
      M.root.classList.remove('reading');
    }
  } else if (cur) {
    const flag = action === 'flag' || action === 'unflag' ? '\\Flagged' : '\\Seen';
    cur.flags = cur.flags.filter((f) => f !== flag);
    if (action === 'flag' || action === 'seen') cur.flags.push(flag);
    if (action === 'unseen') {
      M.current = null;
      M.root.classList.remove('reading');
    }
  }
  renderView();
  await Promise.all([loadList(true), loadFolders(true)]);
}

// ---------- reading --------------------------------------------------------

async function openMessage(uid) {
  let d;
  try {
    d = await api('GET', `/mail/message?folder=${enc(M.folder)}&uid=${uid}`);
  } catch (err) {
    return fail(err);
  }
  if (currentFolder().role === 'drafts') return openCompose({ draft: d });
  M.current = d;
  M.showImages = false;
  const row = M.list && M.list.messages.find((m) => m.uid === uid);
  if (row && !row.flags.includes('\\Seen')) {
    row.flags.push('\\Seen');
    const f = currentFolder();
    if (f.unseen) f.unseen -= 1;
    renderFolders();
  }
  M.root.classList.add('reading');
  renderList();
  renderView();
}

function renderView() {
  const d = M.current;
  if (!d) {
    fill(M.el.view, h('div', { class: 'mv-empty muted' }, 'Select a message to read it.'));
    return;
  }
  const folder = currentFolder();
  const flagged = d.flags.includes('\\Flagged');
  const people = (label, list) => (list && list.length
    ? h('div', { class: 'mv-people' }, h('span', { class: 'muted' }, label + ': '), addrList(list)) : null);

  let body;
  if (d.has_html) {
    body = h('iframe', {
      class: 'mv-frame',
      title: 'Message content',
      sandbox: 'allow-popups allow-popups-to-escape-sandbox',
      referrerpolicy: 'no-referrer',
      src: `/api/v1/mail/message/html?folder=${enc(d.folder)}&uid=${d.uid}${M.showImages ? '&images=true' : ''}`,
    });
  } else {
    body = h('div', { class: 'mv-text' }, linkify(d.text || ''));
  }

  fill(M.el.view, 
    h('div', { class: 'mv-toolbar' },
      h('button', { class: 'small mobile-only', onclick: () => { M.current = null; M.root.classList.remove('reading'); renderList(); } }, '← Back'),
      h('button', { class: 'small', onclick: () => openCompose({ reply: d }) }, 'Reply'),
      h('button', { class: 'small', onclick: () => openCompose({ reply: d, all: true }) }, 'Reply all'),
      h('button', { class: 'small', onclick: () => openCompose({ forward: d }) }, 'Forward'),
      h('button', { class: 'small star' + (flagged ? ' on' : ''), title: flagged ? 'Unstar' : 'Star', onclick: () => runAction([d.uid], flagged ? 'unflag' : 'flag') }, flagged ? '★' : '☆'),
      h('button', { class: 'small', onclick: () => runAction([d.uid], 'unseen') }, 'Mark unread'),
      actionButtons([d.uid], folder, false)),
    h('div', { class: 'mv-head' },
      h('h2', { class: 'mv-subject' }, d.subject || '(no subject)'),
      h('div', { class: 'mv-from' },
        h('strong', {}, d.from.map(addrText).join(', ') || '(unknown sender)'),
        h('span', { class: 'muted' }, d.from.map((a) => `<${a.email}>`).join(', ')),
        h('span', { class: 'mv-date muted' }, fmtDate(d.date))),
      people('To', d.to), people('Cc', d.cc), people('Bcc', d.bcc),
      d.reply_to.length && addrList(d.reply_to) !== addrList(d.from) ? people('Reply-To', d.reply_to) : null),
    d.has_html && d.remote_images && !M.showImages
      ? h('div', { class: 'mv-banner' }, 'Remote images are hidden to protect your privacy. ',
        h('button', { class: 'link', onclick: () => { M.showImages = true; renderView(); } }, 'Show images'))
      : null,
    d.attachments.length ? h('div', { class: 'mv-atts' }, d.attachments.map((a) => h('a', {
      class: 'att', download: a.filename, title: a.filename,
      href: `/api/v1/mail/message/attachment?folder=${enc(d.folder)}&uid=${d.uid}&part=${a.part}`,
    }, h('span', { class: 'att-name' }, a.filename), h('span', { class: 'muted' }, fmtBytes(a.size))))) : null,
    body);
}

// ---------- compose --------------------------------------------------------

function quoteLines(text) { return (text || '').replace(/\s+$/, '').split('\n').map((l) => '> ' + l).join('\n'); }

function uniqueAddrs(list, exclude) {
  const seen = new Set(exclude);
  return list.filter((a) => {
    const key = (a.email || '').toLowerCase();
    if (!key || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function readBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

async function openCompose(opts = {}) {
  if (!M.identities) {
    try { M.identities = await api('GET', '/mail/identities'); } catch (err) { return fail(err); }
  }
  const ids = M.identities;
  const own = ids.map((i) => i.email.toLowerCase());
  const draftsFolder = (M.folders.find((f) => f.role === 'drafts') || { path: 'Drafts' }).path;

  let from = ids[0].email;
  let to = '', cc = '', bcc = '', subject = '', text = '';
  let carried = [];
  const extra = {};

  if (opts.reply) {
    const d = opts.reply;
    const replyTo = d.reply_to.length ? d.reply_to : d.from;
    let toList = replyTo;
    let ccList = [];
    if (opts.all) {
      toList = uniqueAddrs([...replyTo, ...d.to], own);
      ccList = uniqueAddrs(d.cc, [...own, ...toList.map((a) => a.email.toLowerCase())]);
    }
    to = addrList(toList);
    cc = addrList(ccList);
    subject = /^re:/i.test(d.subject) ? d.subject : 'Re: ' + d.subject;
    text = `\n\nOn ${fmtDate(d.date)}, ${d.from[0] ? addrFull(d.from[0]) : 'someone'} wrote:\n${quoteLines(d.text)}\n`;
    const rcpts = [...d.to, ...d.cc].map((a) => a.email.toLowerCase());
    const match = ids.find((i) => rcpts.includes(i.email.toLowerCase()));
    if (match) from = match.email;
    Object.assign(extra, {
      in_reply_to: d.message_id || null,
      references: d.references || null,
      reply_to_message: { folder: d.folder, uid: d.uid },
    });
  } else if (opts.forward) {
    const d = opts.forward;
    subject = /^fwd?:/i.test(d.subject) ? d.subject : 'Fwd: ' + d.subject;
    text = '\n\n---------- Forwarded message ----------\n'
      + `From: ${addrList(d.from)}\nDate: ${fmtDate(d.date)}\nSubject: ${d.subject}\nTo: ${addrList(d.to)}\n`
      + (d.cc.length ? `Cc: ${addrList(d.cc)}\n` : '') + '\n' + (d.text || '');
    if (d.attachments.length) {
      extra.forward_of = { folder: d.folder, uid: d.uid };
      carried = d.attachments.map((a) => a.filename);
    }
  } else if (opts.draft) {
    const d = opts.draft;
    to = addrList(d.to);
    cc = addrList(d.cc);
    bcc = addrList(d.bcc);
    subject = d.subject;
    text = d.text;
    if (d.from[0] && own.includes(d.from[0].email.toLowerCase())) from = d.from[0].email;
    extra.draft_uid = d.uid;
    if (d.attachments.length) {
      extra.forward_of = { folder: d.folder, uid: d.uid };
      carried = d.attachments.map((a) => a.filename);
    }
  }

  const files = [];
  let dirty = false;
  const fromSel = h('select', { 'aria-label': 'From' },
    ids.map((i) => h('option', { value: i.email, selected: i.email === from }, i.name ? `${i.name} <${i.email}>` : i.email)));
  const toIn = h('input', { value: to, placeholder: 'name@example.com, …', 'aria-label': 'To', autocomplete: 'off' });
  const ccIn = h('input', { value: cc, 'aria-label': 'Cc', autocomplete: 'off' });
  const bccIn = h('input', { value: bcc, 'aria-label': 'Bcc', autocomplete: 'off' });
  const subjIn = h('input', { value: subject, placeholder: 'Subject', 'aria-label': 'Subject' });
  const bodyIn = h('textarea', { class: 'compose-body', 'aria-label': 'Message', spellcheck: 'true' }, text);
  const ccRow = h('label', { class: 'crow', hidden: !(cc || bcc) }, h('span', {}, 'Cc'), ccIn, h('span', {}));
  const bccRow = h('label', { class: 'crow', hidden: !(cc || bcc) }, h('span', {}, 'Bcc'), bccIn, h('span', {}));
  const ccToggle = h('button', { type: 'button', class: 'link', hidden: !!(cc || bcc), onclick: () => { ccRow.hidden = bccRow.hidden = false; ccToggle.hidden = true; ccIn.focus(); } }, 'Cc/Bcc');
  const fileIn = h('input', { type: 'file', multiple: true, hidden: true });
  const atts = h('div', { class: 'compose-atts' });
  const errorBox = h('div', { class: 'error-box', hidden: true });

  const renderAtts = () => {
    fill(atts, 
      carried.map((name) => h('span', { class: 'chip', title: 'From the original message' }, name)),
      files.map((f, i) => h('span', { class: 'chip' }, `${f.filename} (${fmtBytes(f.size)})`,
        h('button', { type: 'button', title: 'Remove', onclick: () => { files.splice(i, 1); dirty = true; renderAtts(); } }, '✕'))));
  };
  fileIn.addEventListener('change', async () => {
    let total = files.reduce((n, f) => n + f.size, 0);
    for (const file of fileIn.files) {
      if (total + file.size > COMPOSE_LIMIT) {
        toast(`${file.name} is too large (attachments are limited to ${fmtBytes(COMPOSE_LIMIT)})`, true);
        continue;
      }
      total += file.size;
      files.push({ filename: file.name, content_type: file.type || 'application/octet-stream', data: await readBase64(file), size: file.size });
    }
    fileIn.value = '';
    dirty = true;
    renderAtts();
  });
  renderAtts();

  const payload = () => ({
    from_addr: fromSel.value,
    to: [toIn.value], cc: [ccIn.value], bcc: [bccIn.value],
    subject: subjIn.value, text: bodyIn.value,
    attachments: files.map(({ size, ...f }) => f),
    ...extra,
  });

  const sendBtn = h('button', { type: 'submit', class: 'primary' }, 'Send');
  const draftBtn = h('button', { type: 'button' }, 'Save draft');
  const form = h('form', { method: 'dialog' },
    h('header', {}, opts.reply ? 'Reply' : opts.forward ? 'Forward' : opts.draft ? 'Draft' : 'New message'),
    h('div', { class: 'body' },
      errorBox,
      h('label', { class: 'crow' }, h('span', {}, 'From'), fromSel, h('span', {})),
      h('label', { class: 'crow' }, h('span', {}, 'To'), toIn, ccToggle),
      ccRow, bccRow,
      h('label', { class: 'crow' }, h('span', {}, 'Subject'), subjIn, h('span', {})),
      bodyIn,
      atts),
    h('footer', {},
      h('div', { class: 'toolbar' },
        h('button', { type: 'button', onclick: () => fileIn.click() }, 'Attach files'), fileIn),
      h('div', { class: 'toolbar' },
        h('button', { type: 'button', onclick: () => { dialog.close(); } }, 'Discard'),
        draftBtn, sendBtn)));
  const dialog = h('dialog', { class: 'compose' }, form);
  form.addEventListener('input', () => { dirty = true; });

  const busy = (on) => { sendBtn.disabled = draftBtn.disabled = on; };
  const showError = (err) => { errorBox.textContent = err.message || String(err); errorBox.hidden = false; };

  draftBtn.addEventListener('click', async () => {
    busy(true);
    errorBox.hidden = true;
    try {
      const res = await api('POST', '/mail/drafts', payload());
      // The new draft now holds every attachment; carry them from it next time.
      carried = [...carried, ...files.map((f) => f.filename)];
      files.length = 0;
      extra.draft_uid = res.uid;
      extra.forward_of = carried.length && res.uid ? { folder: draftsFolder, uid: res.uid } : null;
      dirty = false;
      renderAtts();
      toast('Draft saved');
      loadFolders(true);
      if (currentFolder().role === 'drafts') loadList(true);
    } catch (err) {
      showError(err);
    } finally {
      busy(false);
    }
  });

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    busy(true);
    errorBox.hidden = true;
    try {
      await api('POST', '/mail/send', payload());
      dialog.close();
      toast('Message sent');
      loadFolders(true);
      loadList(true);
    } catch (err) {
      showError(err);
    } finally {
      busy(false);
    }
  });

  // Escape must not throw away a message being written.
  dialog.addEventListener('cancel', (e) => { if (dirty) e.preventDefault(); });
  dialog.addEventListener('close', () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
  if (!to) toIn.focus();
  else {
    bodyIn.focus();
    bodyIn.setSelectionRange(0, 0);
  }
}
