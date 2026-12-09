import { Operation } from "./connection.js";

/** Look up a control in the cardroom document. */
export const $ = (id) => document.getElementById(id);
const amount = $("amount");
const slider = $("amount-slider");
const sliderStep = Number(slider.step);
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

function seat(table, player, index) {
  const el = node("div", "seat");
  const initial = player ? Array.from(player.nickname)[0].toUpperCase()
    : index + 1;
  const avatar = node("span", "avatar", initial);
  if (table?.dealer_seat === index) {
    const badge = node("span", "dealer", "D");
    const label = player && table.dealer === player.id
      ? "Dealer button" : "Dead button";
    badge.title = label;
    badge.setAttribute("aria-label", label);
    avatar.append(badge);
  }
  if (!player) {
    el.classList.add("open");
    el.append(avatar, node("span", "seat-name", "Open seat"));
    return el;
  }
  const name = player.nickname + (table.me === player.id ? " (you)" : "");
  const label = node("strong", "seat-name", name);
  label.title = name;
  const line = [nums.format(player.stack)];
  const payout = table.payouts.find((p) => p.id === player.id);
  if (player.bet > 0) line.push("Bet " + nums.format(player.bet));
  else if (player.checked) line.push("Check");
  if (table.actor === player.id) {
    el.classList.add("turn");
    line.push("To act");
  } else if (payout) {
    el.classList.add("winner");
    line.push(payout.amount ? "Won " + nums.format(payout.amount) : "Won");
  } else if (player.status !== "active" && !player.ready) {
    line.push(player.status.charAt(0).toUpperCase() + player.status.slice(1));
  }
  if (player.ready) line.push("Ready");
  const info = node("span", "seat-info", line.join(" / "));
  info.title = info.textContent;
  el.append(avatar, label, info);
  if (player.tabled) el.append(exposedCards(player.cards));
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

/** Draw the seats, board, and pot, clearing them while disconnected. */
export function paintTable(table) {
  const players = table?.players || [];
  const seats = Array.from({ length: 6 }, (_, i) =>
    seat(table, players.find((p) => p.seat === i), i));
  $("far-seats").replaceChildren(...seats.slice(0, 3));
  // Reverse the near edge so seats run clockwise around the table.
  $("near-seats").replaceChildren(...seats.slice(3).reverse());
  const board = Array.from({ length: 5 }, (_, i) => card(table?.board[i]));
  $("board").replaceChildren(...board);
  const departed = (table?.departed_hands || []).map((hand) =>
    departedHand(hand, table.phase));
  $("departed-hands").replaceChildren(...departed);
  $("pot").textContent = nums.format(table?.pot || 0);
  $("occupied").textContent = players.length + " / 6 seats";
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
  // The interrupted join may have claimed the last seat.
  const full = !retryNickname && table?.players.length >= 6;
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
}

/** Refresh the lobby or private controls for the latest table view. */
export function paintPanel(table, { code, seated, retryNickname, busy }) {
  const me = table?.players.find((p) => p.id === table.me);
  $("layout").classList.toggle("choosing", !code);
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
  $("back").hidden = !code || Boolean(me);
  $("back").disabled = busy;
  $("panel-eyebrow").textContent = code ? "PLAYER SEAT" : "FOLDEM LOBBY";
  $("panel-title").textContent = !code ? "Choose a table"
    : me ? me.nickname : seated ? "Connecting to your seat" : "Take a seat";
  const recap = table ? handSummary(table) : "";
  $("recap").hidden = Boolean(me) || !recap;
  $("recap").textContent = me ? "" : recap;
  const cards = me?.cards || [];
  $("pocket").replaceChildren(...cards.map(card));
  const handType = cards.length ? table.hand_type || "" : "";
  $("hand-type-row").hidden = !handType;
  const label = $("hand-type");
  if (label.textContent !== handType) label.textContent = handType;
  if (!me) {
    raiseKey = "";
    return;
  }
  $("stack").textContent = nums.format(me.stack) + " chips";
  const notice = playerNotice(table, me);
  $("notice").textContent = recap ? recap + " " + notice : notice;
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

function paintActions(view, busy) {
  $("moves").hidden = view.actor !== view.me;
  const legal = view.legal;
  for (const button of document.querySelectorAll("[data-move]")) {
    const move = button.dataset.move;
    button.hidden = !legal[move];
    button.disabled = busy;
    if (move === "call") {
      button.textContent = "Call " + nums.format(legal.call_amount);
    }
  }
  $("raise-form").hidden = !legal.raise;
  // A player who has left the table can still have an outstanding bet.
  const opening = view.phase !== "preflop" && legal.check;
  const raiseButton = $("raise-form").querySelector("button");
  raiseButton.disabled = busy;
  raiseButton.textContent = opening ? "Bet" : "Raise";
  $("amount-label").textContent = opening ? "Bet amount" : "Raise to";
  const min = legal.min_raise_to;
  const max = legal.max_raise_to;
  amount.disabled = busy || !legal.raise;
  const key = legal.raise ? [view.hand, view.turn, min, max].join("/") : "";
  if (key && key !== raiseKey) setRaiseLimits(min, max);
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

/** Set up the copy button, raise slider, and hand guide once. */
export function initControls() {
  $("copy-code").addEventListener("click", copyCode);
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
