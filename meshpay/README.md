# MeshPay

Accept a Minibits Cashu token from an offline phone. A MeshCore companion carries the payment to this bot, which redeems it with the mint over Starlink and returns a signed receipt. The companion and repeaters use stock MeshCore firmware.

## Set up the gateway

Use the MeshCore Bot setup instructions in the [repository README](../README.md). On the gateway Pi, connect a stock Companion USB radio and configure the bot's serial connection. A Wi-Fi Companion on the same LAN also works via the bot's TCP connection. Give the Pi access to the configured mint over Starlink.

From the checkout, use Node.js 22.4 or newer to install the Cashu backend and create the gateway card.

```sh
npm ci --prefix meshpay/mint
.venv/bin/python -m modules.meshpay init --contact 'MeshPay Gateway'
```

Use the actual MeshCore contact name in the card. Give sellers the public card and confirm the fingerprint through a trusted channel. Run these commands as the bot's service user if using systemd. The Node executable must be on that user's PATH.

Add the following section to the bot's `config.ini` and restart the bot.

```ini
[MeshPay_Command]
enabled = true
state_dir = data/meshpay
allowed_mints = https://testnut.cashu.space
max_sats = 10000
```

- **DMs.** Keep `[Channels] respond_to_dms = true` and add the gateway as a MeshCore contact.
- **Flood.** Add `#meshpay` to the gateway radio and to the sender's companion. The plugin handles payment frames on that channel. The bot's existing hop and flood-scope rules still apply. If you set an incoming scope allowlist, include `*` for unscoped flood. Keep both radio display names to about 20 ASCII bytes for room in the packet, including regional flood.
- **Service installs.** Set `state_dir` to an absolute path owned by the bot service user and use the same path with `python -m modules.meshpay --state-dir <path>`. If the bot was installed from a wheel, point `mint_backend` at the absolute path to `meshpay/mint/backend.mjs` in this checkout.

## Install on a phone

Serve the contents of [web/](web/) under a trusted HTTPS URL. All files are static and can be served from the Pi or any HTTPS static host. The page never calls the gateway or mint over HTTP. For desktop development, start a localhost server with the command below.

```sh
python -m http.server 8764 --bind 127.0.0.1 --directory meshpay/web
```

1. On **iOS**, open the HTTPS page in Safari, tap **Share**, then **Add to Home Screen**. On **Android**, open it in Chrome and choose **Install app** or **Add to Home screen**.
2. Open the installed app while you still have an internet connection. Wait for **Offline ready**, then paste and save the gateway card inside the installed app. Check its fingerprint with the operator.
3. For an offline test, turn internet access off on the phone and keep its MeshCore radio connected, for example over Bluetooth.

## Make a test payment

The default gateway accepts the [Testnut test mint](https://testnut.cashu.space/). Add that mint to Minibits and obtain simulated sats before going offline. Testnut simulates Lightning payment. Leave the test invoice to the fake backend and use simulated sats only. Mint fees may reduce the amount received. For example, fund a 64-sat token and enter a 60-sat order to cover a small fee.

1. Enter an order ID and the amount due. Scan a Cashu token QR, upload a QR photo, or paste the token text. Choose **Direct message** or **#meshpay flood**, then tap **Encrypt and split**.
2. In the MeshCore app, paste each packet as its own message. Send the whole batch. The helper retains encrypted packets, so you can switch routes or resend the same transfer without making another Cashu token.
3. Paste the bot's reply into **Check gateway reply**. The helper verifies it with the gateway's pinned signing key. A signed resend request selects only the missing packets. A verified receipt shows the sats actually received.
4. **Copy status request** if the last packet or receipt was lost. Use the same route or switch to the other route. If all fragments were lost, or an incomplete batch expired, resend the whole batch. If status is pending, poll again when the gateway can reach the mint.

The helper uses the clipboard with the stock MeshCore app. Scanning, encryption, packet recovery, and receipt verification work on the phone without internet after installation. The paid receipt is the confirmation. A radio send or a repeater echo only describes radio delivery.

## Operate the merchant wallet

```sh
.venv/bin/python -m modules.meshpay list
.venv/bin/python -m modules.meshpay export TRANSFER_ID redeemed.cashu
```

The export command writes the redeemed ecash to a new mode-0600 file. Import it into the merchant's Cashu wallet. An export contains spendable funds. Re-exporting a payment produces the same token. Store the gateway state directory privately and back it up as a unit. It holds the gateway identity, signed receipts, swap recovery data, and spendable ecash.

To use a live mint, set an explicit trusted HTTPS mint URL in `allowed_mints` and issue a live card with `init --live`. Keep test and live gateways in separate state directories. Make sure the sender selects that mint in Minibits.

## Protocol details

Both transports send `mp1 p` frames containing ciphertext. The browser uses ephemeral P-256 ECDH, HKDF-SHA256 and AES-GCM, then splits the encrypted result into numbered parts. The signed `mp1 r` reply binds a random transfer ID and status to the gateway's separate P-256 signing key. A paid receipt also signs the amount and order ID. The order ID stays out of the public message because both the phone and the gateway already know it. Public flood peers can see the transfer ID, packet metadata, and signed amount.

Partial batches expire after 30 minutes. Phones build transfer envelopes that last up to 24 hours. Pending swaps retain their exact blinded outputs for retry and NUT-09 recovery. When the mint returns fresh proofs, the gateway persists them and the receipt together. If Starlink or the mint is unreachable, the phone can request status to resume. The gateway treats a signed pending reply as pending. Neither the bot nor the browser needs a Lightning node of its own.
