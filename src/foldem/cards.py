# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Playing cards and hand comparison for Texas Hold'em."""

from collections import Counter
from collections.abc import Iterable, Sequence
from enum import IntEnum, StrEnum
from itertools import combinations
from random import SystemRandom


class Rank(IntEnum):
  """Card ranks in their ace-high comparison order."""

  TWO = 2
  """Deuce, encoded as '2'."""
  THREE = 3
  """Three, encoded as '3'."""
  FOUR = 4
  """Four, encoded as '4'."""
  FIVE = 5
  """Five, encoded as '5'."""
  SIX = 6
  """Six, encoded as '6'."""
  SEVEN = 7
  """Seven, encoded as '7'."""
  EIGHT = 8
  """Eight, encoded as '8'."""
  NINE = 9
  """Nine, encoded as '9'."""
  TEN = 10
  """Ten, encoded as 'T'."""
  JACK = 11
  """Jack, encoded as 'J'."""
  QUEEN = 12
  """Queen, encoded as 'Q'."""
  KING = 13
  """King, encoded as 'K'."""
  ACE = 14
  """Ace, encoded as 'A', also plays low in a five-high straight."""

  @property
  def symbol(self) -> str:
    """Return the single character used in the deck's card encoding."""
    return str(self.value) if self < Rank.TEN else self.name[0]


class Suit(StrEnum):
  """The suit characters used in encoded cards."""

  CLUBS = "c"
  """Suit suffix in 'Ac' (ace of clubs)."""
  DIAMONDS = "d"
  """Suit suffix in 'Ad' (ace of diamonds)."""
  HEARTS = "h"
  """Suit suffix in 'Ah' (ace of hearts)."""
  SPADES = "s"
  """Suit suffix in 'As' (ace of spades)."""


_CARD_RANKS = {rank.symbol + suit: rank for rank in Rank for suit in Suit}
HOLE_CARDS = 2
_HAND_SIZE = 5
_MAX_CARDS = 7


class HandCategory(IntEnum):
  """The five-card hand categories, ordered from weakest to strongest."""

  HIGH_CARD = 0
  """Five unpaired cards that form neither a straight nor a flush."""
  ONE_PAIR = 1
  """One pair and three kickers of distinct ranks."""
  TWO_PAIR = 2
  """Two pairs of different ranks and a kicker."""
  THREE_OF_A_KIND = 3
  """Three cards of one rank and two unpaired kickers."""
  STRAIGHT = 4
  """Five consecutive ranks in at least two suits."""
  FLUSH = 5
  """Five cards of one suit that do not form a straight."""
  FULL_HOUSE = 6
  """Three cards of one rank and two of another."""
  FOUR_OF_A_KIND = 7
  """Four cards of one rank and a kicker."""
  STRAIGHT_FLUSH = 8
  """Five consecutive ranks in one suit, including a royal flush."""


HandRank = tuple[HandCategory, *tuple[Rank, ...]]

# Multiplicities are ordered from the largest group to the smallest.
_GROUP_CATEGORIES = {
  (4, 1): HandCategory.FOUR_OF_A_KIND,
  (3, 2): HandCategory.FULL_HOUSE,
  (3, 1, 1): HandCategory.THREE_OF_A_KIND,
  (2, 2, 1): HandCategory.TWO_PAIR,
  (2, 1, 1, 1): HandCategory.ONE_PAIR,
}


def new_deck() -> list[str]:
  """Return a freshly shuffled 52-card deck with cards encoded like 'As'."""
  deck = list(_CARD_RANKS)
  SystemRandom().shuffle(deck)
  return deck


def validate_deck(deck: Sequence[str]) -> None:
  """Raise ValueError unless the deck contains each card exactly once."""
  if len(deck) != len(_CARD_RANKS) or set(deck) != _CARD_RANKS.keys():
    msg = "Supply a complete deck of 52 distinct cards."
    raise ValueError(msg)


def _rank_five(cards: tuple[str, ...]) -> HandRank:
  """Return the category and tie breakers for five validated cards."""
  counts = Counter(_CARD_RANKS[card] for card in cards)
  # Ordering groups by size first places pairs and trips before kickers.
  groups = sorted(((n, rank) for rank, n in counts.items()), reverse=True)
  sizes, ranks = zip(*groups, strict=True)
  if len(ranks) != _HAND_SIZE:
    # A repeated rank rules out both a straight and a flush.
    return (_GROUP_CATEGORIES[sizes], *ranks)
  flush = all(card[1] == cards[0][1] for card in cards)
  straight = None
  if ranks[0] - ranks[-1] == _HAND_SIZE - 1:
    straight = ranks[0]
  elif ranks[0] == Rank.ACE and ranks[1] == Rank.FIVE:
    # The ace plays low when the other four distinct ranks top out at five.
    straight = Rank.FIVE

  if straight:
    return (
      HandCategory.STRAIGHT_FLUSH if flush else HandCategory.STRAIGHT,
      straight,
    )
  return (HandCategory.FLUSH if flush else HandCategory.HIGH_CARD, *ranks)


def rank_hand(cards: Iterable[str]) -> HandRank:
  """Rank the best five of five to seven distinct cards.

  The category comes first, followed by the ranks that break ties.
  Larger tuples win and equal tuples split the pot.
  """
  hand = tuple(cards)
  if not _HAND_SIZE <= len(hand) <= _MAX_CARDS or len(set(hand)) != len(hand):
    msg = "A hand must contain five to seven distinct cards."
    raise ValueError(msg)
  if any(card not in _CARD_RANKS for card in hand):
    msg = "Unknown card."
    raise ValueError(msg)
  return max(_rank_five(five) for five in combinations(hand, _HAND_SIZE))


def hand_type(cards: Iterable[str]) -> str:
  """Name the hand formed by two hole cards and the board dealt so far."""
  hand = tuple(cards)
  if len(hand) == HOLE_CARDS:
    first, second = hand
    if first == second or any(
      not isinstance(card, str) or card not in _CARD_RANKS for card in hand
    ):
      msg = "A starting hand must contain two distinct deck cards."
      raise ValueError(msg)
    category = (
      HandCategory.ONE_PAIR if first[0] == second[0] else HandCategory.HIGH_CARD
    )
  else:
    rank = rank_hand(hand)
    if rank == (HandCategory.STRAIGHT_FLUSH, Rank.ACE):
      return "Royal flush"
    category = rank[0]
  return category.name.replace("_", " ").capitalize()
