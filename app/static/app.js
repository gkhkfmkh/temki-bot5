const $ = (id) => document.getElementById(id);
let expiry = 0;
let countdownTimer = null;

function show(view) {
  $('loginView').classList.toggle('hidden', view !== 'login');
  $('chatView').classList.toggle('hidden', view !== 'chat');
  $('status').classList.toggle('hidden', view !== 'chat');
}
function addMessage(role, text) {
  const welcome = document.querySelector('.welcome');
  if (welcome) welcome.remove();
  const node = document.createElement('div');
  node.className = `bubble ${role}`;
  const who = document.createElement('div');
  who.className = 'who';
  who.textContent = role === 'user' ? 'Вы' : 'ИИ';
  const body = document.createElement('div');
  body.textContent = text;
  node.append(who, body);
  $('messages').appendChild(node);
  $('messages').scrollTop = $('messages').scrollHeight;
}
async function api(url, options = {}) {
  const response = await fetch(url, { credentials: 'same-origin', ...options, headers: { 'Content-Type': 'application/json', ...(options.headers || {}) } });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Ошибка ${response.status}`);
  return data;
}
function startCountdown() {
  if (countdownTimer) clearInterval(countdownTimer);
  const tick = () => {
    const left = Math.max(0, expiry - Math.floor(Date.now() / 1000));
    const h = String(Math.floor(left / 3600)).padStart(2, '0');
    const m = String(Math.floor((left % 3600) / 60)).padStart(2, '0');
    const s = String(left % 60).padStart(2, '0');
    $('timeLeft').textContent = left > 0 ? `Осталось ${h}:${m}:${s}` : 'Срок доступа закончился';
    if (left <= 0) {
      $('messageInput').disabled = true;
      $('sendBtn').disabled = true;
      $('timeLeft').style.color = '#ff8e8e';
      clearInterval(countdownTimer);
    }
  };
  tick(); countdownTimer = setInterval(tick, 1000);
}
async function loadChat() {
  const me = await api('/api/me');
  expiry = me.expires_at;
  show('chat'); startCountdown();
  const data = await api('/api/history');
  if (data.messages.length) {
    $('messages').innerHTML = '';
    for (const msg of data.messages) addMessage(msg.role, msg.content);
  }
}
$('loginForm').addEventListener('submit', async (event) => {
  event.preventDefault(); $('loginError').textContent = '';
  const button = $('loginForm').querySelector('button'); button.disabled = true; button.textContent = 'Проверяем…';
  try {
    await api('/api/auth/redeem', { method: 'POST', body: JSON.stringify({ code: $('code').value }) });
    await loadChat();
  } catch (error) { $('loginError').textContent = error.message; }
  finally { button.disabled = false; button.textContent = 'Открыть чат'; }
});
$('chatForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  const message = $('messageInput').value.trim(); if (!message) return;
  $('messageInput').value = ''; addMessage('user', message);
  $('sendBtn').disabled = true; $('messageInput').disabled = true;
  const waiting = document.createElement('div'); waiting.className = 'bubble assistant'; waiting.textContent = 'Думаю…'; $('messages').appendChild(waiting); $('messages').scrollTop = $('messages').scrollHeight;
  try {
    const data = await api('/api/chat', { method: 'POST', body: JSON.stringify({ message }) });
    waiting.remove(); addMessage('assistant', data.answer);
  } catch (error) {
    waiting.remove(); addMessage('assistant', error.message);
    if (error.message.includes('Срок доступа') || error.message.includes('Access expired')) {
      $('messageInput').disabled = true; $('sendBtn').disabled = true;
    }
  } finally {
    if (expiry > Math.floor(Date.now() / 1000)) { $('sendBtn').disabled = false; $('messageInput').disabled = false; $('messageInput').focus(); }
  }
});
$('logoutBtn').addEventListener('click', async () => {
  await api('/api/auth/logout', { method: 'POST', body: '{}' }).catch(() => {});
  if (countdownTimer) clearInterval(countdownTimer);
  show('login'); $('messages').innerHTML = '<div class="welcome"><div class="spark">✦</div><h2>Чем помочь?</h2><p>Задайте вопрос, попросите объяснить тему или помочь с текстом и кодом.</p></div>';
});
$('clearBtn').addEventListener('click', async () => {
  if (!confirm('Удалить историю этого чата?')) return;
  await api('/api/history', { method: 'DELETE' });
  $('messages').innerHTML = '<div class="welcome"><div class="spark">✦</div><h2>Чем помочь?</h2><p>История очищена.</p></div>';
});
(async () => {
  try { await loadChat(); }
  catch { show('login'); }
})();
