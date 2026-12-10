# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Build public and seat-specific views without exposing private state."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .cards import hand_type
from .hand import BIG_BLIND, Action, Phase

if TYPE_CHECKING:
  from .hand import Hand, Participant, Player
  from .table import Table


class PlayerStatus(StrEnum):
  """A player's status in the public table view."""

  WAITING = "waiting"
  """Seated with chips and waiting to be dealt in."""
  ACTIVE = "active"
  """The player has chips and has stayed in the hand."""
  FOLDED = "folded"
  """Out of contention for this hand's pot."""
  ALL_IN = "all-in"
  """Still in the hand with all remaining chips committed."""
  BUSTED = "busted"
  """Out of chips for the next deal."""


def _message(hand: Hand, last_action: str | None) -> str:
  """Describe the current phase or the most recent betting decision."""
  if hand.phase is Phase.WAITING:
    return "Take a seat to play."
  if hand.phase is Phase.FINISHED:
    return "Hand complete."
  if hand.runout_at is not None:
    return "Betting is closed. All remaining hands are face up."
  if last_action is not None:
    return last_action
  return f"Hand {hand.number}. Blinds are {BIG_BLIND // 2} and {BIG_BLIND}."


def _last_action(table: Table) -> str | None:
  """Describe the last betting decision, even after betting closes."""
  hand = table.hand
  last = hand.last_action
  if last is None:
    return None
  # Names are unique within the deal, but a new arrival can reuse one.
  name = last.nickname
  if any(
    p.player.nickname == name and p.player not in table.seats
    for p in hand.lineup
  ):
    name += " (left)"
  raise_verb = "bet" if last.opening else "raised to"
  verb = {
    Action.FOLD: "folded",
    Action.CHECK: "checked",
    Action.CALL: f"called {last.amount}",
    Action.RAISE: f"{raise_verb} {last.amount}",
  }[last.move]
  suffix = " (all-in)" if last.all_in else ""
  return f"{name} {verb}{suffix}."


def _status(
  hand: Hand, player: Player, entry: Participant | None
) -> PlayerStatus:
  """Describe a player in the current hand, including vacated seats."""
  if entry and entry.folded:
    return PlayerStatus.FOLDED
  if not player.stack:
    if entry and hand.phase is not Phase.FINISHED:
      return PlayerStatus.ALL_IN
    return PlayerStatus.BUSTED
  return PlayerStatus.ACTIVE if entry else PlayerStatus.WAITING


def table_view(table: Table, player_id: str | None = None) -> dict[str, Any]:
  """Return the public view or a seated player's private cards and moves."""
  me = table.player(player_id) if player_id is not None else None
  hand = table.hand
  last_action = _last_action(table)
  mine = hand.participant(me)
  eligible = table.next_deal().players
  # A winner can also show voluntarily after everyone else has folded.
  showdown = (
    hand.phase is Phase.FINISHED and sum(not p.folded for p in hand.lineup) > 1
  )
  players = []
  for seat, p in enumerate(table.seats):
    if p is None:
      continue
    entry = hand.participant(p)
    tabled = p.id in hand.tabled
    players.append(
      {
        "id": p.id,
        "nickname": p.nickname,
        "seat": seat,
        "stack": p.stack,
        "ready": p.ready,
        "eligible": seat in eligible,
        "bet": entry.bet if entry else 0,
        "checked": entry is not None
        and entry.acted_at == 0
        and not entry.folded,
        "status": _status(hand, p, entry).value,
        "tabled": tabled,
        "cards": list(entry.cards) if entry and (tabled or p is me) else [],
      }
    )
  return {
    "hand": hand.number,
    "turn": hand.turn,
    "phase": hand.phase.value,
    "board": list(hand.board),
    "runout": hand.runout_at is not None,
    "departed_hands": [
      {
        "id": p.player.id,
        "nickname": p.player.nickname,
        "status": _status(hand, p.player, p).value,
        "bet": p.bet,
        "committed": p.committed,
        "cards": list(p.cards) if p.player.id in hand.tabled else [],
      }
      for p in hand.lineup
      if p.player not in table.seats
      and not p.folded
      and (hand.phase is not Phase.FINISHED or p.player.id in hand.tabled)
    ],
    "pot": sum(p.committed for p in hand.lineup),
    "seat_count": len(table.seats),
    "players": players,
    "dealer": hand.dealer,
    "dealer_seat": hand.button,
    "actor": hand.actor.player.id if hand.actor is not None else None,
    "me": player_id,
    "hand_type": hand_type(mine.cards + hand.board) if mine else None,
    "legal": hand.legal(mine),
    "payouts": [
      {
        "id": p.player.id,
        "nickname": p.player.nickname,
        "amount": hand.payouts[p.player.id],
        "hand_type": hand_type(p.cards + hand.board)
        if showdown and p.player.id in hand.tabled
        else None,
      }
      for p in hand.lineup
      if p.player.id in hand.payouts
    ],
    "last_action": last_action,
    "message": _message(hand, last_action),
  }
