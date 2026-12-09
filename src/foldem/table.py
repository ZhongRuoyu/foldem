# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Manage seats, deal eligibility, and play at a Hold'em table."""

from collections.abc import Callable, Collection, Sequence
from typing import Any, Self

from .cards import validate_deck
from .hand import MIN_PLAYERS, Action, Deal, Hand, Phase, Player
from .snapshot import restore_table, table_snapshot
from .view import PlayerStatus, table_view

__all__ = ["BUY_IN", "SEATS", "PlayerStatus", "Table"]

SEATS = 6
BUY_IN = 1000
_MAX_NICKNAME_LENGTH = 20
_Deck = Sequence[str] | Callable[[], Sequence[str]]


def _between(seat: int, start: int, end: int) -> bool:
  """Return whether a seat is strictly between two positions clockwise."""
  return 0 < (seat - start) % SEATS < (end - start) % SEATS


def _prepare_deck(
  deal: Deal, deck: _Deck | None, *, opting_in: Player | None = None
) -> Sequence[str] | None:
  """Validate explicit cards eagerly, but only shuffle for a new hand."""
  dealing = len(deal.players) >= MIN_PLAYERS and all(
    p.ready or p is opting_in for p in deal.players.values()
  )
  if deck is not None and not isinstance(deck, Sequence):
    if not dealing:
      return None
    deck = deck()
  if dealing and deck is None:
    msg = "Supply a deck to start a hand."
    raise ValueError(msg)
  if deck is not None:
    validate_deck(deck)
  return deck if dealing else None


class Table:
  """Run one table from caller-supplied IDs, Unix times, and decks.

  Serialize access and supply the same inputs to replay a game.
  """

  def __init__(self) -> None:
    """Open an empty table with no previous blind positions."""
    self.seats: list[Player | None] = [None] * SEATS
    self.small_blind = self.big_blind = -1
    self.hand = Hand()

  @property
  def turn(self) -> int:
    """Return the decision number used to reject stale actions."""
    return self.hand.turn

  @property
  def runout_at(self) -> float | None:
    """Return the next all-in street deadline, if any."""
    return self.hand.runout_at

  def snapshot(self) -> dict[str, Any]:
    """Store each player once, including departed hands and new arrivals."""
    return table_snapshot(self)

  @classmethod
  def from_snapshot(cls, state: dict[str, Any]) -> Self:
    """Restore an independent table from a trusted private snapshot."""
    table = cls()
    restore_table(table, state)
    return table

  def view(self, player_id: str | None = None) -> dict[str, Any]:
    """Return the public view or a seated player's private cards and moves."""
    return table_view(self, player_id)

  def _seated(self) -> list[Player]:
    """Return the current players in seat order."""
    return [p for p in self.seats if p is not None]

  def player(self, player_id: str) -> Player:
    """Look up a seated player by ID or raise ValueError."""
    for player in self._seated():
      if player.id == player_id:
        return player
    msg = "You do not have a seat at this table."
    raise ValueError(msg)

  def join(self, nickname: object, *, player_id: str) -> str:
    """Take a seat with a fresh stack and a unique player ID."""
    nickname = nickname.strip() if isinstance(nickname, str) else ""
    if (
      not 1 <= len(nickname) <= _MAX_NICKNAME_LENGTH
      or not nickname.isprintable()
    ):
      msg = (
        f"Use 1 to {_MAX_NICKNAME_LENGTH} printable characters "
        "for your nickname."
      )
      raise ValueError(msg)
    if any(
      p.nickname.casefold() == nickname.casefold() for p in self._seated()
    ):
      msg = "That nickname is already in use."
      raise ValueError(msg)
    if None not in self.seats:
      msg = "All six seats are taken."
      raise ValueError(msg)
    if (
      not isinstance(player_id, str)
      or not player_id
      or any(p.id == player_id for p in self._seated())
      or any(p.player.id == player_id for p in self.hand.lineup)
    ):
      msg = "Supply a unique, nonempty player ID."
      raise ValueError(msg)
    player = Player(nickname, BUY_IN, player_id)
    self.seats[self.seats.index(None)] = player
    # An arrival can put an already waiting seat between the button and
    # small blind. Its prior opt-in must not carry into a later deal.
    eligible = self.next_deal().players
    for seat, current in enumerate(self.seats):
      if current and seat not in eligible:
        current.ready = False
    return player.id

  def leave(
    self,
    *player_ids: str,
    now: float,
    deck: _Deck | None = None,
  ) -> None:
    """Release seats and check or fold for departing players in turn.

    Use the departure's Unix time for any runout or new deal.
    Supply a deck as in ready() if leaving starts a new deal.
    """
    departing = {self.player(key) for key in player_ids}
    # Check the projected lineup before releasing seats. A failed shuffle
    # must leave both the lineup and the players' readiness intact.
    deal = self.next_deal(excluding=departing)
    cards = _prepare_deck(deal, deck)
    for player in departing:
      self.seats[self.seats.index(player)] = None
    betting = self.hand.actor is not None
    self._play_departed(now)
    if not self._seated():
      # A final departure can start a runout or check through to showdown.
      # Keep it for spectators, but restart the rotation for future players.
      self.small_blind = self.big_blind = -1
      if self.runout_at is None and (not betting or not self.hand.tabled):
        self.hand = Hand()
      return
    if cards is not None:
      self._deal(deal, now, cards)

  def ready(
    self,
    player_id: str,
    *,
    now: float,
    deck: _Deck | None = None,
  ) -> bool:
    """Opt into the next deal and report whether the table changed.

    If this starts a hand, supply a full shuffled deck or a function
    returning one. The function is called only when a deal starts.
    Deal from the end of the deck and time runouts from now (Unix seconds).
    """
    player = self.player(player_id)
    if player.ready:
      return False
    deal = self.next_deal()
    if player not in deal.players.values():
      msg = (
        "You can only get ready between hands with chips and an eligible seat."
      )
      raise ValueError(msg)
    cards = _prepare_deck(deal, deck, opting_in=player)
    player.ready = True
    if cards is not None:
      self._deal(deal, now, cards)
    return True

  def unready(self, player_id: str) -> bool:
    """Withdraw from the next deal and report whether readiness changed."""
    player = self.player(player_id)
    if player not in self.next_deal().players.values():
      msg = "You can only cancel readiness between hands in an eligible seat."
      raise ValueError(msg)
    changed = player.ready
    player.ready = False
    return changed

  def next_deal(self, *, excluding: Collection[Player] = ()) -> Deal:
    """Compute the next lineup, optionally accounting for pending departures."""
    if self.hand.phase not in (Phase.WAITING, Phase.FINISHED):
      return Deal({})
    funded = {
      i: p
      for i, p in enumerate(self.seats)
      if p is not None and p.stack and p not in excluding
    }
    if len(funded) < MIN_PLAYERS:
      return Deal(funded)
    seats = list(funded)
    if self.big_blind == -1:
      button = seats[0]
      blinds = seats[:2] if len(seats) == MIN_PLAYERS else seats[1:3]
      small, big = blinds
    else:
      small = self.big_blind
      big = min(seats, key=lambda s: (s - small - 1) % SEATS)
      button = self.small_blind
      if button not in seats or self.hand.participant(funded[button]) is None:
        # With no returning small blind, move across every vacancy up to the
        # next small blind so all newcomers can play, even on a dead button.
        button = (small - 1) % SEATS
      elif button != big:
        seats = [s for s in seats if not _between(s, button, small)]
      else:
        # The former small blind is due for the big blind as the table grows.
        button = min(seats, key=lambda s: (small - s - 1) % SEATS)
      if len(seats) == MIN_PLAYERS:
        button = small = next(s for s in seats if s != big)
    order = sorted(seats, key=lambda s: (s - button - 1) % SEATS)
    return Deal({s: funded[s] for s in order}, button, small, big)

  def _deal(self, deal: Deal, now: float, deck: Sequence[str]) -> None:
    """Start a hand with the agreed lineup and a validated deck."""
    first = self.big_blind == -1
    self.small_blind, self.big_blind = deal.small, deal.big
    for p in self._seated():
      p.ready = False
    self.hand = Hand.deal(
      deal,
      number=1 if first else self.hand.number + 1,
      # A new group can opt in from the previous group's final runout.
      # Restart hand numbering, but never reuse the turn they saw.
      turn=self.turn,
      deck=deck,
      now=now,
    )

  def act(
    self,
    player_id: str,
    action: object,
    amount: object = None,
    *,
    now: float,
  ) -> None:
    """Apply a move and time any runout from the given Unix time."""
    participant = self.hand.participant(self.player(player_id))
    if participant is None:
      msg = "You were not dealt into this hand."
      raise ValueError(msg)
    self.hand.act(participant, action, amount, now=now)
    self._play_departed(now)

  def _play_departed(self, now: float) -> None:
    """Check or fold for absent players only when their turn arrives."""
    # A seat may already have a new owner. Follow the original players
    # through consecutive turns and streets until a seated player must act.
    while (actor := self.hand.actor) and actor.player not in self.seats:
      move = Action.FOLD if actor.bet < self.hand.price else Action.CHECK
      self.hand.act(actor, move, now=now)

  def advance_runout(self, now: float) -> int:
    """Deal all streets due by the supplied Unix time and return their count."""
    return self.hand.advance_runout(now)
