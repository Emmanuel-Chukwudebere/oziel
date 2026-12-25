# Oziel Blind E2EE Relay (Cloudflare Workers + Durable Objects + R2)

Routes opaque ciphertext between your Windows host and `https://oziel.vercel.app` (or the optional Android app) with **zero email, zero passwords, and zero plaintext access**.

## Deploy

```bash
cd relay
npm install
npx wrangler r2 bucket create oziel-encrypted-blobs
npx wrangler deploy
```

Set the deployed `wss://<worker>.workers.dev` URL as your relay URL in Oziel desktop config and on `oziel.vercel.app`.
