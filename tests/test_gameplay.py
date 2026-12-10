# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Seat management, betting rounds, and player views of a Hold'em table."""

import json
from unittest.mock import Mock

import pytest

from foldem.hand import BIG_BLIND, Phase
from foldem.table import BUY_IN, Table

from . import DECK

DealtTable = tuple[Table, list[str]]
SMALL_BLIND = BIG_BLIND // 2


@pytest.fixture
def three_handed() -> DealtTable:
  """Deal three seats a known deck so hole cards and burns are observable."""
  table = Table()
  seats = [table.join(name, player_id=name) for name in ("Ava", "Ben", "Cam")]
  for seat in seats:
    table.ready(seat, deck=DECK, now=0)
  return table, seats


def test_replay_uses_only_supplied_ids_deck_and_times() -> None:
  """Replay a deal triggered by a departure through an all-in showdown."""
  deck = list(DECK)

  def replay(*, restore: bool) -> Table:
    table = Table()
    for name in ("Ada", "Bo", "Cy"):
      table.join(name, player_id=name)
    table.ready("Ada", now=0)
    table.ready("Bo", now=1)
    if restore:
      table = Table.from_snapshot(json.loads(json.dumps(table.snapshot())))
    table.leave("Cy", deck=deck, now=2)
    assert table.view("Bo")["players"][1]["cards"] == [deck[-1], deck[-3]]
    table.act("Ada", "all_in", now=3)
    called_at = 4
    table.act("Bo", "call", now=called_at)
    assert table.runout_at == called_at + 1
    return table

  table = replay(restore=False)
  second = replay(restore=True)
  assert deck == list(DECK)
  assert table.snapshot() == second.snapshot()
  assert table.view()["last_action"] == "Bo called 990 (all-in)."
  deadlines = (5, 6, 7)
  assert table.advance_runout(7) == len(deadlines)
  for now in deadlines:
    assert second.advance_runout(now) == 1
  assert second.advance_runout(8) == 0
  assert table.snapshot() == second.snapshot()
  assert table.view()["phase"] == "finished"
  assert table.view()["last_action"] == "Bo called 990 (all-in)."


@pytest.mark.parametrize("trigger", ["ready", "leave"])
def test_deck_is_drawn_only_when_a_deal_starts(trigger: str) -> None:
  table = Table()
  for name in "ABCD":
    table.join(name, player_id=name)
  draw = Mock(return_value=DECK)
  table.ready("A", deck=draw, now=0)
  table.ready("A", deck=draw, now=1)
  table.ready("B", deck=draw, now=2)
  table.leave("D", deck=draw, now=3)
  draw.assert_not_called()

  # C can complete the lineup by opting in or releasing the last unready seat.
  start = table.ready if trigger == "ready" else table.leave
  start("C", deck=draw, now=4)
  draw.assert_called_once_with()
  assert table.hand.phase is Phase.PREFLOP
  assert table.view("B")["players"][1]["cards"][0] == DECK[-1]


@pytest.mark.parametrize("trigger", ["ready", "leave"])
def test_failed_deal_preserves_seats_and_readiness(trigger: str) -> None:
  table = Table()
  for name in "ABC":
    table.join(name, player_id=name)
  table.ready("A", now=0)
  table.ready("B", now=1)
  start = table.ready if trigger == "ready" else table.leave
  before = table.snapshot()
  with pytest.raises(ValueError, match="deck"):
    start("C", now=2)
  assert table.snapshot() == before
  with pytest.raises(ValueError, match="deck"):
    start("C", deck=lambda: DECK[:-1], now=2)
  assert table.snapshot() == before
  with pytest.raises(RuntimeError, match="shuffle failed"):
    start("C", deck=Mock(side_effect=RuntimeError("shuffle failed")), now=2)
  assert table.snapshot() == before


def test_invalid_replay_inputs_preserve_seats_and_readiness() -> None:
  table = Table()
  first = table.join("Ada", player_id="a")
  second = table.join("Bo", player_id="b")
  table.ready(first, now=0)
  before = table.snapshot()
  with pytest.raises(ValueError, match="deck"):
    table.ready(second, deck=[DECK[0]] * len(DECK), now=0)
  with pytest.raises(ValueError, match="deck"):
    table.leave(second, deck=DECK[:-1], now=0)
  with pytest.raises(ValueError, match="player ID"):
    table.join("Cy", player_id=first)
  assert table.snapshot() == before
  table.ready(second, deck=DECK, now=0)
  table.leave(second, now=0)
  with pytest.raises(ValueError, match="player ID"):
    table.join("Cy", player_id=second)


def test_snapshots_and_views_do_not_share_mutable_game_state(
  three_handed: DealtTable,
) -> None:
  table, (button, _, _) = three_handed
  table.act(button, "raise", 40, now=0)
  original = table.snapshot()
  assert "message" not in original["hand"]
  saved = table.snapshot()
  restored = Table.from_snapshot(saved)
  saved["hand"]["lineup"][0]["cards"].clear()
  saved["hand"]["deck"].clear()
  saved["hand"]["last_action"]["amount"] = 100
  private = restored.view(button)
  private["players"][0]["cards"].clear()
  private["board"].append("2s")
  assert table.snapshot() == restored.snapshot() == original
  assert restored.view(button) == table.view(button)


@pytest.mark.parametrize("nickname", [None, "  ", "a" * 21, "A\nB"])
def test_invalid_nickname_leaves_the_table_empty(nickname: object) -> None:
  table = Table()
  with pytest.raises(ValueError, match="printable characters"):
    table.join(nickname, player_id="a")
  assert table.view()["players"] == []


def test_seats_have_unique_names_and_reuse_vacancies() -> None:
  table = Table()
  first = table.join("  Ava  ", player_id="ava")
  with pytest.raises(ValueError, match="nickname is already in use"):
    table.join("aVA", player_id="duplicate")
  capacity = 10
  assert table.view()["seat_count"] == capacity
  others = [table.join(str(i), player_id=str(i)) for i in range(capacity - 1)]
  players = table.view()["players"]
  assert players[0]["nickname"] == "Ava"
  assert [p["stack"] for p in players] == [1000] * capacity
  assert len({p["id"] for p in players}) == capacity
  with pytest.raises(ValueError, match="All seats are taken"):
    table.join("No room", player_id="overflow")

  table.leave(first, now=0)
  replacement = table.join("Ava", player_id="replacement")
  assert replacement != first
  assert [p["id"] for p in table.view()["players"]] == [replacement, *others]
  with pytest.raises(ValueError, match="You do not have a seat"):
    table.view(first)


def test_departure_of_last_unready_player_starts_heads_up() -> None:
  table = Table()
  ada = table.join("Ada", player_id="ada")
  table.ready(ada, now=0)
  table.ready(ada, now=0)
  assert table.view(ada)["phase"] == "waiting"
  bob, cy = table.join("Bob", player_id="bob"), table.join("Cy", player_id="cy")
  table.ready(bob, now=0)
  assert table.view()["hand"] == 0
  table.leave(cy, deck=DECK, now=0)

  opening = table.view(ada)
  assert opening["phase"] == "preflop"
  assert opening["dealer"] == opening["actor"] == ada
  assert [p["bet"] for p in opening["players"]] == [5, 10]
  assert opening["legal"]["call_amount"] == BIG_BLIND - SMALL_BLIND
  late = table.join("Dee", player_id="dee")
  late_view = table.view(late)
  assert late_view["hand_type"] is None
  assert not late_view["players"][-1]["eligible"]
  assert late_view["players"][-1]["status"] == "waiting"
  assert late_view["players"][-1]["cards"] == []
  with pytest.raises(
    ValueError, match="only get ready between hands with chips"
  ):
    table.ready(late, now=0)
  table.act(ada, "call", now=0)
  closing_turn = table.view()["turn"]
  table.act(bob, "check", now=0)
  assert table.view()["actor"] == bob
  assert table.view()["turn"] > closing_turn


def test_clearing_readiness_between_hands_delays_the_next_deal(
  three_handed: DealtTable,
) -> None:
  table, (button, small, big) = three_handed
  table.act(button, "fold", now=0)
  table.act(small, "fold", now=0)
  table.ready(button, now=0)
  table.ready(small, now=0)
  table.unready(button)
  table.unready(button)
  table.ready(big, now=0)

  waiting = table.view(button)
  assert waiting["phase"] == "finished"
  assert waiting["hand"] == 1
  assert waiting["players"][0]["eligible"]
  assert [p["ready"] for p in waiting["players"]] == [False, True, True]
  table.ready(button, deck=DECK, now=0)
  dealt = table.view(button)
  assert dealt["phase"] == "preflop"
  assert dealt["hand"] == waiting["hand"] + 1
  with pytest.raises(ValueError, match="only cancel readiness between hands"):
    table.unready(button)
  assert table.view(button) == dealt


def test_deal_street_order_and_card_visibility(
  three_handed: DealtTable,
) -> None:
  table, (button, small, big) = three_handed
  public = table.view()
  assert public["dealer"] == public["actor"] == button
  assert public["pot"] == SMALL_BLIND + BIG_BLIND
  assert public["hand_type"] is None
  assert [p["bet"] for p in public["players"]] == [0, 5, 10]
  assert all(p["cards"] == [] for p in public["players"])
  assert not any(public["legal"].values())
  private = table.view(small)
  assert [p["cards"] for p in private["players"]] == [[], ["As", "Ac"], []]
  assert private["hand_type"] == "One pair"
  assert not any(private["legal"].values())

  table.act(button, "call", now=0)
  table.act(small, "call", now=0)
  table.act(big, "check", now=0)
  board = ["Kc", "Qs", "Qh", "Qc", "Jh"]
  for phase, count in (("flop", 3), ("turn", 4), ("river", 5)):
    view = table.view(small)
    assert view["phase"] == phase
    assert view["board"] == board[:count]
    assert view["pot"] == 3 * BIG_BLIND
    assert all(p["bet"] == 0 and not p["checked"] for p in view["players"])
    assert view["legal"]["min_raise_to"] == BIG_BLIND
    for seat in (small, big, button):
      assert table.view()["actor"] == seat
      table.act(seat, "check", now=0)
      if seat == small:
        assert table.view()["players"][1]["checked"]

  end = table.view()
  assert end["phase"] == "finished"
  assert end["actor"] is None
  assert end["payouts"] == [
    {"id": small, "nickname": "Ben", "amount": 30, "hand_type": "Full house"}
  ]
  assert table.view(big)["payouts"] == end["payouts"]
  assert [p["stack"] for p in end["players"]] == [990, 1020, 990]
  # With no river bet the small blind shows first. Both callers are beaten.
  assert [p["cards"] for p in end["players"]] == [[], ["As", "Ac"], []]
  assert table.view(big)["players"][2]["cards"] == ["Ah", "Ks"]
  assert table.view(big)["legal"]["show"]
  table.act(big, "show", now=0)
  assert [p["cards"] for p in table.view()["players"]] == [
    [],
    ["As", "Ac"],
    ["Ah", "Ks"],
  ]
  assert table.view()["payouts"] == end["payouts"]
  assert table.view(small)["hand_type"] == "Full house"


def test_raise_to_counts_chips_already_in_front_of_each_player(
  three_handed: DealtTable,
) -> None:
  table, (button, small, big) = three_handed
  opening_bet, reraise = 27, 60
  assert table.view(button)["legal"]["min_raise_to"] == 2 * BIG_BLIND
  table.act(button, "raise", opening_bet, now=0)
  legal = table.view(small)["legal"]
  assert legal["call_amount"] == opening_bet - SMALL_BLIND
  assert legal["min_raise_to"] == opening_bet + (opening_bet - BIG_BLIND)
  assert legal["max_raise_to"] == BUY_IN
  table.act(small, "call", now=0)
  table.act(big, "raise", reraise, now=0)
  legal = table.view(button)["legal"]
  assert legal["min_raise_to"] == reraise + (reraise - opening_bet)
  assert legal["call_amount"] == reraise - opening_bet
  table.act(button, "call", now=0)
  table.act(small, "call", now=0)
  flop = table.view(small)
  assert flop["phase"] == "flop"
  assert flop["pot"] == 3 * reraise
  assert flop["legal"]["max_raise_to"] == BUY_IN - reraise


def test_last_action_survives_street_changes_and_settlement(
  three_handed: DealtTable,
) -> None:
  table, (button, small, big) = three_handed
  assert table.view()["last_action"] is None
  table.act(button, "raise", 40, now=0)
  assert table.view(small)["last_action"] == "Ava raised to 40."
  table.act(small, "fold", now=0)
  table.act(big, "call", now=0)
  flop = table.view()
  assert flop["phase"] == "flop"
  assert (
    flop["last_action"] == table.view(big)["last_action"] == "Cam called 30."
  )

  table.act(big, "raise", 20, now=0)
  assert table.view()["last_action"] == "Cam bet 20."
  table.act(button, "raise", 40, now=0)
  assert table.view()["last_action"] == "Ava raised to 40."
  table.act(big, "fold", now=0)
  assert table.view()["message"] == "Hand complete."
  assert table.view()["last_action"] == "Cam folded."
  table.act(button, "show", now=0)
  assert table.view()["last_action"] == "Cam folded."
  _ready(table, button, small, big)
  assert table.view()["last_action"] is None


def test_json_snapshot_preserves_phase_and_all_in_view(
  three_handed: DealtTable,
) -> None:
  table, (button, small, _) = three_handed
  table.act(button, "all_in", now=0)
  state = json.loads(json.dumps(table.snapshot()))
  assert state["hand"]["phase"] == "preflop"
  restored = Table.from_snapshot(state)
  assert restored.hand.phase is Phase.PREFLOP
  view = restored.view(small)
  assert view["players"][0]["status"] == "all-in"
  assert view["last_action"] == "Ava raised to 1000 (all-in)."
  assert view["legal"]["all_in"]


def test_saved_raise_stands_after_the_raiser_leaves(
  three_handed: DealtTable,
) -> None:
  table, (button, small, big) = three_handed
  raised = 40
  table.act(button, "raise", raised, now=0)
  before = table.view(small)
  assert before["message"] == "Ava raised to 40."
  table = Table.from_snapshot(table.snapshot())
  assert table.view(small) == before
  table.leave(button, now=0)
  replacement = table.join("Ava", player_id="replacement")
  table = Table.from_snapshot(table.snapshot())
  assert table.view(small)["legal"] == before["legal"]
  assert table.view(replacement)["hand_type"] is None
  assert table.view(replacement)["departed_hands"][0]["cards"] == []
  assert table.view(replacement)["last_action"] == "Ava (left) raised to 40."

  table.act(small, "call", now=0)
  assert table.view()["message"] == "Ben called 35."
  table.act(big, "call", now=0)
  table.act(small, "check", now=0)
  table.act(big, "check", now=0)
  # The departed button closes the flop with an automatic check.
  assert table.hand.phase is Phase.TURN
  assert table.view()["last_action"] == "Ava (left) checked."
  assert table.view()["actor"] == small
  assert table.player(replacement).stack == BUY_IN


@pytest.mark.parametrize(
  ("seat", "action", "amount", "error"),
  [
    (1, "call", None, "not your turn"),
    (0, "check", None, "action is unavailable"),
    (0, "bet", 10, "Unknown action"),
    (0, [], None, "Unknown action"),
    (0, "call", 10, "Only a raise takes an amount"),
    (0, "raise", None, "within the allowed range"),
    (0, "raise", 19, "within the allowed range"),
    (0, "raise", 1001, "within the allowed range"),
    (0, "raise", 20.0, "within the allowed range"),
    (0, "raise", "20", "within the allowed range"),
  ],
)
def test_illegal_action_preserves_turn_and_chips(
  three_handed: DealtTable,
  seat: int,
  action: object,
  amount: object,
  error: str,
) -> None:
  table, seats = three_handed
  before = table.view(seats[0])
  with pytest.raises(ValueError, match=error):
    table.act(seats[seat], action, amount, now=0)
  assert table.view(seats[0]) == before


def test_departure_preserves_turn_and_prior_big_blind_gets_heads_up_button(
  three_handed: DealtTable,
) -> None:
  table, (button, small, big) = three_handed
  table.leave(small, now=0)
  assert table.view()["actor"] == button
  table.act(button, "fold", now=0)
  result = table.view()
  assert result["phase"] == "finished"
  assert result["last_action"] == "Ben (left) folded."
  assert result["hand"] == 1
  assert result["board"] == []
  assert result["payouts"] == [
    {"id": big, "nickname": "Cam", "amount": 10, "hand_type": None}
  ]
  assert all(p["cards"] == [] for p in result["players"])
  assert [p["stack"] for p in result["players"]] == [1000, 1005]
  table.ready(big, now=0)
  table.ready(button, deck=DECK, now=0)
  next_hand = table.view()
  assert next_hand["hand"] == result["hand"] + 1
  assert next_hand["dealer"] == next_hand["actor"] == big
  assert [p["bet"] for p in next_hand["players"]] == [10, 5]


def test_last_players_leaving_resets_the_table(
  three_handed: DealtTable,
) -> None:
  table, seats = three_handed
  table.leave(*seats, now=0)
  assert table.view() == Table().view()


def _ready(table: Table, *seats: str) -> None:
  for seat in seats:
    table.ready(seat, deck=DECK, now=0)


def _fold_to_big_blind(table: Table) -> None:
  while actor := table.view()["actor"]:
    table.act(actor, "fold", now=0)


def test_heads_up_after_both_previous_blinds_depart() -> None:
  table = Table()
  a, b, c, d = (table.join(n, player_id=n) for n in "ABCD")
  _ready(table, a, b, c, d)
  _fold_to_big_blind(table)
  table.leave(b, c, now=0)
  _ready(table, a, d)
  view = table.view()
  assert view["dealer"] == view["actor"] == a
  assert [p["bet"] for p in view["players"]] == [SMALL_BLIND, BIG_BLIND]
  table.act(a, "call", now=0)
  table.act(d, "check", now=0)
  assert table.view()["actor"] == d


def test_blinds_and_action_follow_a_departed_big_blind() -> None:
  table = Table()
  a, b, c, d = (table.join(n, player_id=n) for n in "ABCD")
  _ready(table, a, b, c, d)
  _fold_to_big_blind(table)
  table.leave(c, now=0)
  table = Table.from_snapshot(table.snapshot())

  # The big blind moves from C to D. C's small blind is dead.
  _ready(table, a, b, d)
  view = table.view()
  assert (view["dealer"], view["actor"]) == (b, a)
  assert [p["bet"] for p in view["players"]] == [0, 0, BIG_BLIND]
  _fold_to_big_blind(table)
  walk = table.view()
  assert walk["pot"] == 0
  assert walk["payouts"] == [
    {"id": d, "nickname": "D", "amount": 0, "hand_type": None}
  ]
  assert walk["players"][-1]["stack"] == BUY_IN

  # The button reaches C's empty seat. D gets the first card, acts
  # first postflop, shows first and gets the odd chip on a tied board.
  holes = ["2c", "3c", "4c", "2d", "3d", "4d"]
  streets = ["5c", "Ts", "Js", "Qs", "6c", "Ks", "7c", "As"]
  top = holes + streets
  deck = [card for card in DECK if card not in top]
  _ready(table, a, b)
  table.ready(d, deck=deck + top[::-1], now=0)
  table = Table.from_snapshot(table.snapshot())
  view = table.view(d)
  assert view["dealer"] is None
  assert (view["dealer_seat"], view["actor"]) == (2, b)
  assert [p["bet"] for p in view["players"]] == [BIG_BLIND, 0, SMALL_BLIND]
  assert view["players"][-1]["cards"] == ["2c", "2d"]
  table.act(b, "raise", 21, now=0)
  table.act(d, "call", now=0)
  table.act(a, "call", now=0)
  table.act(d, "raise", BIG_BLIND, now=0)
  table.act(a, "call", now=0)
  table.act(b, "fold", now=0)
  for _ in ("turn", "river"):
    table.act(d, "check", now=0)
    table.act(a, "check", now=0)
  assert table.hand.tabled == [d, a]
  assert table.view()["payouts"] == [
    {"id": d, "nickname": "D", "amount": 42, "hand_type": "Royal flush"},
    {"id": a, "nickname": "A", "amount": 41, "hand_type": "Royal flush"},
  ]


@pytest.mark.parametrize("vacancies", [1, 2])
def test_replacing_the_small_blind_allows_both_newcomers_to_play(
  vacancies: int,
) -> None:
  table = Table()
  a, b = table.join("A", player_id="a"), table.join("B", player_id="b")
  empty = [table.join(str(i), player_id=str(i)) for i in range(vacancies)]
  small, big = (
    table.join("Small", player_id="small"),
    table.join("Big", player_id="big"),
  )
  table.leave(*empty, now=0)
  _ready(table, a, b, small, big)
  _fold_to_big_blind(table)

  # X replaces B and Y takes the adjoining vacancy. Move the button all the
  # way to the next small blind's right, even when that seat is still empty.
  table.leave(b, now=0)
  x, y = table.join("X", player_id="x"), table.join("Y", player_id="y")
  table = Table.from_snapshot(table.snapshot())
  _ready(table, a, x, small, big)
  assert table.hand.phase is Phase.FINISHED
  table.ready(y, deck=DECK, now=0)
  view = table.view()
  assert view["dealer_seat"] == 1 + vacancies
  assert view["dealer"] == (y if vacancies == 1 else None)
  assert view["actor"] == a
  assert all(p["status"] == "active" for p in view["players"])
  bets = [p["bet"] for p in view["players"]]
  assert bets == [0, 0, 0, SMALL_BLIND, BIG_BLIND]


def test_new_seat_between_the_button_and_small_blind_waits_one_hand() -> None:
  table = Table()
  a, b, c, d, e = (table.join(n, player_id=n) for n in "ABCDE")
  table.leave(c, now=0)
  _ready(table, a, b, d, e)
  _fold_to_big_blind(table)
  newcomer = table.join("New", player_id="new")
  waiting = table.view(newcomer)
  assert [p["eligible"] for p in waiting["players"]] == [
    True,
    True,
    False,
    True,
    True,
  ]
  with pytest.raises(ValueError, match="eligible seat"):
    table.ready(newcomer, now=0)
  assert table.view(newcomer) == waiting
  _ready(table, a, b, d, e)
  view = table.view(newcomer)
  assert view["dealer"] == b
  assert view["players"][2]["status"] == "waiting"
  assert not view["players"][2]["ready"]
  assert view["hand_type"] is None
  assert [p["bet"] for p in view["players"]] == [
    0,
    0,
    0,
    SMALL_BLIND,
    BIG_BLIND,
  ]
  _fold_to_big_blind(table)
  _ready(table, a, b, d, e)
  assert table.hand.phase is Phase.FINISHED
  assert table.view()["players"][2]["eligible"]
  table.ready(newcomer, deck=DECK, now=0)
  assert table.view(newcomer)["hand_type"] is not None


def test_arrival_moves_a_ready_seat_out_of_the_next_deal() -> None:
  table = Table()
  a, b, c, d = (table.join(n, player_id=n) for n in "ABCD")
  table.leave(c, now=0)
  _ready(table, a, b, d)
  _fold_to_big_blind(table)
  newcomer = table.join("New", player_id="new")
  table.leave(a, now=0)
  table.ready(newcomer, now=0)
  table.join("Replacement", player_id="replacement")
  skipped = table.view()["players"][2]
  assert skipped["id"] == newcomer
  assert not skipped["eligible"]
  assert not skipped["ready"]
