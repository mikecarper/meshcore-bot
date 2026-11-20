import { encode, preparePayment, query, readCard, tokenInput, verifyReply } from './protocol.js';

const el = id => document.getElementById(id);
const KEY = 'meshpay.state.v1';
let saved = {};
try { saved = JSON.parse(localStorage.getItem(KEY)) || {}; } catch { /* start with a new profile */ }
let drafts = Array.isArray(saved.drafts) ? saved.drafts : [];
let gateway;
let current;
let indices = [];
let next = 0;
let stream;
let scanFrame;
let installPrompt;

function store() {
  localStorage.setItem(KEY, JSON.stringify({ card: saved.card, selected: current?.id, drafts }));
}

function notice(id, text = '', kind = '') {
  const node = el(id);
  node.textContent = text;
  node.hidden = !text;
  node.className = ['notice', kind].filter(Boolean).join(' ');
}

function selectDraft(id) {
  const available = drafts.filter(draft => draft.gateway === gateway?.fingerprint);
  current = available.find(draft => draft.id === id) || available[0];
  el('draft').replaceChildren(...available.map(draft => new Option(
    `${draft.order} - ${draft.amount} sats`, draft.id, false, draft === current,
  )));
  el('packet-panel').hidden = !current;
  el('packet-empty').hidden = !!current;
  el('packet-count').hidden = !current;
  el('verify-button').disabled = !current;
  notice('send-feedback');
  notice('result');
  if (!current) return;
  el('transfer-id').textContent = current.id;
  el('packet-count').textContent = `${current.packets.length} packets`;
  renderRoute();
  renderPackets();
  if (current.reply) {
    const draft = current;
    verifyReply(gateway, draft, draft.reply).then(result => {
      if (current === draft) renderReply(result);
    }).catch(() => {
      if (current === draft) notice('result', 'The saved reply could not be verified.', 'error');
    });
  }
}

function renderRoute() {
  const flood = current.transport === 'flood';
  el('send-instructions').textContent = flood
    ? 'Post each packet as its own message in #meshpay. Use the same channel for status requests.'
    : `Send each packet as its own MeshCore DM to ${gateway.contact}. Use the same chat for status requests.`;
  el('switch-route').textContent = flood ? 'Switch to DM' : 'Switch to #meshpay';
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const field = document.createElement('textarea');
    field.value = text;
    field.className = 'visually-hidden';
    document.body.append(field);
    field.select();
    const ok = document.execCommand('copy');
    field.remove();
    if (!ok) throw new Error('Clipboard access failed. Select and copy the packet text.');
  }
}

async function copyPacket(index, button) {
  try {
    await copy(current.packets[index]);
    if (button) button.textContent = 'Copied';
    notice('send-feedback', `Packet ${index + 1} copied. Paste it as one message in MeshCore.`, 'good');
    if (indices[next] === index) next += 1;
    updateNext();
  } catch (error) {
    notice('send-feedback', error.message, 'error');
  }
}

function updateNext() {
  el('copy-next').disabled = next >= indices.length;
  el('copy-next').textContent = indices[next] === undefined ? 'Batch copied' : `Copy packet ${indices[next] + 1}`;
}

function renderPackets(missing) {
  indices = missing || current.packets.map((_, index) => index);
  next = 0;
  el('packet-list').replaceChildren(...indices.map(index => {
    const row = document.createElement('div');
    row.className = 'packet';
    const info = document.createElement('div');
    info.className = 'packet-text';
    const title = document.createElement('strong');
    title.textContent = `Packet ${index + 1} of ${current.packets.length}`;
    const code = document.createElement('code');
    code.textContent = current.packets[index];
    info.append(title, code);
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = 'Copy';
    button.setAttribute('aria-label', `Copy packet ${index + 1}`);
    button.addEventListener('click', () => copyPacket(index, button));
    row.append(info, button);
    return row;
  }));
  el('show-all').hidden = !missing;
  updateNext();
}

function renderReply(reply) {
  if (reply.state === 'missing') {
    renderPackets(reply.missing);
    notice('result', `Verified resend request. Send packet${reply.missing.length === 1 ? '' : 's'} ${reply.missing.map(i => i + 1).join(', ')}.`);
  } else if (reply.state === 'paid') {
    notice('result', `Signed receipt verified. Order ${current.order} received ${reply.amount} sats.`, 'good');
  } else if (reply.state === 'pending') {
    notice('result', 'Signed status verified. Redemption is pending. Ask for status again when the gateway is online.');
  } else {
    notice('result', 'Signed status verified. The gateway rejected this payment. Check the amount, mint, and token state.', 'error');
  }
}

function setGateway(card, original) {
  gateway = card;
  saved.card = original;
  el('gateway-card').value = original;
  el('gateway-chip').hidden = false;
  el('gateway-name').textContent = card.contact;
  el('gateway-mode').textContent = card.test ? 'Test gateway' : 'Live gateway';
  el('gateway-summary').textContent = card.fingerprint;
  el('gateway-panel').open = false;
  el('prepare-button').disabled = false;
  selectDraft(saved.selected);
}

el('gateway-form').addEventListener('submit', async event => {
  event.preventDefault();
  try {
    const original = el('gateway-card').value.trim();
    setGateway(await readCard(original), original);
    store();
    notice('gateway-feedback', 'Gateway saved.', 'good');
  } catch (error) {
    notice('gateway-feedback', error.message, 'error');
  }
});

el('order').value = encode(crypto.getRandomValues(new Uint8Array(6)));
el('payment-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = el('prepare-button');
  button.disabled = true;
  try {
    const order = el('order').value.trim();
    const amount = Number(el('amount').value);
    const token = tokenInput(el('token').value);
    const transport = new FormData(event.currentTarget).get('route');
    const draft = await preparePayment(gateway, order, amount, token, transport);
    drafts.unshift({ ...draft, gateway: gateway.fingerprint });
    selectDraft(draft.id);
    try {
      store();
    } catch {
      drafts.shift();
      selectDraft();
      throw new Error('Could not save this payment. Free up browser storage and try again.');
    }
    el('token').value = '';
    el('order').value = encode(crypto.getRandomValues(new Uint8Array(6)));
    el('amount').value = '';
    notice('prepare-feedback', `Saved ${draft.packets.length} encrypted packets for order ${order}.`, 'good');
    el('dispatch-title').focus();
  } catch (error) {
    notice('prepare-feedback', error.message, 'error');
  } finally {
    button.disabled = false;
  }
});

el('draft').addEventListener('change', () => {
  el('receipt').value = '';
  selectDraft(el('draft').value);
  store();
});
el('copy-next').addEventListener('click', () => copyPacket(indices[next]));
el('copy-query').addEventListener('click', async () => {
  try {
    await copy(query(gateway, current));
    notice('send-feedback', 'Status request copied. Send it in the same MeshCore chat.', 'good');
  } catch (error) { notice('send-feedback', error.message, 'error'); }
});
el('switch-route').addEventListener('click', () => {
  current.transport = current.transport === 'flood' ? 'dm' : 'flood';
  renderRoute();
  store();
});
el('show-all').addEventListener('click', () => renderPackets());

el('reply-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (!current) return;
  try {
    const draft = current;
    const reply = await verifyReply(gateway, draft, el('receipt').value);
    if (draft !== current) return;
    const savedReply = draft.reply ? await verifyReply(gateway, draft, draft.reply) : null;
    const latest = savedReply?.state === 'paid' ? savedReply : reply;
    draft.reply = latest.wire;
    store();
    renderReply(latest);
  } catch (error) {
    notice('result', error.message, 'error');
  }
});

const canvas = document.createElement('canvas');
const context = canvas.getContext('2d', { willReadFrequently: true });

function readQr(image, width, height) {
  if (!width || !height) return '';
  const scale = Math.min(1, 1440 / Math.max(width, height));
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  context.drawImage(image, 0, 0, canvas.width, canvas.height);
  const pixels = context.getImageData(0, 0, canvas.width, canvas.height);
  return globalThis.jsQR(pixels.data, canvas.width, canvas.height)?.data || '';
}

function setToken(value) {
  el('token').value = tokenInput(value);
  notice('prepare-feedback', 'Cashu QR scanned.', 'good');
}

function closeCamera() {
  cancelAnimationFrame(scanFrame);
  stream?.getTracks().forEach(track => track.stop());
  stream = null;
  el('camera').srcObject = null;
  el('camera-panel').hidden = true;
}

el('scan').addEventListener('click', async () => {
  try {
    if (stream) return;
    stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'environment' } }, audio: false });
    const video = el('camera');
    video.srcObject = stream;
    el('camera-panel').hidden = false;
    await video.play();
    let lastFrame = 0;
    const scan = time => {
      if (time - lastFrame > 150 && video.readyState >= 2) {
        lastFrame = time;
        try {
          const result = readQr(video, video.videoWidth, video.videoHeight);
          if (result) {
            setToken(result);
            closeCamera();
            return;
          }
        } catch (error) {
          notice('prepare-feedback', error.message, 'error');
        }
      }
      scanFrame = requestAnimationFrame(scan);
    };
    scanFrame = requestAnimationFrame(scan);
  } catch {
    closeCamera();
    notice('prepare-feedback', 'Camera unavailable. Use a QR photo or paste the Cashu token.', 'error');
  }
});

el('stop-camera').addEventListener('click', closeCamera);
document.addEventListener('visibilitychange', () => { if (document.hidden) closeCamera(); });
el('image-file').addEventListener('change', async event => {
  const file = event.currentTarget.files[0];
  if (!file) return;
  closeCamera();
  const url = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    const data = readQr(image, image.naturalWidth, image.naturalHeight);
    if (!data) throw new Error('No QR found. Try a sharper photo or paste the token.');
    setToken(data);
  } catch (error) { notice('prepare-feedback', error.message, 'error'); }
  finally {
    URL.revokeObjectURL(url);
    el('image-file').value = '';
  }
});

window.addEventListener('beforeinstallprompt', event => {
  event.preventDefault();
  installPrompt = event;
});
el('install-button').addEventListener('click', async () => {
  if (installPrompt) {
    await installPrompt.prompt();
    installPrompt = null;
  } else {
    el('install-help').showModal();
  }
});

const offline = el('offline-state');
offline.dataset.ready = 'false';
if (window.isSecureContext && 'serviceWorker' in navigator) {
  navigator.serviceWorker.register('./sw.js').then(async registration => {
    await navigator.serviceWorker.ready;
    if (registration.active) {
      offline.textContent = 'Offline ready';
      offline.dataset.ready = 'true';
    }
  }).catch(() => { offline.textContent = 'Offline setup failed'; });
} else {
  offline.textContent = 'HTTPS required';
}
el('gateway-panel').open = true;
if (saved.card) {
  readCard(saved.card).then(card => setGateway(card, saved.card)).catch(() => {
    notice('gateway-feedback', 'Reimport your gateway card to continue.', 'error');
  });
}
