# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Check gameplay properties across reproducible deals and legal moves."""

import json
from random import Random

import pytest

from foldem.hand import BIG_BLIND, MIN_PLAYERS, Action, Phase
from foldem.table import SEATS, Table

from . import DECK


def _refresh_seats(table: Table, rng: Random, now: int) -> None:
  """Replace seats without emptying the table and resetting the blinds."""
  seated = [p.id for p in table.seats if p]
  if len(seated) > 1:
    table.leave(rng.choice(seated), now=now)

  busted = [p.id for p in table.seats if p and not p.stack]
  funded = sum(1 for p in table.seats if p and p.stack)
  arrivals = max(1, rng.randint(MIN_PLAYERS, SEATS) - funded)
  for i in range(arrivals):
    key = f"{table.hand.number}-{i}"
    table.join(key, player_id=key)
    # Include forced all-ins and stacks too short for a full raise.
    limit = rng.choice([BIG_BLIND, 20 * BIG_BLIND])
    table.player(key).stack = rng.randint(1, limit)
    # All winners may have left. Seat a newcomer before releasing the last
    # busted seat so that even this case preserves the table's history.
    if i == 0 and busted:
      table.leave(*busted, now=now)


def _deal(table: Table, rng: Random, now: int) -> int:
  """Verify the next lineup and blind rotation, returning the chips in play."""
  deck = list(DECK)
  rng.shuffle(deck)
  players = [p for p in table.view()["players"] if p["eligible"]]
  rng.shuffle(players)
  previous_big = table.big_blind
  turn = table.turn
  for player in players:
    table.ready(player["id"], deck=deck, now=now)
  assert table.turn > turn
  assert {p.player.id for p in table.hand.lineup} == {p["id"] for p in players}
  assert all(not p.ready for p in table.seats if p)
  if previous_big >= 0:
    seats = {p["seat"] for p in players}
    clockwise = [(previous_big + i) % SEATS for i in range(1, SEATS + 1)]
    assert table.big_blind == next(s for s in clockwise if s in seats)
    if len(players) == MIN_PLAYERS:
      assert table.hand.button == table.small_blind
      assert {table.small_blind, table.big_blind} == seats
    else:
      assert table.small_blind == previous_big
  return sum(p["stack"] for p in players)


def _check_hand(table: Table, chips: int) -> None:
  """Account for every chip and check the public view after each step."""
  hand = table.hand
  view = table.view()
  stacks = [p.player.stack for p in hand.lineup]
  assert min(stacks) >= 0
  assert all(0 <= p.bet <= p.committed for p in hand.lineup)
  assert sum(stacks) + view["pot"] == chips + sum(
    payout["amount"] for payout in view["payouts"]
  )

  cards = [card for p in hand.lineup for card in p.cards]
  cards.extend(hand.board)
  cards.extend(hand.deck)
  assert len(cards) == len(set(cards))
  assert all(bool(p["cards"]) == p["tabled"] for p in view["players"])
  hands = [*view["players"], *view["departed_hands"]]
  assert {p["id"] for p in hands if p["cards"]} == set(hand.tabled)
  if hand.phase is Phase.FINISHED:
    assert all(p["cards"] for p in view["departed_hands"])
    assert hand.actor is None
    assert hand.runout_at is None
    assert sum(hand.payouts.values()) == view["pot"]
  else:
    assert {p["id"] for p in view["departed_hands"]} == {
      p.player.id
      for p in hand.lineup
      if p.player not in table.seats and not p.folded
    }
    assert not hand.payouts
    assert (hand.actor is None) == view["runout"]
    if hand.actor:
      assert hand.actor.player in table.seats
      assert hand.actor.player.stack
      assert not hand.actor.folded


def _move(table: Table, rng: Random, now: int) -> None:
  """Choose a legal decision, a departure or the next all-in street."""
  if table.runout_at is not None:
    assert table.runout_at == now
    assert table.advance_runout(now)
    return

  players = [p.id for p in table.seats if p]
  if len(players) > 1 and rng.randrange(8) == 0:
    table.leave(*rng.sample(players, rng.randrange(1, len(players))), now=now)
    return

  actor = table.view()["actor"]
  legal = table.view(actor)["legal"]
  move = rng.choice([a for a in Action if legal[a]])
  amount = None
  if move is Action.RAISE:
    amount = rng.randint(legal["min_raise_to"], legal["max_raise_to"])
  turn = table.turn
  table.act(actor, move, amount, now=now)
  assert table.turn > turn


@pytest.mark.parametrize("seed", range(100))
def test_generated_hands(seed: int) -> None:
  """Vary stacks, seating and actions, resuming from JSON at every step."""
  rng = Random(seed)  # noqa: S311 - Reproducible test inputs only.
  table = Table()
  now = 0
  for number in range(1, 5):
    _refresh_seats(table, rng, now)
    chips = _deal(table, rng, now)
    assert table.hand.number == number

    # Each player can check once per street or fold. Other decisions cost
    # at least one chip. Allow three further steps for an all-in runout.
    for _ in range(chips + 5 * len(table.hand.lineup) + 3):
      _check_hand(table, chips)
      saved = table.snapshot()
      restored = Table.from_snapshot(json.loads(json.dumps(saved)))
      assert restored.snapshot() == saved
      assert restored.view() == table.view()
      table = restored
      now += 1
      if table.hand.phase is Phase.FINISHED:
        break
      _move(table, rng, now)
    else:
      pytest.fail("The hand did not settle.")
