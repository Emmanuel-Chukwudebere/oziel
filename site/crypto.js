/**
 * Oziel browser-side WebCrypto E2EE helper (byte-compatible with oziel/pairing.py).
 * No email, no password, no plaintext keys ever sent to the relay.
 */
const SAS_EMOJI = [
  "🔥", "🌊", "🌙", "⭐", "🍀", "🔑", "🛡️", "⚡",
  "🎯", "🧩", "🚀", "💎", "🌿", "🎧", "📷", "🧭",
];

export function b64uEncode(bytes) {
  const arr = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  let bin = "";
  for (let i = 0; i < arr.length; i++) bin += String.fromCharCode(arr[i]);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

export function b64uDecode(text) {
  const pad = "=".repeat((4 - (text.length % 4)) % 4);
  const std = (text + pad).replace(/-/g, "+").replace(/_/g, "/");
  const bin = atob(std);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export async function generateX25519Keypair() {
  const kp = await crypto.subtle.generateKey({ name: "X25519" }, true, ["deriveBits"]);
  const pubRaw = new Uint8Array(await crypto.subtle.exportKey("raw", kp.publicKey));
  return { privateKey: kp.privateKey, publicKeyRaw: pubRaw, publicKeyB64: b64uEncode(pubRaw) };
}

export async function deriveSasAndKey(privateKey, hostEphPubB64, clientPubRaw, pairingId) {
  const hostPubRaw = b64uDecode(hostEphPubB64);
  const hostPub = await crypto.subtle.importKey("raw", hostPubRaw, { name: "X25519" }, false, []);
  const shared = new Uint8Array(
    await crypto.subtle.deriveBits({ name: "X25519", public: hostPub }, privateKey, 256)
  );
  const saltInput = new Uint8Array(hostPubRaw.length + clientPubRaw.length);
  saltInput.set(hostPubRaw, 0);
  saltInput.set(clientPubRaw, hostPubRaw.length);
  const salt = new Uint8Array(await crypto.subtle.digest("SHA-256", saltInput));
  const info = new TextEncoder().encode(`oziel-pair-v1|${pairingId}`);

  const hkdfKey = await crypto.subtle.importKey("raw", shared, "HKDF", false, ["deriveBits"]);
  const material = new Uint8Array(
    await crypto.subtle.deriveBits({ name: "HKDF", hash: "SHA-256", salt, info }, hkdfKey, 38 * 8)
  );
  const sessionKey = material.slice(0, 32);
  const digits = ((material[32] << 8) | material[33]) % 10000;
  const e1 = SAS_EMOJI[material[34] % SAS_EMOJI.length];
  const e2 = SAS_EMOJI[material[35] % SAS_EMOJI.length];
  return {
    sas: `${String(digits).padStart(4, "0")} ${e1}${e2}`,
    sessionKey,
  };
}

export class E2EECipher {
  constructor(keyBytes, role = "client") {
    this.keyBytes = keyBytes;
    this.txPrefix = new TextEncoder().encode(role === "host" ? "H2C\0" : "C2H\0");
    this.rxPrefix = new TextEncoder().encode(role === "host" ? "C2H\0" : "H2C\0");
    this.txCtr = 0;
    this.rxMax = 0;
    this._keyPromise = crypto.subtle.importKey(
      "raw", keyBytes, { name: "AES-GCM" }, false, ["encrypt", "decrypt"]
    );
  }

  _nonce(prefix, ctr) {
    const out = new Uint8Array(12);
    out.set(prefix, 0);
    const dv = new DataView(out.buffer);
    dv.setBigUint64(4, BigInt(ctr), false);
    return out;
  }

  async encrypt(plaintextBytes) {
    const key = await this._keyPromise;
    const ctr = ++this.txCtr;
    const ct = new Uint8Array(
      await crypto.subtle.encrypt({ name: "AES-GCM", iv: this._nonce(this.txPrefix, ctr) }, key, plaintextBytes)
    );
    return { ctr, ct: b64uEncode(ct) };
  }

  async decrypt(env) {
    const ctr = Number(env.ctr);
    if (!Number.isFinite(ctr) || ctr <= this.rxMax) {
      throw new Error("replayed or out-of-order E2EE frame");
    }
    const key = await this._keyPromise;
    const pt = new Uint8Array(
      await crypto.subtle.decrypt(
        { name: "AES-GCM", iv: this._nonce(this.rxPrefix, ctr) }, key, b64uDecode(env.ct)
      )
    );
    this.rxMax = ctr;
    return pt;
  }
}

export function parsePairingFragment(hashStr) {
  const clean = (hashStr || "").replace(/^#/, "");
  if (!clean) return null;
  try {
    const raw = b64uDecode(clean);
    const obj = JSON.parse(new TextDecoder().decode(raw));
    if (obj && obj.v === 1 && obj.pid && obj.eph && obj.hfp) return obj;
  } catch {
    return null;
  }
  return null;
}

export function savePairing(record) {
  localStorage.setItem("oziel_pairing_v1", JSON.stringify(record));
}

export function loadPairing() {
  try {
    const raw = localStorage.getItem("oziel_pairing_v1");
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

export function clearPairing() {
  localStorage.removeItem("oziel_pairing_v1");
}

export function cacheHistoryLocal(payload) {
  try {
    localStorage.setItem("oziel_history_cache_v1", JSON.stringify(payload));
  } catch {
    // Ignore quota errors on very small devices.
  }
}

export function loadHistoryCache() {
  try {
    const raw = localStorage.getItem("oziel_history_cache_v1");
    return raw ? JSON.parse(raw) : { sessions: [], audit: [] };
  } catch {
    return { sessions: [], audit: [] };
  }
}

export async function registerDevicePasskey(deviceName = "Oziel Phone") {
  if (!window.PublicKeyCredential) return { ok: false, reason: "passkeys unsupported on this browser" };
  try {
    const challenge = crypto.getRandomValues(new Uint8Array(32));
    const userId = crypto.getRandomValues(new Uint8Array(16));
    const cred = await navigator.credentials.create({
      publicKey: {
        challenge,
        rp: { name: "Oziel Remote", id: location.hostname },
        user: { id: userId, name: deviceName, displayName: deviceName },
        pubKeyCredParams: [{ type: "public-key", alg: -7 }, { type: "public-key", alg: -257 }],
        authenticatorSelection: { userVerification: "required", residentKey: "preferred" },
        timeout: 60000,
      },
    });
    if (!cred) return { ok: false, reason: "passkey cancelled" };
    localStorage.setItem("oziel_passkey_id", cred.id);
    return { ok: true, id: cred.id };
  } catch (err) {
    return { ok: false, reason: err?.message || "passkey setup failed" };
  }
}

export async function verifyDevicePasskey() {
  const id = localStorage.getItem("oziel_passkey_id");
  if (!id || !window.PublicKeyCredential) return true; // no passkey enrolled yet
  try {
    const challenge = crypto.getRandomValues(new Uint8Array(32));
    const assertion = await navigator.credentials.get({
      publicKey: {
        challenge,
        rpId: location.hostname,
        allowCredentials: [{ type: "public-key", id: b64uDecode(id) }],
        userVerification: "required",
        timeout: 60000,
      },
    });
    return Boolean(assertion);
  } catch {
    return false;
  }
}
