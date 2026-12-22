const $ = id => document.getElementById(id);
const store = {
  get(key, fallback = null) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { localStorage.setItem(key, JSON.stringify(value)); },
  remove(key) { localStorage.removeItem(key); },
};
const REMEMBERED = ['title', 'names', 'agenda'];
const CHUNK = 8 * 1024 * 1024;
let files = [], current = null, tab = 'minutes', task = null;

class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

function show(id) {
  for (const view of ['login', 'settings', 'home', 'working', 'result']) $(view).hidden = view !== id;
  $('nav').hidden = id === 'login' || id === 'working';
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
  } catch (error) {
    if (options.signal?.aborted) throw error;
    throw new ApiError('連不上伺服器，請檢查網路。', 0);
  }
  if (!response.ok) throw new ApiError(detail(await response.text(), response.status), response.status);
  return response.json();
}

// HTTP 標頭只能放 ASCII，密碼先編碼，伺服器再還原
const encodeToken = () => encodeURIComponent(store.get('password', ''));

function fail(error) {
  if (error.status === 401) {
    current = null;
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

/* 轉換流程 */
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

/** 執行一段可以取消的工作；取消時安靜地回到首頁。 */
async function run(step, work) {
  const controller = task = new AbortController();
  notify();
  $('step').textContent = step;
  $('bar').value = 0;
  show('working');
  try {
    await work(controller.signal);
  } catch (error) {
    store.remove('job');
    if (current) openMeeting(current); else home();
    if (!controller.signal.aborted) fail(error);
  } finally {
    if (task === controller) task = null;
  }
}

/** 分段上傳。網路不穩時每段最多重試幾次，伺服器會忽略重複的分段。 */
async function sendFiles(job, signal) {
  const total = files.reduce((sum, file) => sum + file.size, 0);
  let sent = 0;
  for (const [index, file] of files.entries()) {
    let offset = 0;
    for (let failures = 0; offset < file.size;) {
      try {
        const { received } = await api(`/api/jobs/${job.id}/files/${index}?offset=${offset}`, {
          method: 'PUT', signal, body: file.slice(offset, offset + CHUNK), headers: { 'Content-Type': 'application/octet-stream' },
        });
        sent += received - offset;
        offset = received;
        failures = 0;
      } catch (error) {
        if (signal.aborted || (error.status && error.status < 500) || ++failures > 4) throw error;
        await pause(1000 * 2 ** failures);
      }
      $('bar').value = sent / total;
      $('step').textContent = `上傳中 ${Math.round(100 * sent / total)}%`;
    }
  }
}

async function follow(job, meeting, signal) {
  store.set('job', { id: job.id, meeting });
  signal.addEventListener('abort', () => api(`/api/jobs/${job.id}`, { method: 'DELETE' }).catch(() => {}));
  for (let misses = 0; ['uploading', 'queued', 'running'].includes(job.status);) {
    $('step').textContent = job.step;
    $('bar').value = job.progress;
    await pause(2500);
    signal.throwIfAborted();
    try {
      job = await api(`/api/jobs/${job.id}`, { signal });
      misses = 0;
    } catch (error) {
      // 網路短暫中斷時繼續等；伺服器說找不到就停
      if ([401, 404].includes(error.status) || ++misses > 20) throw error;
    }
  }
  if (job.status !== 'done') throw new Error(job.error || '工作已取消。');
  // 逐字稿一到手就先存，之後會議記錄失敗也不會白等
  current = { ...meeting, id: job.id, date: meeting.date || job.facts.date, facts: job.facts, transcript: job.transcript, minutes: '', saved: Date.now() };
  save();
  store.remove('job');
  await minutes(signal);
}

async function minutes(signal) {
  const key = store.get('gemini', '');
  if (!key) {
    openMeeting(current);
    return notify('還沒有設定 Gemini 金鑰，所以只有逐字稿。到「設定」填好後，按「重寫會議記錄」。');
  }
  $('bar').removeAttribute('value');
  const { names, agenda } = store.get('settings', {});
  const text = await writeMinutes({ ...current, names, agenda }, key, { signal, onStep: step => { $('step').textContent = step; } });
  current = { ...current, minutes: text, saved: Date.now() };
  openMeeting(current);
  save();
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
$('logout').onclick = () => { current = null; store.remove('password'); store.remove('gemini'); notify(); show('login'); };
$('open-settings').onclick = () => { notify(); $('key').value = store.get('gemini', ''); show('settings'); };
$('settings').onsubmit = event => {
  event.preventDefault();
  store.set('gemini', $('key').value.trim());
  $('key').value = '';
  if (current) openMeeting(current); else home();
};
$('skip').onclick = () => { $('key').value = ''; store.set('gemini', store.get('gemini', '')); if (current) openMeeting(current); else home(); };
$('files').onchange = event => choose(event.target.files);
for (const type of ['dragover', 'dragleave', 'drop']) {
  $('drop').addEventListener(type, event => {
    event.preventDefault();
    $('drop').classList.toggle('over', type === 'dragover');
    if (type === 'drop') choose(event.dataTransfer.files);
  });
}
$('upload').onsubmit = event => {
  event.preventDefault();
  store.set('settings', Object.fromEntries(REMEMBERED.map(key => [key, $(key).value.trim()])));
  const meeting = { title: $('title').value.trim(), date: $('date').value };
  run('上傳中', async signal => {
    let job = await api('/api/jobs', {
      method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ files: files.map(({ name, size }) => ({ name, size })) }),
    });
    try {
      await sendFiles(job, signal);
      job = await api(`/api/jobs/${job.id}/start`, { method: 'POST', signal });
    } catch (error) {
      api(`/api/jobs/${job.id}`, { method: 'DELETE' }).catch(() => {});
      throw error;
    }
    choose([]);
    $('files').value = '';
    $('date').value = '';
    await follow(job, meeting, signal);
  });
};
$('cancel').onclick = () => { $('step').textContent = '取消中'; task?.abort(); };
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
$('redo').onclick = () => run('準備中', minutes);

async function resume() {
  const settings = store.get('settings', {});
  for (const key of REMEMBERED) $(key).value = settings[key] || '';
  home();
  const pending = store.get('job');
  if (pending) {
    run('重新連線', async signal => follow(await api(`/api/jobs/${pending.id}`, { signal }), pending.meeting, signal));
  } else if (store.get('gemini') === null) {
    show('settings');
  }
}

// 在自己電腦啟動時，launch.py 會用網址的 # 帶入密碼；這部分不會傳到伺服器
const local = location.hash.match(/^#local=([\w-]+)$/);
if (local) {
  store.set('password', local[1]);
  history.replaceState(null, '', location.pathname);
}
if (encodeToken()) resume(); else show('login');
