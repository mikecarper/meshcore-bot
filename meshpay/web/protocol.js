export const PART_SIZE = 84;
const MAX_PARTS = 48;
const encoder = new TextEncoder();
const tokenPattern = /^cashu[AB][A-Za-z0-9_+/=-]+$/;

export function encode(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
}

export function decode(text) {
  if (!/^[A-Za-z0-9_-]+$/.test(text)) throw new Error('Invalid base64url data.');
  return Uint8Array.from(atob(text.replaceAll('-', '+').replaceAll('_', '/')), char => char.charCodeAt(0));
}

export function tokenInput(text) {
  const token = text.trim().replace(/^cashu:(?:\/\/)?/i, '');
  if (!tokenPattern.test(token)) throw new Error('Use the Cashu token from Minibits (cashuA or cashuB).');
  return token;
}

export async function readCard(text) {
  const serialized = text.trim();
  if (!serialized.startsWith('meshpay1:') || serialized.length > 700) {
    throw new Error('Paste a MeshPay gateway card from your operator.');
  }
  const card = JSON.parse(new TextDecoder().decode(decode(serialized.slice(9))));
  if (
    typeof card.contact !== 'string' || !card.contact.trim() || card.contact.length > 80 ||
    typeof card.test !== 'boolean' || !/^[A-Za-z0-9_-]{8}$/.test(card.gateway)
  ) throw new Error('Invalid gateway card.');
  const exchange = decode(card.exchange);
  const receipts = decode(card.receipts);
  const keys = new Uint8Array(130);
  if (exchange.length !== 65 || receipts.length !== 65) throw new Error('Invalid gateway keys.');
  keys.set(exchange);
  keys.set(receipts, 65);
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', keys));
  if (encode(digest.slice(0, 6)) !== card.gateway) throw new Error('Gateway card fingerprint mismatch.');
  const exchangeKey = await crypto.subtle.importKey('raw', exchange, { name: 'ECDH', namedCurve: 'P-256' }, false, []);
  const verifyKey = await crypto.subtle.importKey(
    'raw', receipts, { name: 'ECDSA', namedCurve: 'P-256' }, false, ['verify'],
  );
  return { ...card, exchangeKey, verifyKey, fingerprint: encode(digest.slice(0, 16)) };
}

export async function preparePayment(card, order, amount, token, transport) {
  if (!/^[A-Za-z0-9_-]{1,40}$/.test(order)) throw new Error('Use 1 to 40 letters, digits, hyphens, or underscores for the order ID.');
  if (!Number.isInteger(amount) || amount < 1 || amount > 1_000_000_000) throw new Error('Enter a whole amount in sats.');
  if (token.length > MAX_PARTS * PART_SIZE) throw new Error('This token is too large for a single MeshPay transfer.');
  const id = encode(crypto.getRandomValues(new Uint8Array(12)));
  const ephemeral = await crypto.subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, true, ['deriveBits']);
  const shared = await crypto.subtle.deriveBits({ name: 'ECDH', public: card.exchangeKey }, ephemeral.privateKey, 256);
  const aad = encoder.encode(`meshpay-v1 ${card.gateway} ${id}`);
  const material = await crypto.subtle.importKey('raw', shared, 'HKDF', false, ['deriveKey']);
  const key = await crypto.subtle.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt: decode(id), info: aad }, material, { name: 'AES-GCM', length: 256 }, false,
    ['encrypt'],
  );
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const expires = Math.floor(Date.now() / 1000) + 24 * 3600;
  const plaintext = encoder.encode(JSON.stringify({ order, amount, token, expires }));
  const sealed = new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-GCM', iv, additionalData: aad }, key, plaintext));
  const ephemeralPublic = new Uint8Array(await crypto.subtle.exportKey('raw', ephemeral.publicKey));
  const envelope = new Uint8Array(77 + sealed.length);
  envelope.set(ephemeralPublic);
  envelope.set(iv, 65);
  envelope.set(sealed, 77);
  const encoded = encode(envelope);
  const total = Math.ceil(encoded.length / PART_SIZE);
  if (total > MAX_PARTS) throw new Error('This token needs too many packets. Create a smaller Cashu token.');
  const packets = Array.from({ length: total }, (_, index) => {
    const part = encoded.slice(index * PART_SIZE, (index + 1) * PART_SIZE);
    return `mp1 p ${card.gateway} ${id} ${index + 1}/${total} ${part}`;
  });
  return { id, order, amount, transport, expires, packets, reply: '' };
}

export function query(card, payment) {
  return `mp1 q ${card.gateway} ${payment.id}`;
}

const replyPattern = /(?:^|\s)mp1 r ([A-Za-z0-9_-]{16}) (p[1-9][0-9]{0,15}|m[A-Za-z0-9_-]{8}|w|x) ([A-Za-z0-9_-]{86})(?=\s|$)/g;

export async function verifyReply(card, payment, text) {
  const matches = [...text.matchAll(replyPattern)].filter(match => match[1] === payment.id);
  if (!matches.length) throw new Error('No MeshPay reply matches this transfer ID.');
  for (const [, id, status, signature] of matches.reverse()) {
    const body = `mp1 r ${id} ${status}`;
    const signed = encoder.encode(status.startsWith('p') ? `${body} ${payment.order}` : body);
    if (!await crypto.subtle.verify({ name: 'ECDSA', hash: 'SHA-256' }, card.verifyKey, decode(signature), signed)) continue;
    const wire = `mp1 r ${id} ${status} ${signature}`;
    if (status.startsWith('p')) {
      const amount = Number(status.slice(1));
      if (!Number.isSafeInteger(amount) || amount < payment.amount) throw new Error('Receipt amount is below the amount due.');
      return { state: 'paid', amount, wire };
    }
    if (status.startsWith('m')) {
      const bitmap = decode(status.slice(1));
      const missing = payment.packets.map((_, index) => index).filter(index => bitmap[index >> 3] & (1 << (index & 7)));
      if (!missing.length) throw new Error('The gateway request does not match this batch.');
      return { state: 'missing', missing, wire };
    }
    return { state: status === 'w' ? 'pending' : 'rejected', wire };
  }
  throw new Error('The reply signature does not match your saved gateway.');
}
