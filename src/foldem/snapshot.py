# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Encode private table state and restore the shared players in a deal."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .hand import Action, Hand, LastAction, Participant, Phase, Player

if TYPE_CHECKING:
  from .table import Table

_VERSION = 1
# The snapshot schema is explicit. Adding a dataclass field must not silently
# change the stored game. Only immutable scalar fields can be copied by name.
_HAND_FIELDS = (
  "number",
  "turn",
  "button",
  "dealer",
  "actor_index",
  "price",
  "last_raise",
  "first_to_show",
  "runout_at",
)
_WAGER_FIELDS = ("folded", "bet", "committed", "acted_at")


def _player(player: Player) -> dict[str, Any]:
  """Store one balance, including readiness for the next deal."""
  return {
    "nickname": player.nickname,
    "stack": player.stack,
    "id": player.id,
    "ready": player.ready,
  }


def _hand(hand: Hand) -> dict[str, Any]:
  """Copy the deal, including hidden cards and any pending runout."""
  last = hand.last_action
  return {
    **{key: getattr(hand, key) for key in _HAND_FIELDS},
    "phase": hand.phase.value,
    "lineup": [
      {
        "player": _player(p.player),
        "cards": p.cards.copy(),
        **{key: getattr(p, key) for key in _WAGER_FIELDS},
      }
      for p in hand.lineup
    ],
    "board": hand.board.copy(),
    "deck": hand.deck.copy(),
    "tabled": hand.tabled.copy(),
    "payouts": hand.payouts.copy(),
    "last_action": {
      "nickname": last.nickname,
      "move": last.move.value,
      "amount": last.amount,
      "opening": last.opening,
      "all_in": last.all_in,
    }
    if last is not None
    else None,
  }


def table_snapshot(table: Table) -> dict[str, Any]:
  """Return a detached JSON-compatible snapshot, storing each player once."""
  return {
    "version": _VERSION,
    "seats": [p.id if p else None for p in table.seats],
    "waiting": [
      _player(p)
      for p in table.seats
      if p is not None and table.hand.participant(p) is None
    ],
    "small_blind": table.small_blind,
    "big_blind": table.big_blind,
    "hand": _hand(table.hand),
  }


def _restore_hand(data: dict[str, Any]) -> Hand:
  """Restore the deal without drawing cards or retaining mutable inputs."""
  last = data["last_action"]
  if last is not None:
    last = LastAction(
      last["nickname"],
      Action(last["move"]),
      last["amount"],
      opening=last["opening"],
      all_in=last["all_in"],
    )
  return Hand(
    **{key: data[key] for key in _HAND_FIELDS},
    phase=Phase(data["phase"]),
    lineup=[
      Participant(
        player=Player(**p["player"]),
        cards=p["cards"].copy(),
        **{key: p[key] for key in _WAGER_FIELDS},
      )
      for p in data["lineup"]
    ],
    board=data["board"].copy(),
    deck=data["deck"].copy(),
    tabled=data["tabled"].copy(),
    payouts=data["payouts"].copy(),
    last_action=last,
  )


def restore_table(table: Table, state: dict[str, Any]) -> None:
  """Reconnect seats to their balances in a trusted private snapshot."""
  if state.get("version") != _VERSION:
    msg = "Unsupported table snapshot version."
    raise ValueError(msg)
  hand = _restore_hand(state["hand"])
  players = {p.player.id: p.player for p in hand.lineup}
  players.update((p["id"], Player(**p)) for p in state["waiting"])
  # Keep the table's current capacity when fewer positions were saved.
  for index, key in enumerate(state["seats"]):
    table.seats[index] = players[key] if key else None
  table.hand = hand
  table.small_blind = state["small_blind"]
  table.big_blind = state["big_blind"]
