import { Operation } from "./connection.js";

/** Look up a control in the cardroom document. */
export const $ = (id) => document.getElementById(id);
const amount = $("amount");
const slider = $("amount-slider");
const sliderStep = Number(slider.step);
const raiseForm = $("raise-form");
const raiseToggle = $("raise-toggle");
const moves = $("moves");
const allIn = moves.querySelector("[data-move=all_in]");
const raiseButton = raiseForm.querySelector("button[type=submit]");
const legacySeatCount = 6;
const minVisibleSeats = 2;
const nums = new Intl.NumberFormat("en-US");
const stages = {
  waiting: "Waiting for players", preflop: "Preflop", flop: "Flop",
  turn: "Turn", river: "River", finished: "Hand complete",
};
const suits = {
  c: ["\u2663", "clubs"], d: ["\u2666", "diamonds"],
  h: ["\u2665", "hearts"], s: ["\u2660", "spades"],
};
let copyFeedbackTimer = null;
let raiseKey = "";

function node(tag, className, content = "") {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = content;
  return element;
}

function card(code) {
  const el = node("span", "card");
  if (!code) {
    el.classList.add("blank");
    el.setAttribute("aria-hidden", "true");
    return el;
  }
  const [rank, suit] = code;
  const value = rank === "T" ? "10" : rank;
  const [symbol, name] = suits[suit];
  const expanded = { A: "Ace", K: "King", Q: "Queen", J: "Jack" };
  el.setAttribute("role", "img");
  el.setAttribute("aria-label", (expanded[rank] || value) + " of " + name);
  if (suit === "d" || suit === "h") el.classList.add("red");
  el.append(node("span", "rank", value), node("span", "suit", symbol));
  return el;
}

function handSummary(view) {
  return view.payouts.map(({ id, nickname, amount, hand_type: handType }) => {
    const departed = !view.players.some((p) => p.id === id);
    const name = departed ? nickname + " (left)" : nickname;
    const prize = amount ? nums.format(amount) : "uncontested";
    const hand = handType ? ` (${handType.toLowerCase()})` : "";
    return `${name} won ${prize}${hand}.`;
  }).join(" ");
}

function seatLabel(text, className = "seat-status") {
  const label = node("span", className, text);
  label.title = text;
  return label;
}

function seat(table, player, index) {
  const el = node("div", "seat");
  const name = player ? player.nickname : "Seat " + (index + 1);
  const heading = node("div", "seat-heading");
  const label = node("strong", "seat-name", name);
  label.title = name;
  heading.append(label);
  if (table?.dealer_seat === index) {
    const badge = node("span", "dealer", "D");
    const label = player && table.dealer === player.id
      ? "Dealer button" : "Dead button";
    badge.title = label;
    badge.setAttribute("role", "img");
    badge.setAttribute("aria-label", label);
    heading.append(badge);
  }
  el.append(heading);
  if (!player) {
    el.classList.add("open");
    el.append(seatLabel("Open"));
    return el;
  }
  if (table.me === player.id) {
    el.classList.add("you");
    heading.append(node("span", "you-label", "You"));
  }
  const stack = nums.format(player.stack);
  const stackAmount = node("span", "seat-stack chip-amount");
  stackAmount.title = stack + " chips";
  const chip = node("span", "chip small-chip");
  chip.setAttribute("aria-hidden", "true");
  stackAmount.append(
    chip,
    node("span", "stack-value", stack),
    node("span", "visually-hidden", " chips"),
  );
  el.append(stackAmount);

  // Street bets clear before cards are shown, so the two can share a row.
  if (player.tabled) {
    el.append(exposedCards(player.cards));
  } else if (player.bet > 0) {
    const bet = "Bet " + nums.format(player.bet);
    el.append(seatLabel(bet, "seat-bet"));
  } else if (player.checked) {
    el.append(seatLabel("Check", "seat-bet"));
  }

  const payout = table.payouts.find((p) => p.id === player.id);
  const labels = [];
  if (table.actor === player.id) {
    el.classList.add("turn");
    labels.push(seatLabel("To act"));
  } else if (payout) {
    el.classList.add("winner");
    const won = payout.amount ? "Won " + nums.format(payout.amount) : "Won";
    labels.push(seatLabel(won, "seat-payout"));
  }
  if (player.ready) {
    labels.push(seatLabel("Ready"));
  } else if (!labels.length && player.status !== "active") {
    const status = player.status.charAt(0).toUpperCase() + player.status.slice(1);
    labels.push(seatLabel(status));
  }
  if (labels.length) {
    const row = node("div", "seat-status-row");
    row.append(...labels);
    el.append(row);
  }
  return el;
}

function exposedCards(codes) {
  const cards = node("span", "exposed");
  cards.append(...codes.map(card));
  return cards;
}

function departedHand(hand, phase) {
  const row = node("div", "departed-hand");
  const info = node("div", "departed-info", hand.nickname + " (left)");
  if (phase !== "finished") {
    const details = [hand.status === "all-in" ? "All-in" : "Still in hand"];
    if (hand.bet) details.push("Bet " + nums.format(hand.bet) + " this round");
    details.push(nums.format(hand.committed) + " committed");
    info.append(node("div", "departed-details", details.join(" / ")));
  }
  row.append(info);
  if (hand.cards.length) row.append(exposedCards(hand.cards));
  return row;
}

function arrangeSeats(count) {
  // Reserve the near seat and at least one far seat before adding side pairs.
  const sideCount = Math.min(Math.ceil(count / 4), Math.floor((count - 2) / 2));
  const farCount = count - 2 * sideCount - 1;
  const farSpan = 6 / farCount;
  const boardRow = 2 + Math.floor(sideCount / 2);
  const sideRows = Array.from({ length: sideCount }, (_, i) => {
    const row = i + 2;
    return row < boardRow ? row : row + 1;
  });
  // Start at the near seat and go clockwise, leaving a row for the board.
  const positions = [
    [sideCount + 3, "2 / -2"],
    ...[...sideRows].reverse().map((row) => [row, "1 / 4"]),
    ...Array.from({ length: farCount }, (_, i) => [
      1, farCount === 1 ? "2 / -2" : `${farSpan * i + 1} / span ${farSpan}`,
    ]),
    ...sideRows.map((row) => [row, "4 / -1"]),
  ];
  const seatSpan = Math.min(sideCount ? 3 : 4, farCount === 1 ? 4 : farSpan);
  return { positions, boardRow, rows: sideCount + 3, seatSpan };
}

function paintSeats(table) {
  const occupied = $("occupied");
  const arena = $("arena");
  const boardCenter = $("board-center");
  const players = table?.players ?? [];
  const seatCount = table?.seat_count ?? legacySeatCount;
  const bySeat = new Map(players.map((p) => [p.seat, p]));
  const near = players.find((p) => p.id === table.me) ?? players[0];
  const clockwise = Array.from({ length: seatCount }, (_, offset) =>
    ((near?.seat ?? 0) + offset) % seatCount);
  // Keep a vacant dealer seat in the rotation so the button has a position.
  const indices = clockwise.filter((i) =>
    bySeat.has(i) || i === table?.dealer_seat);
  if (indices.length < minVisibleSeats) {
    // The server assigns new players to the lowest-numbered vacant seat.
    const open = clockwise.filter((i) => !indices.includes(i));
    open.sort((a, b) => a - b);
    indices.push(...open.slice(0, minVisibleSeats - indices.length));
  }

  const { positions, boardRow, rows, seatSpan } = arrangeSeats(indices.length);
  arena.style.setProperty("--table-rows", rows);
  $("table-panel").style.setProperty("--seat-span", seatSpan);
  boardCenter.style.gridRow = boardRow;
  if (!table) {
    $("seats").replaceChildren();
    occupied.textContent = "";
    return;
  }

  const seats = indices.map((index, offset) => {
    const [row, column] = positions[offset];
    const el = seat(table, bySeat.get(index), index);
    el.style.gridRow = row;
    el.style.gridColumn = column;
    return el;
  });
  $("seats").replaceChildren(...seats);
  occupied.textContent = `${players.length} / ${seatCount} seats`;
}

/** Draw the seats, board, and pot, clearing them while disconnected. */
export function paintTable(table) {
  paintSeats(table);
  const board = Array.from({ length: 5 }, (_, i) => card(table?.board[i]));
  $("board").replaceChildren(...board);
  const departed = (table?.departed_hands || []).map((hand) =>
    departedHand(hand, table.phase));
  $("departed-hands").replaceChildren(...departed);
  $("pot").textContent = nums.format(table?.pot || 0);
  $("stage").textContent = table ? stages[table.phase] : "Connecting";
  if (table?.runout) $("stage").textContent += " / All-in runout";
  $("hand").textContent = table?.hand ? "Hand " + table.hand : "Table open";
  const action = $("last-action");
  const message = table?.last_action || "";
  if (action.textContent !== message) action.textContent = message;
}

function setCopyFeedback(message = "") {
  clearTimeout(copyFeedbackTimer);
  $("copy-code").textContent = message || "Copy code";
  if (message) copyFeedbackTimer = setTimeout(setCopyFeedback, 2000);
}

function paintJoin(table, busy, retryNickname) {
  const seatCount = table?.seat_count ?? legacySeatCount;
  // The interrupted join may have claimed the last seat.
  const full = !retryNickname && table &&
    table.players.length >= seatCount;
  const retry = retryNickname && !busy;
  const hint = retry
    ? "Your join was interrupted. Retry to recover your seat."
    : "Choose a nickname to play at this table.";
  if ($("join-hint").textContent !== hint) $("join-hint").textContent = hint;
  $("nickname").readOnly = Boolean(retryNickname);
  if (retryNickname) $("nickname").value = retryNickname;
  $("join").disabled = busy || !table || full;
  $("join").firstChild.textContent = retry ? "Retry join "
    : full ? "Table full " : "Take a seat ";
  $("table-size").hidden = !table;
  if (table) $("player-range").textContent = `2 to ${seatCount} players`;
}

/** Refresh the lobby or private controls for the latest table view. */
export function paintPanel(table, { code, seated, retryNickname, busy }) {
  const me = table?.players.find((p) => p.id === table.me);
  $("layout").classList.toggle("choosing", !code);
  $("layout").classList.toggle("playing", Boolean(me));
  $("entry").hidden = Boolean(code);
  $("create-table").disabled = busy;
  $("open-table").disabled = busy;
  $("table-panel").hidden = !code;
  if ($("table-code").textContent !== code) {
    $("table-code").textContent = code;
    setCopyFeedback();
  }
  $("lobby").hidden = !code || seated;
  if (!$("lobby").hidden) paintJoin(table, busy, retryNickname);
  $("member").hidden = !me;
  $("player-details").hidden = !me;
  $("back").hidden = !code || Boolean(me);
  $("back").disabled = busy;
  $("panel-eyebrow").textContent = code ? "PLAYER SEAT" : "FOLDEM LOBBY";
  $("panel-title").textContent = !code ? "Choose a table"
    : me ? me.nickname : seated ? "Connecting to your seat" : "Take a seat";
  const recap = table ? handSummary(table) : "";
  $("recap").hidden = Boolean(me) || !recap;
  $("recap").textContent = me ? "" : recap;
  const playerRecap = $("player-recap");
  playerRecap.hidden = !me || !recap;
  if (playerRecap.textContent !== recap) playerRecap.textContent = recap;
  const cards = me?.cards || [];
  $("pocket").replaceChildren(...cards.map(card));
  const handType = cards.length ? table.hand_type || "" : "";
  const label = $("hand-type");
  label.hidden = !handType;
  if (label.textContent !== handType) label.textContent = handType;
  if (!me) {
    raiseKey = "";
    showRaiseForm(false);
    return;
  }
  $("stack").textContent = nums.format(me.stack);
  const notice = playerNotice(table, me);
  if ($("notice").textContent !== notice) $("notice").textContent = notice;
  const ready = $("ready");
  ready.hidden = !me.eligible;
  // submit() blocks repeat clicks. Keep focus and hover while it is pending.
  ready.setAttribute("aria-disabled", String(busy));
  ready.value = me.ready ? Operation.UNREADY : Operation.READY;
  ready.firstChild.textContent = me.ready ? "Not ready " : "Ready ";
  ready.lastElementChild.hidden = me.ready;
  $("leave").disabled = busy;
  paintActions(table, busy);
}

function playerNotice(view, me) {
  if (me.eligible) {
    const players = view.players.filter((p) => p.eligible);
    const ready = players.filter((p) => p.ready).length;
    return players.length === 1 ? "Waiting for another player."
      : `${ready} of ${players.length} players ready.`;
  }
  if (view.actor === me.id) return "Your turn. Choose an action.";
  if (me.status === "busted") {
    return "Your stack is empty. Leave and rejoin for a fresh stack.";
  }
  if (view.phase === "finished") {
    return "You sit out the next hand because your seat is between the " +
      "button and the small blind.";
  }
  const actor = view.players.find((p) => p.id === view.actor);
  if (!actor) return view.message;
  if (me.status === "waiting") return "Please wait for this hand to end.";
  return "Waiting for " + actor.nickname + " to act.";
}

function betAtStop(stop) {
  return Math.max(Number(amount.min), Math.min(stop, Number(amount.max)));
}

function selectSliderStop(stop) {
  slider.valueAsNumber = stop;
  const bet = betAtStop(stop);
  slider.setAttribute("aria-valuetext", nums.format(bet) + " chips");
  return bet;
}

function setRaiseLimits(min, max) {
  amount.min = min;
  amount.max = max;
  amount.value = min;

  // The native range takes uniform steps. Its outer stops represent the
  // exact legal limits, even when those limits fall between multiples of ten.
  slider.min = Math.floor(min / sliderStep) * sliderStep;
  slider.max = Math.ceil(max / sliderStep) * sliderStep;
  slider.hidden = min === max;
  selectSliderStop(Number(slider.min));
  $("amount-min").textContent = nums.format(min);
  $("amount-max").textContent = nums.format(max);
}

function showRaiseForm(open) {
  raiseForm.hidden = !open;
  raiseToggle.setAttribute("aria-expanded", String(open));
}

function paintActions(view, busy) {
  moves.hidden = view.actor !== view.me;
  const legal = view.legal;
  for (const button of document.querySelectorAll("[data-move]")) {
    const move = button.dataset.move;
    button.hidden = !legal[move];
    button.disabled = busy;
    if (move === "call") {
      button.textContent = "Call " + nums.format(legal.call_amount);
    }
  }
  raiseToggle.hidden = !legal.raise;
  raiseToggle.disabled = busy;
  // All-in can be legal even when no full raise is available.
  const allInGroup = legal.raise ? raiseForm : moves;
  if (allIn.parentElement !== allInGroup) allInGroup.append(allIn);
  // A player who has left the table can still have an outstanding bet.
  const opening = view.phase !== "preflop" && legal.check;
  raiseButton.disabled = busy;
  raiseToggle.textContent = raiseButton.textContent = opening ? "Bet" : "Raise";
  $("amount-label").textContent = opening ? "Bet amount" : "Raise to";
  const min = legal.min_raise_to;
  const max = legal.max_raise_to;
  amount.disabled = busy || !legal.raise;
  const key = legal.raise ? [view.hand, view.turn, min, max].join("/") : "";
  if (key !== raiseKey) {
    showRaiseForm(false);
    if (key) setRaiseLimits(min, max);
  }
  slider.disabled = amount.disabled || slider.hidden;
  raiseKey = key;
}

function useSliderAmount() {
  amount.valueAsNumber = selectSliderStop(slider.valueAsNumber);
}

async function copyCode() {
  const code = $("table-code").textContent;
  try {
    await navigator.clipboard.writeText(code);
    if ($("table-code").textContent === code) setCopyFeedback("Copied");
  } catch {
    // Clipboard access can be unavailable on local HTTP game servers.
    if ($("table-code").textContent !== code) return;
    const range = document.createRange();
    range.selectNodeContents($("table-code"));
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    setCopyFeedback("Code selected");
  }
}

/** Set up the table controls and hand guide. */
export function initControls() {
  $("copy-code").addEventListener("click", copyCode);
  raiseToggle.addEventListener("click", () => showRaiseForm(raiseForm.hidden));
  raiseForm.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    showRaiseForm(false);
    raiseToggle.focus();
  });
  slider.addEventListener("input", useSliderAmount);
  // A click can select the current stop after an off-step amount was typed.
  slider.addEventListener("click", useSliderAmount);
  amount.addEventListener("input", () => {
    // Leave partial or invalid entries alone while the player is typing.
    if (amount.validity.valid && !slider.hidden) {
      const value = amount.valueAsNumber;
      const lower = Math.floor(value / sliderStep) * sliderStep;
      const upper = Math.ceil(value / sliderStep) * sliderStep;
      const nearerLower = value - betAtStop(lower) < betAtStop(upper) - value;
      selectSliderStop(nearerLower ? lower : upper);
    }
  });
  for (const hand of document.querySelectorAll(".hand-rankings [data-cards]")) {
    const example = node("div", "hand-example");
    example.append(...hand.dataset.cards.split(" ").map(card));
    hand.append(example);
  }
  $("guide-open").addEventListener("click", () => {
    const guide = $("guide");
    guide.showModal();
    // Focusing the title may leave the label above it scrolled out of view.
    guide.scrollTop = 0;
  });
}
