# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Seat lifetimes, subscription messages, and private room persistence."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from foldem import room as room_module
from foldem.hand import BIG_BLIND
from foldem.room import (
  SEAT_TIMEOUT,
  TABLE_TIMEOUT,
  UNUSED_TABLE_TIMEOUT,
  Room,
  parse_subscription,
)
from foldem.table import BUY_IN, Table

from . import DECK

if TYPE_CHECKING:
  from .conftest import Clock


def _join(room: Room, nickname: str) -> tuple[str, str]:
  seat, status = room.dispatch("join", None, {"nickname": nickname})
  assert status == HTTPStatus.CREATED
  return seat["table"]["me"], "Bearer " + seat["token"]


def _ready(room: Room, header: str) -> dict:
  """Send a newly joined seat's first decision."""
  data = {"turn": room.table.turn, "command_id": 0}
  view, status = room.dispatch("ready", header, data)
  assert status == HTTPStatus.OK
  return view


def _leave(room: Room, header: str) -> None:
  """Release the seat using its current decision ID and turn."""
  view, status = room.dispatch("table", header)
  assert status == HTTPStatus.OK
  data = {"turn": view["turn"], "command_id": view["command_id"]}
  assert room.dispatch("leave", header, data)[1] == HTTPStatus.OK


def test_public_reads_do_not_extend_an_empty_tables_lifetime(
  clock: Clock,
) -> None:
  room = Room()
  deadline = clock.now + 300
  clock.now = deadline - 1
  assert room.dispatch("table", None)[1] == HTTPStatus.OK
  assert room.next_deadline() == deadline
  clock.now = deadline
  assert room.is_expired()
  assert (
    room.dispatch("join", None, {"nickname": "Late"})[1] == HTTPStatus.NOT_FOUND
  )


@pytest.mark.parametrize("used", [False, True])
def test_spectators_suspend_expiry_without_renewing_seats(
  clock: Clock, *, used: bool
) -> None:
  room = Room()
  if used:
    _join(room, "Ada")
  room.set_watching(watching=True)
  room = Room.from_snapshot(room.snapshot())
  assert room.watching
  clock.now += 2 * TABLE_TIMEOUT
  assert room.dispatch("table", None)[1] == HTTPStatus.OK
  assert not room.seated
  assert room.next_deadline() is None

  room.set_watching(watching=False)
  deadline = clock.now + (TABLE_TIMEOUT if used else UNUSED_TABLE_TIMEOUT)
  room = Room.from_snapshot(room.snapshot())
  assert not room.watching
  clock.now = deadline - 1
  room.set_watching(watching=False)
  assert room.next_deadline() == deadline
  assert not room.is_expired()
  clock.now += 1
  assert room.is_expired()


@pytest.mark.parametrize("offset", [-30, 30])
@pytest.mark.parametrize("sweep_first", [False, True])
def test_late_sweep_uses_the_later_seat_or_spectator_departure(
  clock: Clock, offset: int, *, sweep_first: bool
) -> None:
  room = Room()
  _join(room, "Ada")
  room.set_watching(watching=True)
  seat_left = clock.now + SEAT_TIMEOUT
  viewer_left = seat_left + offset
  clock.now = seat_left + TABLE_TIMEOUT
  if sweep_first:
    assert room.process_timers()
  room.set_watching(watching=False, now=viewer_left)
  if not sweep_first:
    assert room.process_timers()
  assert room.next_deadline() == max(seat_left, viewer_left) + TABLE_TIMEOUT
  assert room.is_expired() == (viewer_left < seat_left)


def test_only_the_active_or_connected_seat_is_renewed(clock: Clock) -> None:
  room = Room()
  a, token_a = _join(room, "Ada")
  _, token_b = _join(room, "Bo")
  c, token_c = _join(room, "Cal")
  clock.now += 299
  assert room.dispatch("table", token_b, connected=[a])[1] == HTTPStatus.OK
  assert room.stream_view(c)["me"] == c
  clock.now += 1
  assert room.process_timers(connected=[a])
  assert room.next_deadline(connected=[a]) == clock.now + 299
  assert (
    room.dispatch("table", token_c, connected=[a])[1] == HTTPStatus.UNAUTHORIZED
  )
  clock.now += 299
  assert room.process_timers(connected=[a])
  assert room.next_deadline(connected=[a]) is None
  assert (
    room.dispatch("table", token_b, connected=[a])[1] == HTTPStatus.UNAUTHORIZED
  )

  room.disconnected(a)
  assert room.next_deadline() == clock.now + 300
  clock.now += 299
  assert room.dispatch("table", token_a)[0]["me"] == a


def test_delayed_sweep_uses_the_last_seats_original_deadline(
  clock: Clock,
) -> None:
  room = Room()
  _join(room, "Ada")
  clock.now += 100
  _join(room, "Bo")
  deadline = clock.now + 300 + 3600
  clock.now = deadline + 30
  assert room.process_timers()
  assert not room.process_timers()
  assert room.next_deadline() == deadline
  assert room.is_expired()


def test_expire_removes_all_idle_seats_before_dealing(clock: Clock) -> None:
  room = Room()
  seats = [_join(room, name) for name in ["Ada", "Bo", "Cal", "Dee"]]
  # If Cal leaves first, Dee's ready flag would start a three-handed deal
  # and post Dee's big blind just before Dee's seat expires.
  for _, header in (seats[0], seats[1], seats[3]):
    assert _ready(room, header)["phase"] == "waiting"
  clock.now += 300
  assert room.process_timers(connected=[p for p, _ in seats[:2]])
  view = room.stream_view(None)
  assert [p["id"] for p in view["players"]] == [p for p, _ in seats[:2]]
  assert (view["phase"], view["pot"]) == ("preflop", 15)
  assert [p["bet"] for p in view["players"]] == [5, 10]


def test_expiry_deals_all_in_blinds_at_the_original_deadline(
  clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
  draw = Mock(return_value=DECK)
  monkeypatch.setattr(room_module, "new_deck", draw)
  room = Room()
  a, token_a = _join(room, "Ada")
  b, token_b = _join(room, "Bo")
  _join(room, "Cal")
  small = room.table.seats[0]
  assert small is not None
  small.stack = BIG_BLIND // 2
  for token in (token_a, token_b):
    assert _ready(room, token)["phase"] == "waiting"
  draw.assert_not_called()
  # Cal's expiry starts the hand with Ada all-in for the small blind.
  on_time = Room.from_snapshot(json.loads(json.dumps(room.snapshot())))
  clock.now += SEAT_TIMEOUT
  assert on_time.process_timers(connected=[a, b])
  draw.assert_called_once_with()
  for _ in range(3):
    clock.now += 1
    assert on_time.process_timers(connected=[a, b])
  draw.reset_mock()
  assert room.process_timers(connected=[a, b])
  draw.assert_called_once_with()
  assert room.snapshot() == on_time.snapshot()
  final = room.stream_view(None)
  assert final["phase"] == "finished"
  assert final["pot"] == BIG_BLIND
  assert final["payouts"]


def test_expired_blinds_wait_for_their_turn_to_fold_or_check(
  clock: Clock,
) -> None:
  room = Room()
  button, token = _join(room, "Ada")
  small, small_token = _join(room, "Bo")
  big, big_token = _join(room, "Cal")
  for header in (token, small_token, big_token):
    _ready(room, header)
  turn, revision = room.table.turn, room.revision

  clock.now += SEAT_TIMEOUT
  assert room.process_timers(connected=[button])
  view = room.stream_view(None)
  assert room.revision == revision + 1
  assert (view["actor"], view["turn"]) == (button, turn)
  assert [p["id"] for p in view["players"]] == [button]
  assert [p["id"] for p in view["departed_hands"]] == [small, big]
  assert not any(p["cards"] for p in view["departed_hands"])

  # The small blind owes chips and folds. The big blind checks twice,
  # closing the preflop round and passing the flop action to the button.
  move = {"turn": turn, "command_id": 1, "action": "call"}
  flop, status = room.dispatch("action", token, move, connected=[button])
  assert status == HTTPStatus.OK
  assert (flop["phase"], flop["actor"]) == ("flop", button)
  assert flop["pot"] == 2 * BIG_BLIND + BIG_BLIND // 2
  assert [p["id"] for p in flop["departed_hands"]] == [big]
  assert flop["legal"]["raise"]
  room.table.act(button, "raise", BIG_BLIND, now=clock.now)
  final = room.stream_view(None)
  assert final["phase"] == "finished"
  assert final["departed_hands"] == []
  assert [p["id"] for p in final["payouts"]] == [button]
  assert final["players"][0]["stack"] == BUY_IN + BIG_BLIND + BIG_BLIND // 2


def test_late_sweep_preserves_action_order_across_expirations(
  clock: Clock,
) -> None:
  room = Room()
  button, button_token = _join(room, "Ada")
  blind, blind_token = _join(room, "Bo")
  for token in (button_token, blind_token):
    _ready(room, token)
  waiting, _ = _join(room, "Cal")
  assert room.stream_view(None)["actor"] == button
  # The button is first to act but the big blind's seat expires first.
  clock.now += 1
  room.dispatch("table", button_token)
  on_time = Room.from_snapshot(room.snapshot())
  clock.now += SEAT_TIMEOUT - 1
  assert on_time.process_timers(connected=[waiting])
  assert on_time.stream_view(None)["actor"] == button
  clock.now += 1
  assert on_time.process_timers(connected=[waiting])
  assert room.process_timers(connected=[waiting])
  assert room.snapshot() == on_time.snapshot()
  final = room.stream_view(None)
  # The button folds first despite expiring later. The uncalled half of
  # the big blind is returned before the remaining pot is awarded.
  assert [p["id"] for p in final["payouts"]] == [blind]
  assert final["pot"] == BIG_BLIND


def test_last_voluntary_departure_starts_a_fresh_empty_window(
  clock: Clock,
) -> None:
  room = Room()
  clock.now += UNUSED_TABLE_TIMEOUT - 1
  _, header = _join(room, "Ada")
  clock.now += 200
  _leave(room, header)
  assert room.next_deadline() == clock.now + 3600
  assert room.dispatch("table", header)[1] == HTTPStatus.UNAUTHORIZED


def _two_all_in(room: Room) -> tuple[set[str], str, str]:
  """Return the all-in IDs and credentials for one all-in and the big blind."""
  a, b, c = (_join(room, n) for n in ("Ada", "Bo", "Cal"))
  for _, token in (a, b, c):
    _ready(room, token)
  for token, action in ((a[1], "all_in"), (b[1], "call")):
    data = {"turn": room.table.turn, "command_id": 1, "action": action}
    assert room.dispatch("action", token, data)[1] == HTTPStatus.OK
  assert room.stream_view(None)["actor"] == c[0]
  return {a[0], b[0]}, a[1], c[1]


@pytest.mark.parametrize("join_during_runout", [False, True])
def test_expired_seats_run_out_before_the_next_groups_first_hand(
  clock: Clock, *, join_during_runout: bool
) -> None:
  room = Room()
  old_ids, all_in_token, _ = _two_all_in(room)

  # The last funded seat's expiry closes betting for the two all-ins.
  clock.now += SEAT_TIMEOUT
  assert room.process_timers()
  assert room.next_deadline() == clock.now + 1
  view = room.stream_view(None)
  assert view["players"] == []
  assert view["runout"]
  assert {p["id"] for p in view["departed_hands"]} == old_ids
  assert room.dispatch("table", all_in_token)[1] == HTTPStatus.UNAUTHORIZED
  empty_deadline = clock.now + TABLE_TIMEOUT
  newcomers = ["Dee", "Eli"]
  new_seats = [_join(room, n) for n in newcomers] if join_during_runout else []

  room = Room.from_snapshot(json.loads(json.dumps(room.snapshot())))
  clock.now += 3
  assert room.process_timers()
  final = room.stream_view(None)
  assert final["phase"] == "finished"
  assert final["payouts"]
  assert {p["id"] for p in final["payouts"]} <= old_ids
  assert final["pot"] == 2 * BUY_IN + BIG_BLIND
  if not join_during_runout:
    assert room.next_deadline() == empty_deadline
    new_seats = [_join(room, n) for n in newcomers]
  for _, token in new_seats:
    _ready(room, token)
  new_hand = room.stream_view(None)
  assert new_hand["phase"] == "preflop"
  assert new_hand["hand"] == 1
  assert new_hand["turn"] > final["turn"]
  assert new_hand["dealer"] == new_seats[0][0]
  assert [p["bet"] for p in new_hand["players"]] == [BIG_BLIND // 2, BIG_BLIND]
  assert new_hand["departed_hands"] == []


def test_late_sweep_settles_a_runout_after_the_last_seats_expired(
  clock: Clock,
) -> None:
  room = Room()
  old_ids, _, big_blind = _two_all_in(room)
  clock.now += SEAT_TIMEOUT - 1
  _leave(room, big_blind)
  assert room.stream_view(None)["runout"]
  # The seats expired on the flop. The server next wakes at the river.
  clock.now += 3
  assert room.process_timers()
  final = room.stream_view(None)
  assert final["players"] == []
  assert final["phase"] == "finished"
  assert {p["id"] for p in final["departed_hands"]} == old_ids
  assert final["payouts"]


def test_late_sweep_replays_runout_started_by_earlier_expiry(
  clock: Clock,
) -> None:
  room = Room()
  all_in, _, _ = _two_all_in(room)
  # The funded big blind expires first. The all-in seats expire on the turn.
  clock.now += 2
  for player in all_in:
    room.disconnected(player)
  on_time = Room.from_snapshot(room.snapshot())
  clock.now += SEAT_TIMEOUT - 2
  assert on_time.process_timers()
  for _ in range(3):
    clock.now += 1
    assert on_time.process_timers()
  assert room.process_timers()
  assert room.snapshot() == on_time.snapshot()
  final = room.stream_view(None)
  assert final["phase"] == "finished"
  assert {p["id"] for p in final["departed_hands"]} == all_in
  assert final["payouts"]


def test_snapshot_resumes_the_same_hand_after_a_seat_is_reused(
  clock: Clock,
) -> None:
  room = Room()
  a, auth_a = _join(room, "Ada")
  b, auth_b = _join(room, "Bo")
  c, auth_c = _join(room, "Cal")
  for header in (auth_a, auth_b, auth_c):
    _ready(room, header)
  room.table.act(a, "call", now=clock.now)
  _leave(room, auth_b)
  clock.now += 140
  d, auth_d = _join(room, "Dee")

  saved = json.loads(json.dumps(room.snapshot()))
  restored = Room.from_snapshot(saved)
  assert restored.next_deadline() == room.next_deadline() == clock.now + 160
  assert restored.dispatch("table", auth_b)[1] == HTTPStatus.UNAUTHORIZED
  assert restored.dispatch("table", auth_d)[0]["me"] == d
  for viewer in (None, a, c, d):
    assert restored.stream_view(viewer) == room.stream_view(viewer)
  view = restored.stream_view(None)
  assert b not in {p["id"] for p in view["players"]}
  assert (view["actor"], view["pot"]) == (c, 25)

  # Play both copies through showdown. Each must draw the same board, keep
  # Bo's dead blind in the pot, and leave the replacement seat untouched.
  for actor in (c, c, a, c, a, c, a):
    room.table.act(actor, "check", now=clock.now)
    restored.table.act(actor, "check", now=clock.now)
    assert restored.stream_view(None) == room.stream_view(None)
  final = restored.stream_view(d)
  assert final["phase"] == "finished"
  assert final["hand_type"] is None
  # The remaining players keep three buy-ins plus the blind Bo left behind.
  expected_chips = 3 * BUY_IN + BIG_BLIND // 2
  assert sum(p["stack"] for p in final["players"]) == expected_chips
  assert Room.from_snapshot(saved).stream_view(None) == view


@pytest.mark.parametrize("model", [Room, Table])
def test_snapshots_require_version_one(model: type[Room | Table]) -> None:
  state = model().snapshot()
  assert state["version"] == 1
  state["version"] += 1
  with pytest.raises(ValueError, match="version"):
    model.from_snapshot(state)
  del state["version"]
  with pytest.raises(ValueError, match="version"):
    model.from_snapshot(state)


def test_websocket_subscription_accepts_public_or_private_view() -> None:
  assert parse_subscription("{}") is None
  assert parse_subscription('{"token":"abc"}') == "Bearer abc"


@pytest.mark.parametrize(
  ("message", "error"),
  [
    (None, "text subscription"),
    (b"{}", "text subscription"),
    ("{", "Expecting property name"),
    ("[]", "empty object or a seat token"),
    ('{"token": ""}', "empty object or a seat token"),
    ('{"token": 1}', "empty object or a seat token"),
    ('{"token": "abc", "seat": 1}', "empty object or a seat token"),
    (
      json.dumps({"token": "\u00e9" * 2048}, ensure_ascii=False),
      "text subscription",
    ),
    # Depending on the decoder's recursion limit, this is rejected during
    # JSON decoding or when the decoded list is checked.
    ("[" * 2000 + "]" * 2000, "Invalid subscription|empty object"),
  ],
  ids=[
    "timeout",
    "binary",
    "malformed",
    "array",
    "empty-token",
    "non-text-token",
    "extra-field",
    "oversized-utf8",
    "deep-nesting",
  ],
)
def test_invalid_subscriptions_are_rejected(
  message: object, error: str
) -> None:
  with pytest.raises(ValueError, match=error):
    parse_subscription(message)


@pytest.mark.parametrize(
  "key", [None, [], 12, "", "a" * 63, "X" * 64, "b" * 65]
)
def test_invalid_join_key_does_not_take_a_seat(key: object) -> None:
  room = Room()
  data = {"nickname": "Ada", "join_key": key}
  assert room.dispatch("join", None, data)[1] == HTTPStatus.BAD_REQUEST
  assert not room.seated
  assert not room.revision


@pytest.mark.parametrize("expire", [True, False])
def test_join_key_lives_only_as_long_as_the_seat(
  clock: Clock, *, expire: bool
) -> None:
  room = Room()
  data = {"nickname": "Ada", "join_key": "a" * 64}
  first, status = room.dispatch("join", None, data)
  assert status == HTTPStatus.CREATED
  old_token = "Bearer " + first["token"]
  for name in ("Bo", "Cal", "Dee", "Eli", "Flo"):
    _join(room, name)
  revision = room.revision
  room = Room.from_snapshot(json.loads(json.dumps(room.snapshot())))
  other = {**data, "nickname": "Different"}
  assert room.dispatch("join", None, other)[1] == HTTPStatus.CONFLICT
  clock.now += SEAT_TIMEOUT - 1
  recovered, status = room.dispatch("join", None, data)
  assert status == HTTPStatus.OK
  assert recovered["token"] == first["token"]
  assert recovered["table"] == room.stream_view(first["table"]["me"])
  assert room.revision == revision
  clock.now += 1
  assert room.dispatch("table", old_token)[1] == HTTPStatus.OK
  if expire:
    clock.now += SEAT_TIMEOUT
  else:
    _leave(room, old_token)
  fresh, status = room.dispatch("join", None, data)
  assert status == HTTPStatus.CREATED
  assert fresh["token"] != first["token"]
  assert fresh["table"]["me"] != first["table"]["me"]
  assert room.dispatch("table", old_token)[1] == HTTPStatus.UNAUTHORIZED


def test_revision_tracks_visible_changes_independently_of_turn(
  clock: Clock,
) -> None:
  room = Room()
  a, ada = _join(room, "Ada")
  _, bob = _join(room, "Bob")
  revision = room.revision
  room.dispatch("table", ada)
  assert room.revision == revision
  ready = _ready(room, ada)
  assert _ready(room, ada) == ready
  assert room.revision == revision + 1
  _ready(room, bob)
  turn = room.table.turn
  revision = room.revision
  move = {"turn": turn, "command_id": 1, "action": "fold"}
  assert room.dispatch("action", bob, move)[1] == HTTPStatus.BAD_REQUEST
  assert room.revision == revision
  room.dispatch("action", ada, move)
  assert room.revision == revision + 1
  end = room.table.turn
  room.dispatch("action", bob, {"turn": end, "command_id": 1, "action": "show"})
  assert room.revision == revision + 2
  assert room.table.turn == end
  clock.now += SEAT_TIMEOUT
  assert room.process_timers([a])
  assert room.revision == revision + 3
