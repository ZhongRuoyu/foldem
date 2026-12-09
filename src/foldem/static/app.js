import { openTable, Operation, sendCommand, subscribe } from "./connection.js";
import { $, initControls, paintPanel, paintTable } from "./render.js";
import {
  joinAttempt, restoreSeat, saveSeat, seat, validCode,
} from "./session.js";

let table = null;
let pending = "";
let unsubscribe = null;
let suspended = false;
let networkError = false;

function updatePanel() {
  paintPanel(table, {
    code: seat.code,
    seated: Boolean(seat.token),
    retryNickname: seat.joining?.nickname,
    busy: Boolean(pending),
  });
}

function render(next) {
  // HTTP replies and socket frames can arrive in either order. Switching
  // subscriptions clears the view, so revisions only compare within a seat.
  if (table && next && next.revision <= table.revision) return;
  table = next;
  paintTable(table);
  updatePanel();
}

function report(message, network = false) {
  networkError = network;
  $("error").textContent = message;
  $("error").hidden = !message;
}

function disconnect() {
  unsubscribe?.();
  unsubscribe = null;
  render(null);
}

function returnToLobby(message = "") {
  saveSeat("");
  disconnect();
  report(message);
  $("panel-title").focus();
}

function connect(verify = false) {
  disconnect();
  if (suspended || !seat.code) return;
  unsubscribe = subscribe(seat.code, seat.token, {
    verify,
    onView(view) {
      render(view);
      if (networkError) report("");
    },
    onRetry() {
      render(null);
      report("Live updates disconnected. Reconnecting to the table.", true);
    },
    onMissing() {
      returnToLobby("This table no longer exists.");
    },
    onExpired() {
      saveSeat(seat.code);
      if (pending !== Operation.LEAVE) {
        report("Your seat has expired. Join again.");
      }
      connect();
    },
  });
}

async function submit(operation, data = {}) {
  if (pending || !table) return;
  const { code, token } = seat;
  if (operation === Operation.JOIN) {
    data = joinAttempt(data.nickname);
  } else {
    // Echo the ID from this seat's view. Retrying the same decision before
    // its update arrives must use the same ID, even from another tab.
    data.command_id = table.command_id;
    data.turn = table.turn;
  }
  pending = operation;
  report("");
  updatePanel();
  try {
    const result = await sendCommand(code, token, operation, data);
    if (seat.code !== code) return;
    if (operation === Operation.JOIN) {
      saveSeat(seat.code, result.token);
      connect();
    } else if (operation === Operation.LEAVE) {
      returnToLobby();
    } else if (table && seat.token === token && table.me === result.me) {
      render(result);
    }
  } catch (error) {
    if (seat.code !== code) return;
    if (error.code === "table_not_found") {
      returnToLobby("This table no longer exists.");
      return;
    }
    if (error.code === "seat_expired" && seat.token === token) {
      saveSeat(seat.code);
      connect();
    }
    if (operation === Operation.JOIN) {
      if (!error.status) return; // The form explains how to retry.
      if (error.code === "invalid_request" || error.code === "conflict") {
        saveSeat(code);
      }
    }
    report(error.status ? error.message :
      "Request interrupted. Check the table before trying again.");
  } finally {
    pending = "";
    updatePanel();
  }
}

async function enterTable(code) {
  if (pending || seat.code) return;
  pending = "enter";
  report("");
  updatePanel();
  try {
    code = await openTable(code);
    if (seat.code) return;
    saveSeat(code);
    connect();
    $("table-heading").focus();
  } catch (error) {
    report(error.status ? error.message : "Could not reach the cardroom.");
  } finally {
    pending = "";
    updatePanel();
  }
}

$("create-table").addEventListener("click", () => enterTable());
$("table-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const code = $("code").value;
  if (validCode.test(code)) enterTable(code);
  else report("Enter an 8-digit table code.");
});
$("back").addEventListener("click", () => {
  const warning = "Forget this seat and return to the lobby? " +
    "A disconnected seat can remain reserved for five minutes.";
  if ((!seat.token && !seat.joining) || window.confirm(warning)) {
    returnToLobby();
  }
});
$("join-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const nickname = $("nickname").value.trim();
  if (nickname) submit(Operation.JOIN, { nickname });
  else report("Enter a nickname to join.");
});
$("ready").addEventListener("click", (event) => {
  submit(event.currentTarget.value);
});
$("leave").addEventListener("click", () => {
  const me = table.players.find((p) => p.id === table.me);
  let warning = "Leave this seat and give up your remaining chips?";
  if (me.status === "all-in" || (me.status === "active" && table.runout)) {
    warning += " Your hand stays in play and can still win.";
  } else if (me.status === "active" && table.actor) {
    warning += " On your turn, the game will check for you if possible " +
      "and fold if you owe chips.";
  }
  if (window.confirm(warning)) submit(Operation.LEAVE);
});
for (const button of document.querySelectorAll("[data-move]")) {
  button.addEventListener("click", () => {
    submit(Operation.ACTION, { action: button.dataset.move });
  });
}
$("raise-form").addEventListener("submit", (event) => {
  event.preventDefault();
  submit(Operation.ACTION, {
    action: "raise", amount: $("amount").valueAsNumber,
  });
});

// Release the socket when navigating away, including back/forward caching.
window.addEventListener("pagehide", () => {
  suspended = true;
  disconnect();
});
window.addEventListener("pageshow", () => {
  if (suspended) {
    suspended = false;
    restoreSeat();
    report("");
    connect(true);
  }
});

initControls();
restoreSeat();
connect(true);
