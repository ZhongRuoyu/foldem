# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Deal, play, and settle one no-limit Texas Hold'em hand."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Self

from .cards import HOLE_CARDS, HandRank, rank_hand

BIG_BLIND = 10
MIN_PLAYERS = 2
_RUNOUT_INTERVAL = 1


class Phase(StrEnum):
  """The table's phase before, during, or after a hand."""

  WAITING = "waiting"
  """The table is waiting for its first deal."""
  PREFLOP = "preflop"
  """Betting before any community cards are dealt."""
  FLOP = "flop"
  """Betting with three community cards on the board."""
  TURN = "turn"
  """Betting with four community cards on the board."""
  RIVER = "river"
  """The final betting round, with five community cards."""
  FINISHED = "finished"
  """The pot has been awarded for this hand."""


class Action(StrEnum):
  """Moves a player can make during or after a hand."""

  FOLD = "fold"
  """Give up any pots still in contention."""
  CHECK = "check"
  """Pass the action when no chips are owed."""
  CALL = "call"
  """Match the bet up to the player's remaining stack."""
  RAISE = "raise"
  """Increase the bet to the specified street total."""
  ALL_IN = "all_in"
  """Bet the player's entire remaining stack."""
  SHOW = "show"
  """Voluntarily reveal both hole cards after the pot has been awarded."""


STREETS = {
  Phase.PREFLOP: Phase.FLOP,
  Phase.FLOP: Phase.TURN,
  Phase.TURN: Phase.RIVER,
}


@dataclass(eq=False)
class Player:
  """A seated player's identity, balance, and readiness between hands."""

  nickname: str
  stack: int
  id: str
  ready: bool = False


@dataclass
class Deal:
  """Eligible players in deal order and the physical button and blinds.

  Positions remain unset until there are enough players to deal.
  """

  players: dict[int, Player]
  button: int = -1
  small: int = -1
  big: int = -1


@dataclass(eq=False)
class Participant:
  """A player's cards and wagers for this hand, even after leaving."""

  player: Player
  cards: list[str] = field(default_factory=list)
  """Hole cards from the player's most recent deal."""
  folded: bool = False
  bet: int = 0
  """Chips the player has put in on this street."""
  committed: int = 0
  """Chips contributed across all streets of this hand, less refunds."""
  acted_at: int | None = None
  """Street price after the player's last action, or None before acting."""

  def pay(self, amount: int) -> None:
    """Move chips into the pot, or return them for a negative amount."""
    self.player.stack -= amount
    self.bet += amount
    self.committed += amount


@dataclass(frozen=True)
class LastAction:
  """The last betting decision and its call cost or target street total."""

  nickname: str
  move: Action
  amount: int | None
  opening: bool = False
  all_in: bool = False


@dataclass
class Hand:
  """Own one deal from the posting of blinds through settlement."""

  number: int = 0
  turn: int = 0
  phase: Phase = Phase.WAITING
  button: int | None = None
  dealer: str | None = None
  lineup: list[Participant] = field(default_factory=list)
  """Deal order, clockwise from the seat left of the button."""
  actor_index: int | None = None
  board: list[str] = field(default_factory=list)
  deck: list[str] = field(default_factory=list)
  price: int = 0
  """Total street bet a player must match to call in full."""
  last_raise: int = BIG_BLIND
  """Minimum full raise increment for this street."""
  first_to_show: int = 0
  """Lineup index of the river aggressor, or the seat left of the button."""
  tabled: list[str] = field(default_factory=list)
  runout_at: float | None = None
  payouts: dict[str, int] = field(default_factory=dict)
  last_action: LastAction | None = None

  @classmethod
  def deal(
    cls,
    deal: Deal,
    *,
    number: int,
    turn: int,
    deck: Sequence[str],
    now: float,
  ) -> Self:
    """Deal from the end of a shuffled deck, leaving the input intact."""
    dealer = deal.players.get(deal.button)
    seats = {i: Participant(p) for i, p in deal.players.items()}
    hand = cls(
      number=number,
      turn=turn,
      phase=Phase.PREFLOP,
      button=deal.button,
      dealer=dealer.id if dealer else None,
      lineup=list(seats.values()),
      deck=list(deck),
      price=BIG_BLIND,
    )
    for _ in range(HOLE_CARDS):
      for p in hand.lineup:
        p.cards.append(hand.deck.pop())
    for seat, amount in ((deal.small, BIG_BLIND // 2), (deal.big, BIG_BLIND)):
      if seat in seats:
        p = seats[seat]
        p.pay(min(p.player.stack, amount))
    hand._advance(hand.lineup.index(seats[deal.big]), now)
    return hand

  @property
  def actor(self) -> Participant | None:
    """Return the player facing a decision, if any."""
    return (
      self.lineup[self.actor_index] if self.actor_index is not None else None
    )

  def participant(self, player: Player | None) -> Participant | None:
    """Find a seated player's entry in this deal, if they were dealt in."""
    return next((p for p in self.lineup if p.player is player), None)

  def legal(self, entry: Participant | None) -> dict[str, int | bool]:
    """Return available moves, the cost to call, and raise-to limits."""
    turn = entry is not None and entry is self.actor
    owed = max(0, self.price - entry.bet) if turn else 0
    maximum = entry.bet + entry.player.stack if turn else 0
    minimum = self.price + self.last_raise if turn else 0
    # Several short all-ins can collectively reopen betting to a prior actor.
    reopened = turn and (
      entry.acted_at is None or self.price - entry.acted_at >= self.last_raise
    )
    # A raise needs an opponent who can match at least one more chip.
    may_raise = reopened and any(
      p is not entry and not p.folded and p.bet + p.player.stack > self.price
      for p in self.lineup
    )
    return {
      Action.FOLD.value: turn,
      Action.CHECK.value: turn and not owed,
      Action.CALL.value: turn and owed > 0,
      Action.RAISE.value: may_raise and maximum >= minimum,
      Action.ALL_IN.value: turn and (maximum <= self.price or may_raise),
      Action.SHOW.value: (
        self.phase is Phase.FINISHED
        and entry is not None
        and entry in self.lineup
        and not entry.folded
        and entry.player.id not in self.tabled
      ),
      "call_amount": min(owed, entry.player.stack) if turn else 0,
      "min_raise_to": minimum,
      "max_raise_to": maximum,
    }

  def act(
    self,
    entry: Participant,
    action: object,
    amount: object = None,
    *,
    now: float,
  ) -> None:
    """Make a legal move and time any runout from the action's Unix time.

    A raise amount is the total bet on this street.
    """
    if entry is not self.actor and action != Action.SHOW:
      msg = "It is not your turn."
      raise ValueError(msg)
    legal = self.legal(entry)
    try:
      move = Action(action if isinstance(action, str) else "")
    except ValueError:
      msg = "Unknown action."
      raise ValueError(msg) from None
    if not legal[move]:
      msg = "That action is unavailable."
      raise ValueError(msg)
    if move is not Action.RAISE and amount is not None:
      msg = "Only a raise takes an amount."
      raise ValueError(msg)

    if move is Action.SHOW:
      self.tabled.append(entry.player.id)
      return
    if move in (Action.FOLD, Action.CHECK):
      entry.folded = move is Action.FOLD
      self.last_action = LastAction(entry.player.nickname, move, None)
    else:
      self.last_action = self._bet(entry, move, amount, legal)
    entry.acted_at = self.price
    self._advance(self.lineup.index(entry), now)

  def _bet(
    self,
    entry: Participant,
    move: Action,
    amount: object,
    legal: dict[str, int | bool],
  ) -> LastAction:
    """Apply a wager and record its effect before refunds or settlement."""
    if move is Action.RAISE:
      if (
        type(amount) is not int
        or not legal["min_raise_to"] <= amount <= legal["max_raise_to"]
      ):
        msg = "Choose a raise within the allowed range."
        raise ValueError(msg)
      target = amount
    elif move is Action.ALL_IN:
      target = legal["max_raise_to"]
    else:
      target = entry.bet + legal["call_amount"]
    # Classify an all-in by how it changes the price, regardless of
    # whether the player chose Call, Raise, or All-in.
    previous_price = self.price
    cost = target - entry.bet
    entry.pay(cost)
    raised = target > previous_price
    if raised:
      if self.phase is Phase.RIVER:
        self.first_to_show = self.lineup.index(entry)
      self.last_raise = max(self.last_raise, target - previous_price)
      self.price = target
    return LastAction(
      entry.player.nickname,
      Action.RAISE if raised else Action.CALL,
      target if raised else cost,
      opening=previous_price == 0,
      all_in=not entry.player.stack,
    )

  def _advance(self, after: int, now: float) -> None:
    """Find the next actor clockwise after a lineup index.

    Deal subsequent streets or settle the hand when betting closes.
    """
    # Invalidate the prior decision even if the same seat acts next.
    self.turn += 1
    live = [p for p in self.lineup if not p.folded]
    able = [p for p in live if p.player.stack]
    if len(able) == 1:
      # The last stack need only match the chips actually posted.
      self.price = max(p.bet for p in self.lineup if p is not able[0])
    pending = [
      p
      for p in able
      if p.bet < self.price or (len(able) > 1 and p.acted_at is None)
    ]
    if len(live) > 1 and pending:
      self.actor_index = self.lineup.index(
        next(p for p in self._clockwise(after + 1) if p in pending)
      )
      return
    # Only a live hand can have an unmatched bet. Return its excess before
    # carrying the matched contributions into the next street or showdown.
    first, second, *_ = sorted(self.lineup, key=lambda p: -p.bet)
    if first.bet > second.bet:
      first.pay(second.bet - first.bet)
    for p in self.lineup:
      p.bet = 0
      p.acted_at = None
    if len(live) == 1 or self.phase is Phase.RIVER:
      self._finish(live)
    elif sum(bool(p.player.stack) for p in live) < MIN_PLAYERS:
      # No side-pot betting remains. Publish the hands before drawing again.
      self.actor_index = None
      self.tabled = [p.player.id for p in live]
      self.runout_at = now + _RUNOUT_INTERVAL
    else:
      self._deal_street()
      self.actor_index = next(
        i for i, p in enumerate(self.lineup) if not p.folded and p.player.stack
      )

  def _clockwise(self, start: int) -> list[Participant]:
    """Return the dealt players in table order starting at a lineup index."""
    return self.lineup[start:] + self.lineup[:start]

  def _deal_street(self) -> None:
    """Burn one card and deal the next community street."""
    self.phase = STREETS[self.phase]
    self.deck.pop()
    count = 3 if self.phase is Phase.FLOP else 1
    self.board.extend(self.deck.pop() for _ in range(count))
    self.price = 0
    self.last_raise = BIG_BLIND

  def advance_runout(self, now: float) -> int:
    """Deal overdue all-in streets, settle once, and return the street count."""
    streets = 0
    while self.runout_at is not None and self.runout_at <= now:
      self._deal_street()
      streets += 1
      if self.phase is Phase.RIVER:
        self.runout_at = None
        self._finish([p for p in self.lineup if not p.folded])
      else:
        self.runout_at += _RUNOUT_INTERVAL
    return streets

  def _payouts(
    self, live: list[Participant], ranks: dict[Participant, HandRank]
  ) -> dict[Participant, int]:
    """Return each winner's share, including uncontested side pots."""
    if len(live) == 1:
      # A walk with a dead small blind can have a zero pot after the refund.
      return {live[0]: sum(p.committed for p in self.lineup)}

    # Only live hands set pot limits. Folded chips contribute to each layer
    # without splitting a tied pot or affecting the order of odd chips.
    payouts = dict.fromkeys(live, 0)
    low = 0
    for high in sorted({p.committed for p in live}):
      amount = sum(
        min(p.committed, high) - min(p.committed, low) for p in self.lineup
      )
      low = high
      eligible = [p for p in live if p.committed >= high]
      best = max(ranks[p] for p in eligible)
      # The lineup starts left of the button, where odd chips go first.
      winners = [p for p in eligible if ranks[p] == best]
      share, odd = divmod(amount, len(winners))
      for i, p in enumerate(winners):
        payouts[p] += share + (i < odd)
    return {p: amount for p, amount in payouts.items() if amount}

  def _finish(self, live: list[Participant]) -> None:
    """Award the pot and record the winners of the completed hand."""
    self.actor_index = None
    self.phase = Phase.FINISHED
    ranks: dict[Participant, HandRank] = {}
    if len(live) > 1:
      ranks = {p: rank_hand(p.cards + self.board) for p in live}
      if any(p.player.stack == 0 for p in live):
        self.tabled = [p.player.id for p in live]
      else:
        # In show order, muck only hands beaten by a hand already face up.
        best = None
        for p in self._clockwise(self.first_to_show):
          if p in ranks and (best is None or ranks[p] >= best):
            best = ranks[p]
            self.tabled.append(p.player.id)
    payouts = self._payouts(live, ranks)
    self.payouts = {p.player.id: amount for p, amount in payouts.items()}
    for p, amount in payouts.items():
      p.player.stack += amount
