export const Operation = Object.freeze({
  JOIN: "join",
  READY: "ready",
  UNREADY: "unready",
  ACTION: "action",
  LEAVE: "leave",
});
const CloseCode = Object.freeze({
  SEAT_EXPIRED: 4401,
  TABLE_NOT_FOUND: 4404,
});
const timeoutMs = 10000;

function tablePath(code) {
  return `/api/tables/${code}`;
}

async function request(path, data, seatToken) {
  const headers = data ? { "Content-Type": "application/json" } : {};
  if (seatToken) headers.Authorization = "Bearer " + seatToken;
  const response = await fetch(path, {
    method: data ? "POST" : "GET", body: JSON.stringify(data), headers,
    signal: AbortSignal.timeout(timeoutMs),
  });
  if (response.ok) return response.json();
  // A proxy can reject a request without returning a cardroom error.
  const result = await response.json().catch(() => null);
  const error = new Error(result?.error || "Request failed.");
  error.status = response.status;
  error.code = result?.code;
  throw error;
}

/** Verify an existing table or create a new one and return its code. */
export async function openTable(code) {
  if (!code) return (await request("/api/tables", {})).code;
  await request(tablePath(code));
  return code;
}

/** Submit a command for the given seat or an anonymous join. */
export function sendCommand(code, token, operation, data) {
  return request(`${tablePath(code)}/${operation}`, data, token);
}

/**
 * Stream a single seat or spectator view, reconnecting after interruptions.
 * The returned function cancels both the socket and any outstanding retries.
 */
export function subscribe(code, token, {
  verify, onView, onRetry, onMissing, onExpired,
}) {
  let socket = null;
  let timer = null;
  let retryDelay = 500;
  let stopped = false;

  function disconnect() {
    clearTimeout(timer);
    const ws = socket;
    socket = null;
    ws?.close();
  }

  function retry() {
    timer = setTimeout(() => connect(true), retryDelay);
    retryDelay = Math.min(30000, retryDelay * 2);
    onRetry();
  }

  async function connect(checkTable) {
    if (checkTable) {
      // Browsers hide HTTP status codes from rejected WebSocket upgrades.
      try {
        await openTable(code);
      } catch (error) {
        if (stopped) return;
        if (error.code === "table_not_found") onMissing();
        else retry();
        return;
      }
      if (stopped) return;
    }
    const url = new URL(`${tablePath(code)}/ws`, window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(url);
    socket = ws;
    // Bound the upgrade and first view. An idle table can then stay quiet.
    timer = setTimeout(() => {
      disconnect();
      retry();
    }, timeoutMs);
    ws.onopen = () => {
      if (socket === ws) ws.send(JSON.stringify(token ? { token } : {}));
    };
    ws.onmessage = (event) => {
      // Ignore queued frames from a previous seat or a replaced connection.
      if (socket !== ws) return;
      clearTimeout(timer);
      retryDelay = 500;
      onView(JSON.parse(event.data));
    };
    ws.onclose = (event) => {
      if (socket !== ws) return;
      clearTimeout(timer);
      socket = null;
      if (event.code === CloseCode.TABLE_NOT_FOUND) onMissing();
      else if (event.code === CloseCode.SEAT_EXPIRED && token) onExpired();
      else retry();
    };
  }

  connect(verify);
  return () => {
    stopped = true;
    disconnect();
  };
}
