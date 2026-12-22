import {
  CompactSign,
  GeneralEncrypt,
  compactVerify,
  generalDecrypt,
} from "./vendor/jose.js";

const prefix = "e2ee:v2:";
const keyAlgorithm = "ECDH-ES+A256KW";
const contentAlgorithm = "A256GCM";
const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true });
const encryptionAlgorithm = { name: "ECDH", namedCurve: "P-256" };
const signingAlgorithm = { name: "ECDSA", namedCurve: "P-256" };
const MAX_MESSAGE_CONTENT_LENGTH = 30000;

function encode(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let start = 0; start < bytes.length; start += 8192) {
    binary += String.fromCharCode(...bytes.subarray(start, start + 8192));
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function decode(value) {
  return Uint8Array.from(atob(value.replace(/-/g, "+").replace(/_/g, "/")), (char) => char.charCodeAt(0));
}

function openStore() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open("chat-device-encryption", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("records");
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function record(db, key, transform) {
  return new Promise((resolve, reject) => {
    const transaction = db.transaction("records", transform ? "readwrite" : "readonly");
    const store = transaction.objectStore("records");
    const request = store.get(key);
    let value;
    let failure;
    request.onsuccess = () => {
      try {
        value = request.result;
        if (transform) {
          value = transform(value);
          if (value !== undefined) store.put(value, key);
        }
      } catch (error) {
        failure = error;
        transaction.abort();
      }
    };
    transaction.oncomplete = () => resolve(value);
    transaction.onabort = () => reject(failure || transaction.error);
    transaction.onerror = () => reject(transaction.error);
  });
}

async function localIdentity(db, key) {
  const existing = await record(db, key);
  if (existing) return existing;
  const encryption = await crypto.subtle.generateKey(encryptionAlgorithm, false, ["deriveBits"]);
  const signing = await crypto.subtle.generateKey(signingAlgorithm, false, ["sign", "verify"]);
  const identity = {
    device_id: crypto.randomUUID(),
    encryption_key: encode(await crypto.subtle.exportKey("spki", encryption.publicKey)),
    signing_key: encode(await crypto.subtle.exportKey("spki", signing.publicKey)),
    decryptKey: encryption.privateKey,
    signKey: signing.privateKey,
  };
  return record(db, key, (previous) => previous || identity);
}

function deviceKey(device) {
  return device.username + "/" + device.device_id;
}

function sameKeys(left, right) {
  return left.encryption_key === right.encryption_key && left.signing_key === right.signing_key;
}

async function fingerprint(device) {
  const digest = await crypto.subtle.digest("SHA-256", encoder.encode(JSON.stringify([device.encryption_key, device.signing_key])));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("").match(/.{4}/g).join(" ");
}

export async function connectDeviceEncryption({ server, username, accountId = null, migrateAccount = false, getToken }) {
  if (!isSecureContext || !crypto.subtle) throw new Error("Message encryption requires HTTPS or localhost.");
  const db = await openStore();
  const legacyAccount = JSON.stringify([server, username]);
  const account = accountId === null ? legacyAccount : JSON.stringify([server, username, accountId]);
  if (migrateAccount && account !== legacyAccount) {
    const previous = await record(db, "device:" + legacyAccount);
    if (previous) await record(db, "device:" + account, (current) => current || previous);
  }
  const identity = await localIdentity(db, "device:" + account);
  const deviceId = deviceKey({ username, device_id: identity.device_id });

  async function request(path, body) {
    const token = getToken();
    if (!token) throw new Error("Sign in to use message encryption.");
    const headers = { Authorization: `Bearer ${token}` };
    if (body) headers["Content-Type"] = "application/json";
    const response = await fetch(server + path, {
      method: body ? "POST" : "GET",
      headers,
      body: body ? JSON.stringify(body) : undefined,
      cache: "no-store",
    });
    if (!response.ok) throw new Error("Could not load encryption devices. Try again.");
    return response.json();
  }

  await request("/encryption/devices", {
    device_id: identity.device_id,
    encryption_key: identity.encryption_key,
    signing_key: identity.signing_key,
  });

  function trustKey(roomId) {
    return "room:" + JSON.stringify([account, roomId]);
  }

  async function migrateTrust(roomId) {
    if (!migrateAccount || account === legacyAccount) return;
    const previous = await record(db, "room:" + JSON.stringify([legacyAccount, roomId]));
    if (previous) await record(db, trustKey(roomId), (current) => current || previous);
  }

  async function directory(roomId, approved = []) {
    await migrateTrust(roomId);
    const devices = await request(`/groups/${encodeURIComponent(roomId)}/encryption-devices`);
    const active = devices.filter((device) => device.device_id);
    const missing = devices.filter((device) => !device.device_id).map((device) => device.username);
    const local = active.find((device) => deviceKey(device) === deviceId);
    if (!local || !sameKeys(local, identity)) throw new Error("The server's device keys do not match this device.");

    const pins = await record(db, trustKey(roomId), (previous) => {
      if (!previous && missing.length) return undefined;
      const known = previous || {};
      for (const device of active) {
        const id = deviceKey(device);
        if (known[id] && !sameKeys(known[id], device)) {
          throw new Error("A device's keys changed. Messages are paused for this conversation.");
        }
        const confirmed = approved.some((item) => deviceKey(item) === id && sameKeys(item, device));
        if (!previous || confirmed || id === deviceId) known[id] = device;
      }
      return known;
    });
    return {
      active,
      added: pins ? active.filter((device) => !pins[deviceKey(device)]) : [],
      missing,
    };
  }

  async function encrypt(roomId, message) {
    if (!message || message.length > MAX_MESSAGE_CONTENT_LENGTH) {
      throw new Error("The message content is too large to encrypt.");
    }
    const { active, added, missing } = await directory(roomId);
    if (added.length) {
      const error = new Error("Review the new devices before sending a message.");
      error.review = true;
      throw error;
    }
    if (missing.length) {
      throw new Error(`Waiting for ${missing.join(", ")} to sign in on an encryption-capable device.`);
    }
    const signed = await new CompactSign(encoder.encode(JSON.stringify({ server, roomId, sender: deviceId, message })))
      .setProtectedHeader({ alg: "ES256" })
      .sign(identity.signKey);
    const jwe = new GeneralEncrypt(encoder.encode(signed)).setProtectedHeader({
      alg: keyAlgorithm,
      enc: contentAlgorithm,
    });
    for (const device of active) {
      const key = await crypto.subtle.importKey("spki", decode(device.encryption_key), encryptionAlgorithm, true, []);
      jwe.addRecipient(key).setUnprotectedHeader({ kid: deviceKey(device) });
    }
    const payload = prefix + encode(encoder.encode(JSON.stringify({
      sender: deviceId,
      content: await jwe.encrypt(),
    })));
    if (payload.length > 1000000) throw new Error("Too many devices in this conversation to send an encrypted message.");
    return payload;
  }

  async function decrypt(roomId, usernameFromServer, payload) {
    const packet = JSON.parse(decoder.decode(decode(payload.slice(prefix.length))));
    if (typeof packet.sender !== "string" || !packet.sender.startsWith(usernameFromServer + "/")) {
      throw new Error("The sender does not match the encrypted message.");
    }
    const recipient = packet.content.recipients.find((item) => item.header?.kid === deviceId);
    if (!recipient) throw new Error("This device was not included in the encrypted message.");

    await migrateTrust(roomId);
    let pins = await record(db, trustKey(roomId));
    if (!pins) {
      await directory(roomId);
      pins = await record(db, trustKey(roomId));
    }
    const sender = pins?.[packet.sender];
    if (!sender) throw new Error("Review the sender's device before reading this message.");
    const signingKey = await crypto.subtle.importKey("spki", decode(sender.signing_key), signingAlgorithm, true, ["verify"]);
    const { plaintext } = await generalDecrypt({ ...packet.content, recipients: [recipient] }, identity.decryptKey, {
      keyManagementAlgorithms: [keyAlgorithm],
      contentEncryptionAlgorithms: [contentAlgorithm],
    });
    const verified = await compactVerify(decoder.decode(plaintext), signingKey, { algorithms: ["ES256"] });
    const body = JSON.parse(decoder.decode(verified.payload));
    if (body.roomId !== roomId || body.server !== server || body.sender !== packet.sender ||
        typeof body.message !== "string" || body.message.length > MAX_MESSAGE_CONTENT_LENGTH) {
      throw new Error("The encrypted message belongs to a different conversation.");
    }
    return body.message;
  }

  return { encrypt, decrypt, directory, fingerprint };
}
