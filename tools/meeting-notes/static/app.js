const $ = id => document.getElementById(id);
const store = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { localStorage.setItem(key, JSON.stringify(value)); },
  remove(key) { localStorage.removeItem(key); },
};
const REMEMBERED = ['title', 'names', 'agenda'];
let files = [], current = null, tab = 'minutes', upload = null, watching = 0;

class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

function show(id) {
  for (const view of ['login', 'home', 'working', 'result']) $(view).hidden = view !== id;
  $('logout').hidden = id === 'login';
}

function notify(message = '') {
  $('notice').textContent = message;
  $('notice').hidden = !message;
}

function detail(text, status) {
  try {
    const { detail } = JSON.parse(text);
    if (typeof detail === 'string') return detail;
  } catch { /* 不是 JSON，用下面的通用訊息 */ }
  return `伺服器回應錯誤（${status}）。`;
}

async function api(path, options = {}) {
  let response;
  try {
    response = await fetch(path, { ...options, headers: { ...options.headers, Authorization: `Bearer ${encodeToken()}` } });
  } catch { throw new ApiError('連不上伺服器，請檢查網路。', 0); }
  if (!response.ok) throw new ApiError(detail(await response.text(), response.status), response.status);
  return response.json();
}

// HTTP 標頭只能放 ASCII，密碼先編碼，伺服器再還原
const encodeToken = () => encodeURIComponent(store.get('password', ''));

function fail(error) {
  if (error.status === 401) {
    store.remove('password');
    show('login');
  }
  notify(error.message);
}

/* 首頁 */
function home() {
  current = null;
  notify();
  show('home');
  const meetings = store.get('meetings', []);
  $('empty').hidden = meetings.length > 0;
  $('history').replaceChildren(...meetings.map(meeting => {
    const item = document.createElement('li');
    const open = document.createElement('button');
    open.className = 'open';
    open.textContent = meeting.title || '會議記錄';
    const date = document.createElement('small');
    date.textContent = meeting.date || new Date(meeting.saved).toLocaleDateString('zh-TW');
    open.append(date);
    open.onclick = () => openMeeting(meeting);
    const remove = document.createElement('button');
    remove.className = 'remove';
    remove.textContent = '刪除';
    remove.onclick = () => {
      if (remove.dataset.sure) { store.set('meetings', store.get('meetings', []).filter(m => m.id !== meeting.id)); home(); }
      else { remove.dataset.sure = '1'; remove.textContent = '確定刪除？'; }
    };
    item.append(open, remove);
    return item;
  }));
}

function choose(list) {
  files = [...list];
  $('chosen').replaceChildren(...files.map(file => {
    const item = document.createElement('li');
    const size = document.createElement('span');
    size.textContent = `${(file.size / 1048576).toFixed(1)} MB`;
    item.append(file.name, size);
    return item;
  }));
  $('start').disabled = !files.length;
}

/* 上傳與進度 */
function send(form) {
  return new Promise((resolve, reject) => {
    upload = new XMLHttpRequest();
    upload.open('POST', '/api/jobs');
    upload.setRequestHeader('Authorization', `Bearer ${encodeToken()}`);
    upload.upload.onprogress = event => {
      $('bar').value = event.loaded / event.total;
      $('step').textContent = event.loaded === event.total ? '伺服器接收中' : `上傳中 ${Math.round(100 * event.loaded / event.total)}%`;
    };
    upload.onload = () => upload.status < 300
      ? resolve(JSON.parse(upload.responseText))
      : reject(new ApiError(detail(upload.responseText, upload.status), upload.status));
    upload.onerror = () => reject(new ApiError('上傳中斷，請檢查網路後再試一次。', 0));
    upload.onabort = () => reject(new ApiError('已取消。', 0));
    upload.send(form);
  }).finally(() => { upload = null; });
}

function working(step) {
  notify();
  $('step').textContent = step;
  $('bar').value = 0;
  show('working');
}

async function watch(job, meetingId) {
  const run = ++watching;
  store.set('job', { id: job.id, meetingId });
  let misses = 0;
  while (run === watching) {
    if (job.status === 'done' || job.status === 'failed' || job.status === 'cancelled') return finish(job, meetingId);
    $('step').textContent = job.step;
    $('bar').value = job.progress;
    await new Promise(resolve => setTimeout(resolve, 2500));
    if (run !== watching) return;
    try {
      job = await api(`/api/jobs/${job.id}`);
      misses = 0;
    } catch (error) {
      // 網路短暫中斷時繼續等；伺服器說找不到就停
      if ([401, 404].includes(error.status) || ++misses > 20) {
        store.remove('job');
        home();
        return fail(error);
      }
    }
  }
}

function finish(job, meetingId) {
  store.remove('job');
  const previous = store.get('meetings', []).find(m => m.id === meetingId);
  if (!job.transcript || (previous && job.status !== 'done')) {
    if (previous) openMeeting(previous); else home();
    if (job.status === 'failed') notify(job.error);
    return;
  }
  // 逐字稿好了但會議記錄失敗時，仍保留逐字稿，之後可以重寫
  openMeeting({ ...previous, id: meetingId, title: job.title, date: job.date, transcript: job.transcript, minutes: job.minutes, saved: Date.now() });
  save();
  if (job.status !== 'done') notify(`逐字稿已完成，但會議記錄沒有寫成。${job.error} 可以按「重寫會議記錄」再試。`);
}

/* 結果 */
function save() {
  const meetings = store.get('meetings', []).filter(m => m.id !== current.id);
  try {
    store.set('meetings', [current, ...meetings]);
  } catch {
    notify('瀏覽器空間不足，這份結果沒有存下來，請先下載，並刪除一些舊會議。');
  }
}

function openMeeting(meeting) {
  current = { ...meeting };
  tab = current.minutes ? 'minutes' : 'transcript';
  notify();
  show('result');
  $('name').textContent = [current.title || '會議記錄', current.date].filter(Boolean).join(' ');
  render();
}

function render(editing = false) {
  for (const name of ['minutes', 'transcript']) $(`tab-${name}`).setAttribute('aria-selected', String(name === tab));
  const text = current[tab] || '';
  $('view').hidden = editing;
  $('editor').hidden = !editing;
  $('edit').textContent = editing ? '完成編輯' : '編輯';
  if (editing) { $('editor').value = text; $('editor').focus(); return; }
  $('view').className = tab === 'transcript' ? 'plain' : '';
  if (tab === 'minutes' && text) $('view').innerHTML = DOMPurify.sanitize(marked.parse(text), { FORBID_TAGS: ['style', 'form', 'img'], FORBID_ATTR: ['style'] });
  else $('view').textContent = text || '還沒有會議記錄，請按「重寫會議記錄」。';
}

function switchTab(name) { tab = name; render(); }

/* 事件 */
$('login').onsubmit = async event => {
  event.preventDefault();
  store.set('password', $('password').value.trim());
  try { await api('/api/session'); $('password').value = ''; resume(); } catch (error) { fail(error); }
};
$('logout').onclick = () => { watching++; upload?.abort(); store.remove('password'); notify(); show('login'); };
$('files').onchange = event => choose(event.target.files);
for (const type of ['dragover', 'dragleave', 'drop']) {
  $('drop').addEventListener(type, event => {
    event.preventDefault();
    $('drop').classList.toggle('over', type === 'dragover');
    if (type === 'drop') choose(event.dataTransfer.files);
  });
}
$('upload').onsubmit = async event => {
  event.preventDefault();
  const form = new FormData();
  for (const key of [...REMEMBERED, 'date']) form.append(key, $(key).value);
  for (const file of files) form.append('files', file);
  store.set('settings', Object.fromEntries(REMEMBERED.map(key => [key, $(key).value])));
  working('上傳中');
  try {
    const job = await send(form);
    choose([]);
    $('files').value = '';
    $('date').value = '';
    await watch(job, job.id);
  } catch (error) { home(); fail(error); }
};
$('cancel').onclick = async () => {
  if (upload) return upload.abort();
  const job = store.get('job');
  $('step').textContent = '取消中';
  if (job) await api(`/api/jobs/${job.id}`, { method: 'DELETE' }).catch(fail);
};
$('back').onclick = home;
$('tab-minutes').onclick = () => switchTab('minutes');
$('tab-transcript').onclick = () => switchTab('transcript');
$('edit').onclick = () => render($('editor').hidden);
$('editor').oninput = () => { current[tab] = $('editor').value; save(); };
$('copy').onclick = async () => {
  try { await navigator.clipboard.writeText(current[tab]); $('copy').textContent = '已複製'; }
  catch { $('copy').textContent = '複製失敗'; }
  setTimeout(() => { $('copy').textContent = '複製'; }, 1500);
};
$('download').onclick = () => {
  const link = document.createElement('a');
  const isMinutes = tab === 'minutes';
  link.href = URL.createObjectURL(new Blob([current[tab]], { type: 'text/plain;charset=utf-8' }));
  link.download = `${[current.title || '會議', isMinutes ? '' : '逐字稿', current.date].filter(Boolean).join(' ').replace(/[\\/:*?"<>|]/g, '_')}.${isMinutes ? 'md' : 'txt'}`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
};
$('redo').onclick = async () => {
  const settings = store.get('settings', {});
  const { id, transcript, title, date } = current;
  working('準備中');
  try {
    const job = await api('/api/minutes', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ transcript, title: title || '', date: date || '', names: settings.names || '', agenda: settings.agenda || '' }),
    });
    await watch(job, id);
  } catch (error) { show('result'); fail(error); }
};

async function resume() {
  const settings = store.get('settings', {});
  for (const key of REMEMBERED) $(key).value = settings[key] || '';
  home();
  const pending = store.get('job');
  if (!pending) return;
  try {
    const job = await api(`/api/jobs/${pending.id}`);
    working(job.step);
    await watch(job, pending.meetingId);
  } catch (error) { store.remove('job'); fail(error); }
}

if (encodeToken()) resume(); else show('login');
