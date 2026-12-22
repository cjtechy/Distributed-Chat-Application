(function () {
  "use strict";

  const messagePrefix = "e2ee:v1:";
  const encoder = new TextEncoder();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const envelope = /^e2ee:v1:([A-Za-z0-9_-]{43})\.([A-Za-z0-9_-]{16})\.([A-Za-z0-9_-]{23,21355})$/;

  function decode(value) {
    return Uint8Array.from(atob(value.replace(/-/g, "+").replace(/_/g, "/")), (char) => char.charCodeAt(0));
  }

  function webCrypto() {
    if (!window.isSecureContext || !window.crypto?.subtle) {
      throw new Error("Message encryption requires HTTPS or localhost.");
    }
    return window.crypto;
  }

  function storageKey(room) {
    return "chat:e2ee:" + JSON.stringify([room.server, room.username, room.id]);
  }

  function readKeys(room) {
    return JSON.parse(localStorage.getItem(storageKey(room)) || '{"keys":{}}');
  }

  function aad(room, sender, keyId) {
    return encoder.encode(JSON.stringify([messagePrefix, room.server, room.id, sender, keyId]));
  }

  function getAesKey(value, crypto) {
    return crypto.subtle.importKey("raw", decode(value), "AES-GCM", false, ["encrypt", "decrypt"]);
  }

  async function decrypt(room, sender, message) {
    const fields = envelope.exec(message);
    if (!fields) throw new Error("Invalid encrypted message.");
    const [, id, encodedIV, cipher] = fields;
    const value = readKeys(room).keys[id];
    if (!value) throw new Error("This device does not have the conversation key.");
    const crypto = webCrypto();
    const key = await getAesKey(value, crypto);
    const plaintext = await crypto.subtle.decrypt(
      { name: "AES-GCM", iv: decode(encodedIV), additionalData: aad(room, sender, id), tagLength: 128 },
      key,
      decode(cipher)
    );
    return decoder.decode(plaintext);
  }

  window.messageEncryption = { decrypt };
})();
