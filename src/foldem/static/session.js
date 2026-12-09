const storageKey = "cardroom-seat";
export const validCode = /^[1-9][0-9]{7}$/;
export let seat = { code: "", token: "", joining: null };

/** Save this tab's seat or clear its credentials when leaving the table. */
export function saveSeat(code, token = "", joining = null) {
  seat = { code, token, joining };
  try {
    if (code) sessionStorage.setItem(storageKey, JSON.stringify(seat));
    else sessionStorage.removeItem(storageKey);
  } catch {
    // A seat can still be used until reload if storage is unavailable.
  }
}

/** Recover a seat or an unfinished join after navigation. */
export function restoreSeat() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey));
    if (typeof saved?.code !== "string" || !validCode.test(saved.code) ||
        typeof saved.token !== "string") {
      seat = { code: "", token: "", joining: null };
      return;
    }
    const { code, token, joining } = saved;
    const retry = !token && typeof joining?.nickname === "string" &&
      typeof joining.join_key === "string" &&
      /^[a-f0-9]{64}$/.test(joining.join_key);
    seat = { code, token, joining: retry ? joining : null };
  } catch {
    // Storage may be unavailable or contain invalid JSON.
  }
}

/** Reuse the same secret until the server confirms or rejects the join. */
export function joinAttempt(nickname) {
  if (seat.joining) return seat.joining;
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  const key = Array.from(bytes, (b) =>
    b.toString(16).padStart(2, "0")).join("");
  saveSeat(seat.code, "", { nickname, join_key: key });
  return seat.joining;
}
