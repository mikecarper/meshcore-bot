import {
  Amount,
  JSONInt,
  Mint,
  MintOperationError,
  Wallet,
  deserializeSwapPreview,
  getEncodedToken,
  getTokenMetadata,
  serializeSwapPreview,
} from '@cashu/cashu-ts';

class InvalidPayment extends Error {}

function mintUrl(value) {
  const url = new URL(value);
  if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash) {
    throw new InvalidPayment();
  }
  return url.href.replace(/\/+$/, '');
}

function openMint(base) {
  return new Mint(base, {
    async customRequest({ endpoint, requestBody, headers, method }) {
      const url = new URL(endpoint);
      if (!url.href.startsWith(base + '/')) throw new InvalidPayment();
      const response = await fetch(url, {
        method: method || (requestBody ? 'POST' : 'GET'),
        headers: { 'Content-Type': 'application/json', ...headers },
        body: requestBody ? JSONInt.stringify(requestBody) : undefined,
        redirect: 'error',
        signal: AbortSignal.timeout(10_000),
      });
      const data = JSONInt.parse(await response.text());
      if (!response.ok || typeof data.code === 'number') {
        if (typeof data.code === 'number') throw new MintOperationError(data.code, 'Mint declined the operation');
        throw new Error('Mint request failed');
      }
      return data;
    },
  });
}

function metadata(token) {
  try {
    const result = getTokenMetadata(token);
    return { ...result, mint: mintUrl(result.mint) };
  } catch {
    throw new InvalidPayment();
  }
}

async function prepare({ token, amount, limit, allowedMints }) {
  const info = metadata(token);
  if (!allowedMints.map(mintUrl).includes(info.mint) || info.unit !== 'sat' ||
      info.amount.toBigInt() < BigInt(amount) || info.amount.toBigInt() > BigInt(limit)) {
    throw new InvalidPayment();
  }
  const wallet = new Wallet(openMint(info.mint));
  await wallet.loadMint();
  const swap = await wallet.prepareSwapToReceive(token);
  const net = swap.keepOutputs.reduce((sum, output) => sum + Amount.from(output.blindedMessage.amount).toNumber(), 0);
  if (net < amount) throw new InvalidPayment();
  return { mint: info.mint, swap: serializeSwapPreview(swap), net };
}

async function restore(mint, wallet, outputs) {
  const restored = await mint.restore({ outputs: outputs.map(output => output.blindedMessage) });
  if (!restored.outputs.length) return null;
  const signatures = new Map(restored.outputs.map((output, index) => [output.B_, restored.signatures[index]]));
  if (!outputs.every(output => signatures.has(output.blindedMessage.B_))) throw new Error('Incomplete restore');
  return outputs.map(output => {
    const signature = signatures.get(output.blindedMessage.B_);
    return output.toProof(signature, wallet.getKeyset(signature.id));
  });
}

async function complete({ preview, recover, allowedMints }) {
  const url = mintUrl(preview.mint);
  if (!allowedMints.map(mintUrl).includes(url)) throw new InvalidPayment();
  const mint = openMint(url);
  const wallet = new Wallet(mint);
  await wallet.loadMint();
  const swap = deserializeSwapPreview(preview.swap);
  const recovered = recover ? await restore(mint, wallet, swap.keepOutputs) : null;
  let proofs = recovered;
  if (!proofs) {
    try {
      proofs = (await wallet.completeSwap(swap)).keep;
    } catch (error) {
      if (!(error instanceof MintOperationError) || error.code !== 11001) throw error;
      proofs = await restore(mint, wallet, swap.keepOutputs);
      if (!proofs) throw error;
    }
  }
  const amount = proofs.reduce((sum, proof) => sum + Amount.from(proof.amount).toNumber(), 0);
  if (amount !== preview.net || !proofs.length) throw new Error('Unexpected swap result');
  return { token: getEncodedToken({ mint: url, unit: 'sat', proofs }), amount };
}

try {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const request = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  const result = request.operation === 'prepare' ? await prepare(request) : await complete(request);
  process.stdout.write(JSON.stringify({ status: 'ok', ...result }));
} catch (error) {
  // Details from a mint can contain token data. Return only status classes.
  const status = error instanceof InvalidPayment ? 'invalid'
    : error instanceof MintOperationError && error.code === 11001 ? 'spent' : 'pending';
  process.stdout.write(JSON.stringify({ status }));
}
