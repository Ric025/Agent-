// 弹出窗口：看连没连上、贴配对码、断开 / 连接。
const $ = (id) => document.getElementById(id);
const WORDS = { connected: '已连上这台电脑上的助手', connecting: '正在连接…', error: '没连上', off: '已断开' };

async function refresh() {
  const r = await chrome.runtime.sendMessage({ type: 'status' }).catch(() => null);
  const st = (r && r.status) || { state: 'off', detail: '' };
  $('dot').className = 'dot ' + (st.state === 'connected' ? 'ok' : st.state === 'connecting' ? 'wait' : st.state === 'error' ? 'err' : '');
  $('state').textContent = (WORDS[st.state] || st.state) + (st.state === 'connected' && r ? '（「助手」组里 ' + r.tabs + ' 个标签页）' : '');
  $('detail').hidden = !st.detail;
  $('detail').textContent = st.detail || '';
  $('toggle').textContent = st.state === 'off' ? '连接' : '断开';
}

$('pair').addEventListener('click', async () => {
  $('err').textContent = '';
  const code = $('code').value.trim();
  if (!code) { $('err').textContent = '先把配对码贴进来'; $('code').focus(); return; }
  const r = await chrome.runtime.sendMessage({ type: 'pair', code });
  if (!r || !r.ok) { $('err').textContent = (r && r.error) || '没保存成'; return; }
  $('code').value = '';
  setTimeout(refresh, 600);
});

$('toggle').addEventListener('click', async () => {
  const off = $('toggle').textContent === '连接';
  await chrome.runtime.sendMessage({ type: off ? 'connect' : 'disconnect' });
  setTimeout(refresh, 400);
});

refresh();
setInterval(refresh, 1500);
