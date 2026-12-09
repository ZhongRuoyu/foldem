# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""No-limit betting and settlement with unequal stacks and tied hands."""

import pytest

from foldem.hand import BIG_BLIND
from foldem.table import Table

from . import DECK

SMALL_BLIND = BIG_BLIND // 2
BOARD = "2s 3s 7h 8h Td"


def _deal(stacks: list[int], *, board: str = BOARD) -> tuple[Table, list[str]]:
  """Deal descending pocket pairs, starting with aces on the button."""
  ranks = "AKQJ9"[: len(stacks)]
  deal_order = ranks[1:] + ranks[:1]
  top: list[str] = [rank + suit for suit in "cd" for rank in deal_order]
  flop_a, flop_b, flop_c, turn, river = board.split()
  top.extend(["4s", flop_a, flop_b, flop_c, "5s", turn, "6s", river])
  deck = [card for card in DECK if card not in top]
  deck.extend(reversed(top))

  table = Table()
  seats = [table.join(rank, player_id=rank) for rank in ranks]
  # Arrange stacks carried over from prior hands, then play via public moves.
  for index, chips in enumerate(stacks):
    player = table.seats[index]
    assert player is not None
    player.stack = chips
  for seat in seats:
    table.ready(seat, deck=deck, now=0)
  return table, seats


def _check_remaining_streets(table: Table) -> None:
  for _ in range(3 * len(table.view()["players"])):
    actor = table.view()["actor"]
    if actor is None:
      break
    table.act(actor, "check", now=0)
  assert table.view()["phase"] == "finished"


def _payouts(view: dict) -> dict[str, int]:
  """Index the public settlement by player, including vacated seats."""
  return {p["id"]: p["amount"] for p in view["payouts"]}


@pytest.mark.parametrize("call", ["call", "all_in"])
@pytest.mark.parametrize("stack", [45, 100])
def test_all_in_call_reports_only_the_chips_added(
  call: str, stack: int
) -> None:
  table, (button, big) = _deal([100, stack])
  table.act(button, "all_in", now=0)
  table.act(big, call, now=0)
  expected = f"K called {stack - BIG_BLIND} (all-in)."
  assert table.view()["last_action"] == expected
  table = Table.from_snapshot(table.snapshot())
  table.advance_runout(3)
  assert table.view(button)["last_action"] == expected


@pytest.mark.parametrize(("move", "amount"), [("raise", 100), ("all_in", None)])
def test_all_in_raise_reports_the_street_total(
  move: str, amount: int | None
) -> None:
  table, (button, big) = _deal([100, 100])
  table.act(button, move, amount, now=0)
  assert table.view(big)["last_action"] == "A raised to 100 (all-in)."


def test_short_all_in_opening_bet_and_raise() -> None:
  table, (button, small, big) = _deal([100, 12, 14])
  table.act(button, "call", now=0)
  table.act(small, "call", now=0)
  table.act(big, "check", now=0)
  table.act(small, "all_in", now=0)
  assert table.view()["last_action"] == "K bet 2 (all-in)."
  table.act(big, "all_in", now=0)
  assert table.view()["last_action"] == "Q raised to 4 (all-in)."


@pytest.mark.parametrize(("last_shove", "reopens"), [(89, False), (90, True)])
def test_short_all_ins_cumulatively_reopen_a_full_raise(
  last_shove: int, *, reopens: bool
) -> None:
  table, (button, small, big, first) = _deal([200, 75, last_shove, 200])
  opening_bet = 50
  raise_increment = opening_bet - BIG_BLIND
  table.act(first, "raise", opening_bet, now=0)
  table.act(button, "call", now=0)
  table.act(small, "all_in", now=0)
  table.act(big, "all_in", now=0)
  legal = table.view(first)["legal"]
  assert legal["call_amount"] == last_shove - opening_bet
  assert legal["raise"] is reopens
  assert legal["all_in"] is reopens
  if reopens:
    min_raise_to = last_shove + raise_increment
    assert legal["min_raise_to"] == min_raise_to
    table.act(first, "raise", min_raise_to, now=0)
  else:
    with pytest.raises(ValueError, match="action is unavailable"):
      table.act(first, "all_in", now=0)
    table.act(first, "call", now=0)
  assert table.view()["actor"] == button


@pytest.mark.parametrize("big_stack", [49, 50, 51])
def test_raise_requires_an_opponent_who_can_exceed_the_call(
  big_stack: int,
) -> None:
  shove = 50
  table, (button, small, big) = _deal([shove, 200, big_stack])
  table.act(button, "all_in", now=0)
  legal = table.view(small)["legal"]
  assert legal["call_amount"] == shove - SMALL_BLIND
  can_raise = big_stack > shove
  assert legal["raise"] is can_raise
  assert legal["all_in"] is can_raise
  if can_raise:
    table.act(small, "raise", legal["min_raise_to"], now=0)
  else:
    with pytest.raises(ValueError, match="action is unavailable"):
      table.act(small, "raise", legal["min_raise_to"], now=0)
    with pytest.raises(ValueError, match="action is unavailable"):
      table.act(small, "all_in", now=0)
    table.act(small, "call", now=0)
  assert table.view(big)["legal"]["all_in"]
  table.act(big, "all_in", now=0)
  assert table.view()["pot"] == shove + big_stack + max(shove, big_stack)


def test_only_the_posted_portion_of_a_short_big_blind_can_be_called() -> None:
  short_stack = 7
  table, (small, big) = _deal([100, short_stack])
  legal = table.view(small)["legal"]
  assert legal["call_amount"] == short_stack - SMALL_BLIND
  assert not legal["raise"]
  assert not legal["all_in"]
  table.act(small, "call", now=0)
  assert table.advance_runout(3)
  result = table.view(big)
  assert result["phase"] == "finished"
  assert result["board"] == BOARD.split()
  assert result["pot"] == 2 * short_stack
  assert [p["stack"] for p in result["players"]] == [107, 0]
  assert result["players"][1]["status"] == "busted"
  assert not result["players"][1]["eligible"]
  with pytest.raises(
    ValueError, match="only get ready between hands with chips"
  ):
    table.ready(big, now=3)
  table.ready(small, now=3)
  assert table.view()["hand"] == 1
  newcomer = table.join("New", player_id="new")
  table.ready(newcomer, deck=DECK, now=3)
  assert table.view()["hand"] == result["hand"] + 1
  assert table.view(big)["hand_type"] is None


def test_departed_big_blind_can_win_a_walk() -> None:
  table, (button, big) = _deal([100, 100])
  table.leave(big, now=0)
  table = Table.from_snapshot(table.snapshot())
  view = table.view(button)
  assert view["actor"] == button
  assert view["legal"]["call_amount"] == BIG_BLIND - SMALL_BLIND
  assert view["departed_hands"] == [
    {
      "id": big,
      "nickname": "K",
      "status": "active",
      "bet": BIG_BLIND,
      "committed": BIG_BLIND,
      "cards": [],
    }
  ]
  table.act(button, "fold", now=0)
  result = table.view()
  assert _payouts(result) == {big: 2 * SMALL_BLIND}
  assert not result["departed_hands"]
  assert result["players"][0]["stack"] == 100 - SMALL_BLIND


def test_departed_big_blind_recovers_excess_against_two_short_stacks() -> None:
  table, (button, small, big) = _deal([2, 4, 100])
  table.leave(big, now=0)
  table = Table.from_snapshot(table.snapshot())
  table.act(button, "call", now=0)
  assert table.view()["pot"] == 2 + 4 + 4
  assert table.advance_runout(3)
  assert _payouts(table.view()) == {button: 6, small: 4}


@pytest.mark.parametrize("street", ["flop", "turn", "river"])
def test_departed_blind_checks_until_facing_a_bet(street: str) -> None:
  table, (button, big) = _deal([100, 100])
  table.leave(big, now=0)
  table.act(button, "call", now=0)
  # The big blind checks its option and acts first on each later street.
  for phase in ("flop", "turn", "river"):
    view = table.view(button)
    assert view["phase"] == phase
    assert view["actor"] == button
    assert view["legal"]["check"]
    assert view["legal"]["raise"]
    assert view["departed_hands"][0]["cards"] == []
    if phase == street:
      break
    table.act(button, "check", now=0)
  table.act(button, "raise", 20, now=0)
  result = table.view()
  assert result["phase"] == "finished"
  assert _payouts(result) == {button: 2 * BIG_BLIND}
  assert result["players"][0]["stack"] == 100 + BIG_BLIND
  assert not result["departed_hands"]


def test_departed_flop_opener_wins_when_everyone_folds() -> None:
  table, (button, small, big) = _deal([200] * 3)
  table.act(button, "call", now=0)
  table.act(small, "call", now=0)
  table.act(big, "check", now=0)
  wager = 100
  table.act(small, "raise", wager, now=0)
  opener = table.player(small)
  table.leave(small, now=0)
  view = table.view(big)
  assert view["actor"] == big
  assert view["pot"] == 3 * BIG_BLIND + wager
  assert view["legal"]["call_amount"] == wager
  assert view["legal"]["min_raise_to"] == 2 * wager
  assert view["departed_hands"][0]["bet"] == wager
  assert view["departed_hands"][0]["committed"] == BIG_BLIND + wager
  table.act(big, "fold", now=0)
  assert table.view(button)["legal"]["call_amount"] == wager
  table.act(button, "fold", now=0)
  result = table.view()
  assert _payouts(result) == {small: 3 * BIG_BLIND}
  assert opener.stack == 200 + 2 * BIG_BLIND
  assert not result["departed_hands"]


def test_departed_raise_is_refunded_only_the_uncalled_excess() -> None:
  short, opening, raise_to = 55, 30, 100
  table, (button, small, big, first) = _deal([200, short, 200, 200])
  table.act(first, "raise", opening, now=0)
  table.act(button, "raise", raise_to, now=0)
  table.act(small, "call", now=0)
  table.leave(button, now=0)
  table = Table.from_snapshot(table.snapshot())
  legal = table.view(big)["legal"]
  assert legal["call_amount"] == raise_to - BIG_BLIND
  assert legal["min_raise_to"] == 2 * raise_to - opening
  table.act(big, "fold", now=0)
  legal = table.view(first)["legal"]
  assert legal["call_amount"] == raise_to - opening
  assert legal["raise"]
  table.act(first, "fold", now=0)
  view = table.view()
  assert view["runout"]
  assert view["departed_hands"][0]["committed"] == short
  assert view["departed_hands"][0]["cards"] == ["Ac", "Ad"]
  assert table.advance_runout(float("inf"))
  assert _payouts(table.view()) == {button: 2 * short + opening + BIG_BLIND}


@pytest.mark.parametrize("opened", [True, False])
def test_snapshot_preserves_the_exact_raise_increment(*, opened: bool) -> None:
  prior, shove = 40, 65
  table, (button, small, big, first, second) = _deal(
    [200, 200, 200, shove, 200]
  )
  if opened:
    table.act(first, "raise", 20, now=0)
  else:
    table.act(first, "call", now=0)
  table.act(second, "raise", prior, now=0)
  for seat in (button, small, big):
    table.act(seat, "call", now=0)
  table.act(first, "all_in", now=0)
  table.leave(button, now=0)
  table = Table.from_snapshot(table.snapshot())
  # The original 20-chip raise allows a further 25 to reopen betting.
  # Calling instead leaves a 30-chip increment in effect.
  legal = table.view(second)["legal"]
  increment = max(shove - prior, prior - (20 if opened else BIG_BLIND))
  assert legal["min_raise_to"] == shove + increment
  assert legal["raise"] is opened


def test_departed_raise_still_faces_a_short_big_blind() -> None:
  short, wager = 3, 100
  table, (button, small, big, first) = _deal([200, 200, short, 200])
  table.act(first, "raise", wager, now=0)
  table.leave(first, now=0)
  view = table.view(button)
  assert view["pot"] == wager + SMALL_BLIND + short
  assert view["legal"]["call_amount"] == wager
  assert view["legal"]["min_raise_to"] == 2 * wager - BIG_BLIND
  table.act(button, "fold", now=0)
  table.act(small, "fold", now=0)
  assert table.advance_runout(float("inf"))
  # Queens win the main pot. Jacks cover the folded small blind.
  assert _payouts(table.view()) == {
    big: 3 * short,
    first: 2 * (SMALL_BLIND - short),
  }


def test_departed_river_raiser_still_shows_first() -> None:
  table, (button, small, big, first) = _deal([200] * 4)
  for seat in (first, button, small):
    table.act(seat, "call", now=0)
  table.act(big, "check", now=0)
  while table.view()["phase"] != "river":
    table.act(table.view()["actor"], "check", now=0)
  opening, wager = 20, 100
  table.act(small, "check", now=0)
  table.act(big, "raise", opening, now=0)
  table.act(first, "raise", wager, now=0)
  table.leave(first, now=0)
  table = Table.from_snapshot(table.snapshot())
  assert table.view(button)["legal"]["min_raise_to"] == 2 * wager - opening
  for seat in (button, small, big):
    table.act(seat, "call", now=0)
  result = table.view()
  assert table.hand.tabled == [first, button]
  assert result["departed_hands"][0]["cards"] == ["Jc", "Jd"]
  assert _payouts(result) == {button: 4 * (BIG_BLIND + wager)}


@pytest.mark.parametrize("leave_first", [False, True])
@pytest.mark.parametrize(("move", "pot"), [("call", 250), ("fold", 210)])
def test_departing_caller_keeps_the_same_hand_before_or_after_a_short_call(
  move: str, pot: int, *, leave_first: bool
) -> None:
  table, (button, small, big) = _deal([100, 200, 50], board="Ks 3s 7h 8h Td")
  table.act(button, "all_in", now=0)
  table.act(small, "call", now=0)
  if leave_first:
    table.leave(small, now=0)
    table = Table.from_snapshot(table.snapshot())
    view = table.view(big)
    assert view["actor"] == big
    assert view["departed_hands"][0]["cards"] == []
    assert view["legal"]["call_amount"] == 50 - BIG_BLIND
    assert not view["legal"]["raise"]
  table.act(big, move, now=0)
  if not leave_first:
    table.leave(small, now=0)
  assert table.view()["departed_hands"][0]["cards"] == ["Kc", "Kd"]
  assert table.advance_runout(float("inf"))
  assert _payouts(table.view()) == {small: pot}


def test_departed_caller_folds_in_turn_to_a_later_raise() -> None:
  table, (button, small, big, first) = _deal(
    [100, 200, 200, 200], board="Ks 3s 7h 8h Td"
  )
  opening, shove = 20, 100
  table.act(first, "raise", opening, now=0)
  table.act(button, "all_in", now=0)
  table.act(small, "call", now=0)
  table.leave(small, now=0)
  table.act(big, "raise", 2 * shove - opening, now=0)
  table = Table.from_snapshot(table.snapshot())
  view = table.view()
  assert view["actor"] == first
  assert [p["id"] for p in view["departed_hands"]] == [small]
  table.act(first, "fold", now=0)
  # The kings fold now. The big blind gets its uncalled raise back.
  assert not table.view()["departed_hands"]
  assert table.player(big).stack == 200 - shove
  assert table.advance_runout(float("inf"))
  assert _payouts(table.view()) == {button: 3 * shove + opening}


def test_short_big_blind_preserves_calls_between_deep_stacks() -> None:
  short_stack = 7
  table, (button, small, _) = _deal([100, 100, short_stack])
  assert table.view(button)["legal"]["call_amount"] == BIG_BLIND
  table.act(button, "call", now=0)
  assert table.view(small)["legal"]["call_amount"] == BIG_BLIND - SMALL_BLIND
  table.act(small, "call", now=0)
  assert table.view()["phase"] == "flop"
  assert table.view()["pot"] == 2 * BIG_BLIND + short_stack
  # The short blind is all-in, but the other two can still bet a side pot.
  assert not any(p["cards"] for p in table.view()["players"])
  _check_remaining_streets(table)
  assert all(p["tabled"] for p in table.view()["players"])


def test_all_in_blinds_run_out_the_board_without_a_betting_turn() -> None:
  short_stack = 3
  table, (small, _) = _deal([short_stack, 10])
  assert not table.view()["board"]
  for count in (3, 4, 5):
    assert table.view()["runout"]
    assert table.view()["last_action"] is None
    assert all(p["cards"] for p in table.view()["players"])
    assert table.view()["actor"] is None
    table = Table.from_snapshot(table.snapshot())
    deadline = table.runout_at
    assert deadline is not None
    assert not table.advance_runout(deadline - 0.1)
    assert table.advance_runout(deadline)
    assert table.view()["board"] == BOARD.split()[:count]
  result = table.view()
  assert not result["runout"]
  assert not table.advance_runout(float("inf"))
  assert result["phase"] == "finished"
  assert result["actor"] is None
  assert result["board"] == BOARD.split()
  assert result["pot"] == 2 * short_stack
  assert _payouts(result) == {small: result["pot"]}
  assert [p["stack"] for p in result["players"]] == [6, 7]


def test_three_pots_and_uncalled_excess_survive_an_all_in_departure() -> None:
  table, (aces, kings, queens, jacks) = _deal([50, 120, 200, 400])
  table.act(jacks, "all_in", now=0)
  table.act(aces, "call", now=0)
  table.leave(aces, now=0)
  newcomer = table.join("New", player_id="new")
  table.act(kings, "call", now=0)
  departed = {
    "id": aces,
    "nickname": "A",
    "status": "all-in",
    "bet": 50,
    "committed": 50,
    "cards": [],
  }
  assert table.view()["departed_hands"] == [departed]
  assert not any(p["cards"] for p in table.view()["players"])
  table.act(queens, "call", now=0)

  public = table.view()
  assert public["board"] == []
  assert public["departed_hands"] == [
    {**departed, "bet": 0, "cards": ["Ac", "Ad"]}
  ]
  assert all(p["tabled"] for p in public["players"] if p["id"] != newcomer)
  assert table.advance_runout(float("inf"))
  result = table.view(newcomer)
  assert result["phase"] == "finished"
  assert result["pot"] == 50 + 120 + 200 + 200
  assert result["last_action"] == "Q called 190 (all-in)."
  assert _payouts(result) == {aces: 200, kings: 210, queens: 160}
  # Aces win 4 * 50 even after leaving. Kings win 3 * 70, queens win
  # 2 * 80, and the last 200 go back to jacks without entering a pot.
  assert {
    "nickname": "A",
    "id": aces,
    "amount": 200,
    "hand_type": "One pair",
  } in result["payouts"]
  assert [p["stack"] for p in result["players"]] == [1000, 210, 160, 200]
  assert result["hand_type"] is None
  assert result["players"][0]["cards"] == []


@pytest.mark.parametrize("reverse_departures", [False, True])
def test_simultaneous_departures_preserve_the_caller_for_each_side_pot(
  *,
  reverse_departures: bool,
) -> None:
  table, (aces, kings, queens, jacks) = _deal(
    [200, 200, 25, 50], board="Qs Js 7h 8h Td"
  )
  table.act(jacks, "all_in", now=0)
  table.act(aces, "raise", 100, now=0)
  table.act(kings, "call", now=0)
  table.act(queens, "call", now=0)
  assert table.view()["phase"] == "flop"
  # Both deep stacks check every street and stay eligible for the side pot.
  table.leave(*((kings, aces) if reverse_departures else (aces, kings)), now=0)
  table = Table.from_snapshot(table.snapshot())
  result = table.view()
  assert result["phase"] == "finished"
  assert result["pot"] == 100 + 100 + 25 + 50
  assert _payouts(result) == {aces: 100, queens: 100, jacks: 75}
  assert {p["id"]: p["hand_type"] for p in result["payouts"]} == {
    aces: "One pair",
    queens: "Three of a kind",
    jacks: "Three of a kind",
  }
  assert [p["stack"] for p in result["players"]] == [100, 75]
  assert {p["id"] for p in result["departed_hands"]} == {aces, kings}


@pytest.mark.parametrize("river", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_fold_closing_all_in_action_preserves_a_departing_callers_showdown(
  *, river: bool, empty: bool
) -> None:
  board = "Ks 3s 7h 8h Td"
  table, (button, small, big) = _deal([100, 200, 200], board=board)
  if river:
    table.act(button, "call", now=0)
    table.act(small, "call", now=0)
    table.act(big, "check", now=0)
    while table.view()["phase"] != "river":
      table.act(table.view()["actor"], "check", now=0)
    table.act(small, "check", now=0)
    table.act(big, "check", now=0)
  table.act(button, "all_in", now=0)
  table.act(small, "call", now=0)
  expiry = 42
  table.leave(*((button, small, big) if empty else (small, big)), now=expiry)
  table = Table.from_snapshot(table.snapshot())
  if not river:
    assert table.runout_at == expiry + 1
    assert table.advance_runout(float("inf"))
  result = table.view()
  assert result["phase"] == "finished"
  assert result["board"] == board.split()
  assert _payouts(result) == {small: 210}
  assert {p["id"] for p in result["departed_hands"]} == (
    {button, small} if empty else {small}
  )


@pytest.mark.parametrize("river", [False, True])
def test_simultaneous_departures_facing_a_bet_fold_without_showing(
  *, river: bool
) -> None:
  table, (button, small, big) = _deal([100] * 3)
  if river:
    table.act(button, "call", now=0)
    table.act(small, "call", now=0)
    table.act(big, "check", now=0)
    while table.view()["phase"] != "river":
      table.act(table.view()["actor"], "check", now=0)
    table.act(small, "check", now=0)
    table.act(big, "raise", 30, now=0)
    table.leave(small, button, now=0)
    winner = big
  else:
    table.act(button, "raise", 30, now=0)
    table.leave(big, small, now=0)
    winner = button
  result = table.view()
  assert result["phase"] == "finished"
  assert _payouts(result) == {winner: result["pot"]}
  assert result["board"] == (BOARD.split() if river else [])
  assert not result["departed_hands"]
  assert not result["players"][0]["tabled"]
  assert result["payouts"][0]["hand_type"] is None
  table.act(winner, "show", now=0)
  assert table.view()["payouts"] == result["payouts"]


def test_river_fold_keeps_both_covered_callers_at_showdown() -> None:
  table, (button, small, big, first) = _deal([200, 200, 200, 100])
  for seat in (first, button, small):
    table.act(seat, "call", now=0)
  table.act(big, "check", now=0)
  while table.view()["phase"] != "river":
    table.act(table.view()["actor"], "check", now=0)
  table.act(small, "check", now=0)
  table.act(big, "check", now=0)
  table.act(first, "all_in", now=0)
  table.act(button, "call", now=0)
  table.act(small, "call", now=0)
  table.leave(big, button, now=0)
  result = table.view()
  assert result["phase"] == "finished"
  assert _payouts(result) == {button: 310}
  assert set(table.hand.tabled) == {first, button, small}


@pytest.mark.parametrize(
  ("small_stack", "small_ending", "departed_payout"),
  [(50, 75, 100), (200, 325, 0)],
)
def test_later_caller_can_claim_matched_bets_from_separate_departures(
  small_stack: int,
  small_ending: int,
  departed_payout: int,
) -> None:
  table, (button, small, _, first, next_seat) = _deal(
    [25, small_stack, 10, 200, 200]
  )
  table.act(first, "raise", 100, now=0)
  table.act(next_seat, "call", now=0)
  table.leave(first, now=0)
  table = Table.from_snapshot(table.snapshot())
  table.leave(next_seat, now=0)
  table.act(button, "call", now=0)
  call_to = min(small_stack, 100)
  assert table.view(small)["legal"]["call_amount"] == call_to - SMALL_BLIND
  table.act(small, "call", now=0)
  _check_remaining_streets(table)
  result = table.view()
  assert result["pot"] == 2 * 100 + 25 + BIG_BLIND + call_to
  # Aces win the first 25 from each other deep seat and the big blind's 10.
  assert [p["stack"] for p in result["players"]] == [110, small_ending, 0]
  assert _payouts(result).get(first, 0) == departed_payout
  assert next_seat not in _payouts(result)
  assert {p["id"] for p in result["departed_hands"]} == {first, next_seat}


def test_departures_check_or_fold_separately_in_the_same_hand() -> None:
  table, (button, small, big, first, next_seat) = _deal(
    [10, 200, 200, 200, 200]
  )
  table.act(first, "raise", 50, now=0)
  for player in (next_seat, button, small, big):
    table.act(player, "call", now=0)
  table.act(small, "raise", 50, now=0)
  table.act(big, "call", now=0)
  table.leave(small, now=0)
  table.leave(big, now=0)
  table.leave(first, next_seat, now=0)
  # The players facing a bet fold. The matched hands check to showdown.
  result = table.view()
  assert result["phase"] == "finished"
  assert _payouts(result) == {button: 50, small: 260}
  assert {p["id"] for p in result["departed_hands"]} == {small, big}


def test_short_big_blind_still_faces_the_departed_players_bets() -> None:
  starting_stack, wager = 40, 100
  table, (button, small, big) = _deal(
    [1000, 1000, starting_stack], board="Qs 3s 7h 8h Td"
  )
  table.act(button, "raise", wager, now=0)
  table.act(small, "call", now=0)
  table.leave(button, now=0)
  table.leave(small, now=0)
  view = table.view(big)
  assert view["actor"] == big
  assert view["legal"]["call_amount"] == starting_stack - BIG_BLIND
  table.act(big, "call", now=0)
  result = table.view()
  assert result["phase"] == "finished"
  assert _payouts(result) == {
    big: 3 * starting_stack,
    button: 2 * (wager - starting_stack),
  }


def test_tied_pot_awards_odd_chip_clockwise_from_the_button() -> None:
  table, (button, small, big) = _deal([100] * 3, board="Ts Js Qs Ks As")
  table.act(button, "call", now=0)
  table.act(small, "fold", now=0)
  table.act(big, "check", now=0)
  _check_remaining_streets(table)
  result = table.view()
  assert set(_payouts(result)) == {button, big}
  assert result["pot"] == 2 * BIG_BLIND + SMALL_BLIND
  assert [p["stack"] for p in result["players"]] == [102, 95, 103]
  assert result["players"][1]["cards"] == []
  assert [p["tabled"] for p in result["players"]] == [True, False, True]


def test_last_river_raiser_tables_even_when_a_later_hand_beats_it() -> None:
  table, (aces, kings, queens, jacks) = _deal([100] * 4)
  for seat in (jacks, aces, kings):
    table.act(seat, "call", now=0)
  table.act(queens, "check", now=0)
  while table.view()["phase"] != "river":
    table.act(table.view()["actor"], "check", now=0)
  table.act(kings, "raise", BIG_BLIND, now=0)
  table.act(queens, "raise", 2 * BIG_BLIND, now=0)
  table = Table.from_snapshot(table.snapshot())
  for seat in (jacks, aces, kings):
    assert not any(p["cards"] for p in table.view()["players"])
    table.act(seat, "call", now=0)
  result = table.view()
  assert _payouts(result) == {aces: result["pot"]}
  # Queens show first, jacks muck, aces show, then kings muck behind aces.
  assert [p["tabled"] for p in result["players"]] == [True, False, True, False]


def test_folded_bets_do_not_split_one_tied_pot_into_multiple_pots() -> None:
  table, (button, small, big, first, next_seat) = _deal(
    [100] * 5, board="Ts Js Qs Ks As"
  )
  preflop_bet, flop_bet = 21, 10
  table.act(first, "raise", preflop_bet, now=0)
  table.act(next_seat, "call", now=0)
  table.act(button, "call", now=0)
  table.act(small, "fold", now=0)
  table.act(big, "fold", now=0)
  table.act(first, "raise", flop_bet, now=0)
  table.act(next_seat, "fold", now=0)
  table.act(button, "call", now=0)
  _check_remaining_streets(table)
  result = table.view()
  preflop_pot = 3 * preflop_bet + SMALL_BLIND + BIG_BLIND
  assert result["pot"] == preflop_pot + 2 * flop_bet
  assert set(_payouts(result)) == {button, first}
  # The 5, 10, and 21 folded chips stay in one even pot, worth 49 each.
  assert [p["stack"] for p in result["players"]] == [118, 95, 90, 118, 79]
