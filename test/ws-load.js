/**
 * WebSocket load test for the chat API (k6).
 *
 * Install k6: https://k6.io/docs/get-started/installation/
 *
 * Run:
 *   k6 run -e LOAD_GROUP_ID=<test-group-id> -e LOAD_TOKEN_FILE=.load-tokens.json test/ws-load.js
 *
 * Override URLs:
 *   Set BASE_URL and WS_URL with -e to override the local addresses.
 */

import { check, sleep } from "k6";
import { randomBytes } from "k6/crypto";
import { SharedArray } from "k6/data";
import { b64encode } from "k6/encoding";
import exec from "k6/execution";
import http from "k6/http";
import ws from "k6/ws";

const BASE_URL = __ENV.BASE_URL || "http://127.0.0.1:8000";
const WS_URL = __ENV.WS_URL || "ws://127.0.0.1:8080/v1";
const GROUP_ID = Number(__ENV.LOAD_GROUP_ID);
if (!Number.isSafeInteger(GROUP_ID) || GROUP_ID < 1) {
  throw new Error("Set LOAD_GROUP_ID to the ID of a user-created test group.");
}
const tokens = new SharedArray("guest sessions", () => {
  if (!__ENV.LOAD_TOKEN_FILE) {
    throw new Error("Set LOAD_TOKEN_FILE to the output of seed_load_users.py.");
  }
  return JSON.parse(open(__ENV.LOAD_TOKEN_FILE)).users;
});

function encryptedPayload() {
  const part = (size) => b64encode(randomBytes(size), "rawurl");
  return `e2ee:v1:${part(32)}.${part(12)}.${part(64)}`;
}

export const options = {
  stages: [
    { duration: "30s", target: 10 },
    { duration: "1m", target: 50 },
    { duration: "2m", target: 50 },
    { duration: "30s", target: 100 },
    { duration: "2m", target: 100 },
    { duration: "30s", target: 0 },
  ],
  thresholds: {
    http_req_failed: ["rate<0.01"],
    ws_connecting: ["p(95)<1000"],
    checks: ["rate>0.95"],
  },
};

export default function () {
  const token = tokens[exec.vu.idInTest - 1]?.token;
  if (!token) {
    throw new Error("Seed at least one guest session per virtual user.");
  }
  http.post(`${BASE_URL}/v1/guest/activity`, null, { headers: { Authorization: `Bearer ${token}` } });

  const joined = http.post(`${BASE_URL}/v1/groups/${GROUP_ID}/join`, null, {
    headers: { Authorization: `Bearer ${token}` },
    tags: { name: "/v1/groups/:id/join" },
  });
  if (!check(joined, { "joined test group": (r) => r.status === 200 })) {
    return;
  }
  const ticket = http.get(`${BASE_URL}/v1/ws-ticket?group_id=${GROUP_ID}`, {
    headers: { Authorization: `Bearer ${token}` },
    tags: { name: "/v1/ws-ticket" },
  });
  if (!check(ticket, { "issued room ticket": (r) => r.status === 200 })) return;
  const url = `${WS_URL}/ws?group=${GROUP_ID}`;

  const response = ws.connect(url, {}, (socket) => {
    socket.on("open", () => {
      socket.send(JSON.stringify({ type: "auth", ticket: ticket.json("ticket") }));
      socket.send(JSON.stringify({ message: encryptedPayload() }));
    });

    socket.on("message", (data) => {
      check(data, {
        "received websocket payload": (payload) => payload && payload.length > 0,
      });
    });

    socket.on("error", (e) => {
      console.error(`websocket error: ${e.error()}`);
    });

    socket.setTimeout(() => {
      socket.send(JSON.stringify({ type: "typing" }));
    }, 2000);

    socket.setTimeout(() => {
      socket.send(JSON.stringify({ message: encryptedPayload() }));
    }, 5000);

    socket.setTimeout(() => {
      socket.close();
    }, 15000);
  });

  check(response, {
    "websocket upgrade 101": (r) => r && r.status === 101,
  });

  sleep(1);
}
