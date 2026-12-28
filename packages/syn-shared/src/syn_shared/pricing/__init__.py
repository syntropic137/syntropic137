"""Centralized model pricing for token cost estimation.

Single source of truth for LLM model pricing across the platform.
All packages (syn-domain, syn-tokens, syn-adapters) import from here.

Cost is computed from THIS table, for every provider. A harness-reported cost
(the Claude CLI's ``total_cost_usd``) is a cross-check, not the source of
truth: Anthropic documents it as a client-side estimate from a price table
bundled at build time and states it must not drive financial decisions.
Codex reports no cost at all. See ADR-067 (D-1).

An unknown model must never be priced by substitution. Every resolver here
either returns a real rate or says so explicitly - see ``PricedAmount``.

To update pricing when a vendor ships or reprices a model:
1. Add/update entries in ``MODEL_PRICING_TABLE`` below
2. Run ``just qa`` to verify all consumers still pass

ADR-067 replaces step 1 with generation from the agentic-primitives model
registry; until that lands this table is hand-maintained and its rates were
verified 2026-08-16.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, overload

from syn_shared.agents import (
    ANTIGRAVITY_MODEL_SLUGS,
    CLAUDE_MODEL_ALIAS_TARGETS,
    CODEX_MODEL_ALIAS_TARGETS,
    ModelId,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)

_MILLION = Decimal("1_000_000")


class UnknownModelPricingError(LookupError):
    """Raised when a caller requires a rate and no rate exists for the model."""


class PricingStatus(StrEnum):
    """Why a cost is, or is not, a real number.

    Exists so "we could not price this" can never be mistaken for "this was
    free". A bare ``Decimal("0")`` return is what let unpriced codex runs
    render as ``$0.00`` across the API, CLI and dashboard (ADR-067 D3).
    """

    PRICED = "priced"
    """Computed from a verified rate for a known model."""

    PLACEHOLDER = "placeholder"
    """Computed, but from an unconfirmed rate. Treat as an estimate."""

    UNPRICED_UNKNOWN_MODEL = "unpriced_unknown_model"
    """No model id was recorded, so no rate could be selected."""

    UNPRICED_NO_RATE = "unpriced_no_rate"
    """A model id was recorded but the table has no rate for it."""


@dataclass(frozen=True)
class PricedAmount:
    """A cost together with the reason it does or does not exist.

    The only type a cost calculator may return. ``cost`` is ``None`` for every
    non-priced status, which makes "unpriced" structurally impossible to
    confuse with zero at any downstream hop.
    """

    cost: Decimal | None
    status: PricingStatus
    model: str | None = None

    def __post_init__(self) -> None:
        """Reject states where ``cost`` contradicts ``status``.

        The ``unpriced()`` factory guarded one direction, but direct
        construction could still produce ``PricedAmount(None, PRICED)`` or
        ``PricedAmount(Decimal("1"), UNPRICED_NO_RATE)`` - a cost that lies
        about its own provenance, which is the failure this type exists to
        prevent. Validating here makes both unrepresentable.

        Note a priced cost of exactly ``0`` is legitimate: a known model that
        consumed zero tokens really did cost nothing. That is why the invariant
        keys on null-ness, not on truthiness.
        """
        priced = self.status in (PricingStatus.PRICED, PricingStatus.PLACEHOLDER)
        if priced and self.cost is None:
            msg = f"status {self.status} requires a cost, got None"
            raise ValueError(msg)
        if not priced and self.cost is not None:
            msg = f"status {self.status} must have cost=None, got {self.cost}"
            raise ValueError(msg)

    @property
    def is_priced(self) -> bool:
        """True when this amount carries a real (verified or placeholder) rate.

        Derived from ``status``, not from ``cost``, so a legitimate zero-token
        cost of ``0`` is still priced.
        """
        return self.status in (PricingStatus.PRICED, PricingStatus.PLACEHOLDER)

    @classmethod
    def unpriced(cls, status: PricingStatus, model: str | None = None) -> PricedAmount:
        """Build an unpriced amount, guarding against a priced status."""
        if status in (PricingStatus.PRICED, PricingStatus.PLACEHOLDER):
            msg = f"{status} is a priced status; use PricedAmount(cost=..., status=...)"
            raise ValueError(msg)
        return cls(cost=None, status=status, model=model)


# `gpt-5.6` is OpenAI's ALIAS for `gpt-5.6-sol`, not a distinct model, so it
# carries Sol's published rates.
#
# Source: https://developers.openai.com/api/docs/pricing (2026-08-26).
#
# THESE ARE THE SHORT-CONTEXT RATES. OpenAI bills gpt-5.6 in two context tiers.
# The multiplier is NOT uniform: input, cached input and cache write are 2x,
# output is 1.5x (Sol long: $8.00 in, $30.00 out). This table has no tier
# concept, so a run above the long-context threshold is UNDER-priced. Observed sessions on this platform run 897 to
# ~28k input tokens, comfortably short-tier, so short is the correct default.
# Tiering is tracked separately; see the issue linked from ADR-067 phase 2.
#
# WHY THIS KEEPS BEING WRONG. These values have been incorrect twice. They were
# an unverified $15/$60/$1.50 TODO(#780) placeholder, then "verified" on
# 2026-08-16 to $5/$30/$0.50 - which matches no gpt-5.6 tier at all, but IS an
# exact match for OpenAI's `chat-latest` ($5.00 in / $0.50 cached / $30.00 out)
# in the Specialized models table. The entry's own comment says Sol is "the
# model a ChatGPT-account codex login actually runs", so the likely mistake was
# pricing the ChatGPT model rather than the API model. The $6.25 cache write was
# invented; `chat-latest` publishes no cache-write rate.
#
# PROMOTIONAL. The vendor page states Sol's pricing is promotional "at least
# through November 21, 2026". These rates have a known expiry; recheck then.
#
# SERVICE TIERS. OpenAI publishes four (Standard, Batch, Flex, Fast mode). Sol
# short-context output spans $10.00 (Batch/Flex) to $40.00 (Fast). Standard is
# used here because codex does not set `service_tier`. This is also why the
# OpenRouter listing reads $2.00/$10.00: that is the Batch/Flex column, not a
# discount to chase.
#
# DO NOT "correct" these down to the OpenRouter models API. Its $2.00/$10.00
# listing for Sol is OpenAI's Batch/Flex column, not the Standard rate this
# platform bills at. Useful for relative sanity, misleading for absolute rates.
_GPT_5_6_CODEX_INPUT_PER_MILLION = Decimal("4.00")
_GPT_5_6_CODEX_OUTPUT_PER_MILLION = Decimal("20.00")
_GPT_5_6_CODEX_CACHED_INPUT_PER_MILLION = Decimal("0.40")
_GPT_5_6_CODEX_CACHE_WRITE_PER_MILLION = Decimal("5.00")


class CostSplitBasis(StrEnum):
    """How a cost-by-token-type breakdown was arrived at.

    The two are not equally strong claims, so a client must be able to tell
    them apart and label the second one.
    """

    RATE_TABLE = "rate_table"
    """Every priced amount came from this module's rates: each part is
    tokens x that type's rate, and the parts are the total."""

    ALLOCATED = "allocated"
    """At least one amount was a harness-reported total with no breakdown of
    its own. That total is apportioned across the token types in the
    proportions the rate table gives, so the parts still sum to the reported
    total, but no source ever stated them."""


@dataclass(frozen=True)
class TokenTypeCost:
    """A cost in USD split by the kind of token it was spent on.

    ``cache_creation_usd`` is every cache write, 5-minute and 1-hour alike: the
    two differ in rate, not in kind, so they are priced apart and summed here.
    """

    input_usd: Decimal = Decimal("0")
    output_usd: Decimal = Decimal("0")
    cache_creation_usd: Decimal = Decimal("0")
    cache_read_usd: Decimal = Decimal("0")

    @property
    def total(self) -> Decimal:
        return self.input_usd + self.output_usd + self.cache_creation_usd + self.cache_read_usd

    def __add__(self, other: TokenTypeCost) -> TokenTypeCost:
        return TokenTypeCost(
            input_usd=self.input_usd + other.input_usd,
            output_usd=self.output_usd + other.output_usd,
            cache_creation_usd=self.cache_creation_usd + other.cache_creation_usd,
            cache_read_usd=self.cache_read_usd + other.cache_read_usd,
        )

    def allocated_to(self, total: Decimal) -> TokenTypeCost | None:
        """These proportions applied to ``total``, or None when they cannot be.

        None when this split is zero but ``total`` is not: there are no
        proportions to apportion by, and inventing some would be a guess.
        """
        own = self.total
        if own.is_zero():
            return TokenTypeCost() if total.is_zero() else None
        return TokenTypeCost(
            input_usd=total * self.input_usd / own,
            output_usd=total * self.output_usd / own,
            cache_creation_usd=total * self.cache_creation_usd / own,
            cache_read_usd=total * self.cache_read_usd / own,
        )

    def canonical(self) -> TokenTypeCost:
        """Every part in canonical form (see ``canonical_cost_usd``)."""
        return TokenTypeCost(
            input_usd=canonical_cost_usd(self.input_usd),
            output_usd=canonical_cost_usd(self.output_usd),
            cache_creation_usd=canonical_cost_usd(self.cache_creation_usd),
            cache_read_usd=canonical_cost_usd(self.cache_read_usd),
        )


@dataclass(frozen=True)
class CacheWrites:
    """Cache writes split by the rate each is billed at (#2145).

    A 1-hour write costs more than a 5-minute one (2x input against 1.25x), so
    pricing needs the split, not the total: pass ``five_minute`` as
    ``cache_creation`` and ``one_hour`` as ``cache_creation_1h``.
    """

    five_minute: int
    one_hour: int

    @classmethod
    def from_recorded(cls, total: int, one_hour: int = 0) -> CacheWrites:
        """Split a recorded row's cache writes: ``total`` of every TTL, ``one_hour`` of it 1-hour.

        A ``TOKEN_USAGE`` row stores the total in ``cache_creation_tokens`` and
        the 1-hour share beside it in ``cache_creation_1h_tokens`` (#2145 B2a).
        A row written before that has no share, so ``one_hour`` is 0 and every
        write is 5-minute, exactly as it was always priced. A share outside
        ``0..total`` cannot be true of one row, so it is clamped: the cost of a
        bad row never exceeds pricing all of its writes at the 1-hour rate.
        """
        one_hour = min(max(one_hour, 0), max(total, 0))
        return cls(five_minute=max(total, 0) - one_hour, one_hour=one_hour)


@dataclass(frozen=True)
class ModelPricing:
    """Pricing for an LLM model, in USD per million tokens."""

    model_id: ModelId
    input_per_million: Decimal
    output_per_million: Decimal
    cache_creation_per_million: Decimal
    """The 5-minute cache-write rate: what ``cache_creation`` tokens cost."""
    cache_read_per_million: Decimal
    cache_creation_1h_per_million: Decimal
    """The 1-hour cache-write rate: what ``cache_creation_1h`` tokens cost."""

    def calculate_cost(
        self,
        input_tokens: int,
        output_tokens: int,
        cache_creation: int = 0,
        cache_read: int = 0,
        *,
        cache_creation_1h: int = 0,
    ) -> Decimal:
        """Calculate cost from token counts.

        ``cache_creation`` counts 5-minute cache writes and ``cache_creation_1h``
        1-hour ones; each is priced at its own rate.

        Returns:
            Total cost in USD.
        """
        return self.cost_by_token_type(
            input_tokens,
            output_tokens,
            cache_creation,
            cache_read,
            cache_creation_1h=cache_creation_1h,
        ).total

    def cost_by_token_type(
        self,
        input_tokens: int,
        output_tokens: int,
        cache_creation: int = 0,
        cache_read: int = 0,
        *,
        cache_creation_1h: int = 0,
    ) -> TokenTypeCost:
        """The same cost as ``calculate_cost``, split by token type.

        ``calculate_cost`` is defined as this split's total, so the two cannot
        disagree. Both kinds of cache write land in ``cache_creation_usd``.
        """
        return TokenTypeCost(
            input_usd=Decimal(input_tokens) * self.input_per_million / _MILLION,
            output_usd=Decimal(output_tokens) * self.output_per_million / _MILLION,
            cache_creation_usd=(
                Decimal(cache_creation) * self.cache_creation_per_million
                + Decimal(cache_creation_1h) * self.cache_creation_1h_per_million
            )
            / _MILLION,
            cache_read_usd=Decimal(cache_read) * self.cache_read_per_million / _MILLION,
        )


# ---------------------------------------------------------------------------
# Pricing table: all supported Claude models
#
# Source: https://docs.anthropic.com/en/docs/about-claude/pricing
# Last updated: 2026-04-06
#
# Cache pricing multipliers (relative to base input price) for the Claude
# rows that FOLLOW the multipliers (not every row does - read each row):
#   - Cache creation (5-min TTL): 1.25x
#   - Cache read:                 0.10x
# Opus 5.5 and Sonnet 5.5 break the cache-read one: both read at 0.05x of input
# ($0.20 / $0.10), set explicitly from the vendor page rather than derived.
#
# 1-hour cache write: 2x base input on EVERY Claude row (Opus 5.5: $8.00, not
# the $5.00 5-min rate). Set explicitly per row, never derived, so a row whose
# vendor breaks the multiplier cannot silently inherit it. OpenAI publishes no
# 1-hour write; the OpenAI rows set it equal to their cache-write rate, so a
# count that ever reached them would never be priced at zero.
# Only the live phase cost limiter feeds a 1-hour count so far (#2145 slice
# B1); recorded costs are priced from stored totals at the 5-min rate until
# the stored observation carries the split (slice B2).
# ---------------------------------------------------------------------------

MODEL_PRICING_TABLE: dict[ModelId, ModelPricing] = {
    # --- Current generation (read 2026-12-28) ---
    # https://platform.claude.com/docs/en/about-claude/pricing . Fable 5.2 reads
    # its cache at 0.025x of input, Opus 5.6 and Sonnet 5.6 at 0.05x.
    ModelId.CLAUDE_FABLE_5_2: ModelPricing(
        model_id=ModelId.CLAUDE_FABLE_5_2,
        input_per_million=Decimal("8.00"),
        output_per_million=Decimal("40.00"),
        cache_creation_per_million=Decimal("10.00"),
        cache_read_per_million=Decimal("0.20"),
        cache_creation_1h_per_million=Decimal("16.00"),
    ),
    ModelId.CLAUDE_OPUS_5_6: ModelPricing(
        model_id=ModelId.CLAUDE_OPUS_5_6,
        input_per_million=Decimal("4.00"),
        output_per_million=Decimal("20.00"),
        cache_creation_per_million=Decimal("5.00"),
        cache_read_per_million=Decimal("0.20"),
        cache_creation_1h_per_million=Decimal("8.00"),
    ),
    ModelId.CLAUDE_SONNET_5_6: ModelPricing(
        model_id=ModelId.CLAUDE_SONNET_5_6,
        input_per_million=Decimal("2.00"),
        output_per_million=Decimal("10.00"),
        cache_creation_per_million=Decimal("2.50"),
        cache_read_per_million=Decimal("0.10"),
        cache_creation_1h_per_million=Decimal("4.00"),
    ),
    # https://developers.openai.com/api/docs/pricing , SHORT-CONTEXT (<=272K input)
    # Standard tier, 30-minute cache write. The long-context tier (2x input and
    # cache, 1.5x output) is not modelled, as for gpt-6.1-sol.
    ModelId.GPT_6_3_ASTRA: ModelPricing(
        model_id=ModelId.GPT_6_3_ASTRA,
        input_per_million=Decimal("8.00"),
        output_per_million=Decimal("40.00"),
        cache_creation_per_million=Decimal("10.00"),
        cache_read_per_million=Decimal("0.40"),
        cache_creation_1h_per_million=Decimal("10.00"),
    ),
    ModelId.GPT_6_2_SOL: ModelPricing(
        model_id=ModelId.GPT_6_2_SOL,
        input_per_million=Decimal("2.00"),
        output_per_million=Decimal("10.00"),
        cache_creation_per_million=Decimal("2.50"),
        cache_read_per_million=Decimal("0.10"),
        cache_creation_1h_per_million=Decimal("2.50"),
    ),
    # https://aistudio.google.com/docs/pricing , paid Standard tier, read
    # 2026-12-28. One rate at every prompt length; output includes thinking.
    # Caching is implicit: no write is billed or reported apart from input, so
    # the write rates repeat the input rate and price nothing.
    ModelId.GEMINI_4_NEON: ModelPricing(
        model_id=ModelId.GEMINI_4_NEON,
        input_per_million=Decimal("3.00"),
        output_per_million=Decimal("15.00"),
        cache_creation_per_million=Decimal("3.00"),
        cache_read_per_million=Decimal("0.15"),
        cache_creation_1h_per_million=Decimal("3.00"),
    ),
    # --- Alias targets (verified 2026-09-24) ---
    # Opus 5.5: $4 in / $5 5-min cache write / $0.20 cache read / $20 out per
    # MTok. Native 1M context with no long-context premium. Cache read is an
    # explicit 0.05x of input, NOT the 0.10x multiplier above - do not derive it.
    ModelId.CLAUDE_OPUS_5_5: ModelPricing(
        model_id=ModelId.CLAUDE_OPUS_5_5,
        input_per_million=Decimal("4.00"),
        output_per_million=Decimal("20.00"),
        cache_creation_per_million=Decimal("5.00"),
        cache_read_per_million=Decimal("0.20"),
        cache_creation_1h_per_million=Decimal("8.00"),
    ),
    # Sonnet 5.5: $2 in / $2.50 5-min cache write / $0.10 cache read / $10 out
    # per MTok - exactly half Opus 5.5 on every modelled rate. Read 2026-10-07:
    #   https://docs.claude.com/en/docs/about-claude/pricing
    #   https://docs.claude.com/docs/en/models/sonnet-5-5/whats-new-sonnet-5-5
    #   https://www.anthropic.com/pricing
    # The vendor sources DISAGREE on cache read. The pricing page's table (and
    # the prompt-caching page's table) say $0.20; the same pricing page's prose
    # ("a cache hit costs 5% ... $0.10 USD on Claude Sonnet 5.5"), the
    # what's-new page ("cache reads ... cost $0.10 ... half the Claude Sonnet 5
    # rate") and anthropic.com/pricing say $0.10. $0.10 is taken because it is
    # the stated 0.05x of $2 input and the $0.20 row is identical to Sonnet 5's.
    ModelId.CLAUDE_SONNET_5_5: ModelPricing(
        model_id=ModelId.CLAUDE_SONNET_5_5,
        input_per_million=Decimal("2.00"),
        output_per_million=Decimal("10.00"),
        cache_creation_per_million=Decimal("2.50"),
        cache_read_per_million=Decimal("0.10"),
        cache_creation_1h_per_million=Decimal("4.00"),
    ),
    # Haiku 5.5: $0.10 in / $0.50 out per MTok for prompts up to 100K tokens
    # ($0.50 / $2.50 beyond; that tier is not modelled, so a long prompt is
    # under-priced). All five rates are published, read 2026-12-28:
    # https://platform.claude.com/docs/en/about-claude/pricing
    # The `haiku` target since 2026-10-10, when Haiku 4.5 was retired.
    ModelId.CLAUDE_HAIKU_5_5: ModelPricing(
        model_id=ModelId.CLAUDE_HAIKU_5_5,
        input_per_million=Decimal("0.10"),
        output_per_million=Decimal("0.50"),
        cache_creation_per_million=Decimal("0.125"),
        cache_read_per_million=Decimal("0.01"),
        cache_creation_1h_per_million=Decimal("0.20"),
    ),
    # GPT-6.1-Sol (codex slug `gpt-6.1-sol`, the `gpt-sol` target since
    # 2026-10-06): $2 in / $0.10 cached / $2.50 cache write / $10 out per
    # MTok, SHORT-CONTEXT (<=272K input) Standard tier. Source, retrieved
    # 2026-10-06: https://developers.openai.com/api/docs/pricing and
    # https://developers.openai.com/api/docs/models/gpt-6.1-sol . Above 272K
    # input OpenAI bills 2x input/cache and 1.5x output for the whole request;
    # that tier is not modelled, so a long-context run is under-priced. Only
    # the cached-input rate differs from gpt-6-sol (half).
    ModelId.GPT_6_1_SOL: ModelPricing(
        model_id=ModelId.GPT_6_1_SOL,
        input_per_million=Decimal("2.00"),
        output_per_million=Decimal("10.00"),
        cache_creation_per_million=Decimal("2.50"),
        cache_read_per_million=Decimal("0.10"),
        cache_creation_1h_per_million=Decimal("2.50"),
    ),
    # GPT-6-Sol (codex slug `gpt-6-sol`): $2 in / $0.20 cached / $10 out per
    # MTok, SHORT-CONTEXT Standard tier; the long-context rate was not
    # captured, so a long-context run is under-priced (same caveat as the
    # gpt-5.6 block above). OpenAI publishes no cache-write rate; the row
    # follows the codex convention in this table of 1.25x input.
    ModelId.GPT_6_SOL: ModelPricing(
        model_id=ModelId.GPT_6_SOL,
        input_per_million=Decimal("2.00"),
        output_per_million=Decimal("10.00"),
        cache_creation_per_million=Decimal("2.50"),
        cache_read_per_million=Decimal("0.20"),
        cache_creation_1h_per_million=Decimal("2.50"),
    ),
    # GPT-6-Luna (codex slug `gpt-6-luna`): $0.10 in / $0.01 cached / $0.125
    # cache write / $0.50 out per MTok, SHORT-CONTEXT (<=272K input) Standard
    # tier. Source, retrieved 2026-10-07:
    # https://developers.openai.com/api/docs/pricing and
    # https://developers.openai.com/api/docs/models/gpt-6-luna . All four
    # rates are published. Above 272K input OpenAI bills 2x input/cache and
    # 1.5x output for the whole request; not modelled, as for gpt-6.1-sol.
    ModelId.GPT_6_LUNA: ModelPricing(
        model_id=ModelId.GPT_6_LUNA,
        input_per_million=Decimal("0.10"),
        output_per_million=Decimal("0.50"),
        cache_creation_per_million=Decimal("0.125"),
        cache_read_per_million=Decimal("0.01"),
        cache_creation_1h_per_million=Decimal("0.125"),
    ),
    # --- ADR-067 phase 0 generation ---
    # ANTHROPIC ROWS ONLY: verified 2026-08-16 against the vendor pricing pages
    # and cross-checked against the OpenRouter models API; both agreed. Cache
    # rates follow Anthropic's documented multipliers (read 0.10x, 5-min write
    # 1.25x of base input).
    #
    # The OpenAI rows are NOT covered by that cross-check and must not be read
    # as if they were. OpenRouter lists Sol at OpenAI's Batch/Flex price, not
    # Standard, so the two sources do not agree there. See the gpt-5.6 block
    # above for the authoritative source and its caveats.
    ModelId.CLAUDE_OPUS_5: ModelPricing(
        model_id=ModelId.CLAUDE_OPUS_5,
        input_per_million=Decimal("5.00"),
        output_per_million=Decimal("25.00"),
        cache_creation_per_million=Decimal("6.25"),
        cache_read_per_million=Decimal("0.50"),
        cache_creation_1h_per_million=Decimal("10.00"),
    ),
    ModelId.CLAUDE_SONNET_5: ModelPricing(
        model_id=ModelId.CLAUDE_SONNET_5,
        input_per_million=Decimal("2.00"),
        output_per_million=Decimal("10.00"),
        cache_creation_per_million=Decimal("2.50"),
        cache_read_per_million=Decimal("0.20"),
        cache_creation_1h_per_million=Decimal("4.00"),
    ),
    ModelId.CLAUDE_FABLE_5: ModelPricing(
        model_id=ModelId.CLAUDE_FABLE_5,
        input_per_million=Decimal("10.00"),
        output_per_million=Decimal("50.00"),
        cache_creation_per_million=Decimal("12.50"),
        cache_read_per_million=Decimal("1.00"),
        cache_creation_1h_per_million=Decimal("20.00"),
    ),
    ModelId.CLAUDE_HAIKU_4_5: ModelPricing(
        model_id=ModelId.CLAUDE_HAIKU_4_5,
        input_per_million=Decimal("1.00"),
        output_per_million=Decimal("5.00"),
        cache_creation_per_million=Decimal("1.25"),
        cache_read_per_million=Decimal("0.10"),
        cache_creation_1h_per_million=Decimal("2.00"),
    ),
    # The model a ChatGPT-account codex login actually runs. Distinct from the
    # legacy GPT_5_6 entry below, which codex rejects under that auth mode.
    ModelId.GPT_5_6_SOL: ModelPricing(
        model_id=ModelId.GPT_5_6_SOL,
        input_per_million=_GPT_5_6_CODEX_INPUT_PER_MILLION,
        output_per_million=_GPT_5_6_CODEX_OUTPUT_PER_MILLION,
        cache_creation_per_million=_GPT_5_6_CODEX_CACHE_WRITE_PER_MILLION,
        cache_read_per_million=_GPT_5_6_CODEX_CACHED_INPUT_PER_MILLION,
        cache_creation_1h_per_million=_GPT_5_6_CODEX_CACHE_WRITE_PER_MILLION,
    ),
    # Short-context rates, same source and caveats as Sol above.
    ModelId.GPT_5_6_TERRA: ModelPricing(
        model_id=ModelId.GPT_5_6_TERRA,
        input_per_million=Decimal("2.00"),
        output_per_million=Decimal("12.00"),
        cache_creation_per_million=Decimal("2.50"),
        cache_read_per_million=Decimal("0.20"),
        cache_creation_1h_per_million=Decimal("2.50"),
    ),
    ModelId.GPT_5_6_LUNA: ModelPricing(
        model_id=ModelId.GPT_5_6_LUNA,
        input_per_million=Decimal("0.20"),
        output_per_million=Decimal("1.20"),
        cache_creation_per_million=Decimal("0.25"),
        cache_read_per_million=Decimal("0.02"),
        cache_creation_1h_per_million=Decimal("0.25"),
    ),
    # --- Previous generation (kept: historical sessions reference these) ---
    ModelId.CLAUDE_OPUS_4_5: ModelPricing(
        model_id=ModelId.CLAUDE_OPUS_4_5,
        input_per_million=Decimal("5.00"),
        output_per_million=Decimal("25.00"),
        cache_creation_per_million=Decimal("6.25"),
        cache_read_per_million=Decimal("0.50"),
        cache_creation_1h_per_million=Decimal("10.00"),
    ),
    ModelId.CLAUDE_SONNET_4_5: ModelPricing(
        model_id=ModelId.CLAUDE_SONNET_4_5,
        input_per_million=Decimal("3.00"),
        output_per_million=Decimal("15.00"),
        cache_creation_per_million=Decimal("3.75"),
        cache_read_per_million=Decimal("0.30"),
        cache_creation_1h_per_million=Decimal("6.00"),
    ),
    # --- OpenAI Codex family (legacy) ---
    ModelId.GPT_5_6: ModelPricing(
        model_id=ModelId.GPT_5_6,
        input_per_million=_GPT_5_6_CODEX_INPUT_PER_MILLION,
        output_per_million=_GPT_5_6_CODEX_OUTPUT_PER_MILLION,
        cache_creation_per_million=_GPT_5_6_CODEX_CACHE_WRITE_PER_MILLION,
        cache_read_per_million=_GPT_5_6_CODEX_CACHED_INPUT_PER_MILLION,
        cache_creation_1h_per_million=_GPT_5_6_CODEX_CACHE_WRITE_PER_MILLION,
    ),
    # --- Claude 4.x family ---
    ModelId.CLAUDE_OPUS_4: ModelPricing(
        model_id=ModelId.CLAUDE_OPUS_4,
        input_per_million=Decimal("15.00"),
        output_per_million=Decimal("75.00"),
        cache_creation_per_million=Decimal("18.75"),
        cache_read_per_million=Decimal("1.50"),
        cache_creation_1h_per_million=Decimal("30.00"),
    ),
    ModelId.CLAUDE_SONNET_4: ModelPricing(
        model_id=ModelId.CLAUDE_SONNET_4,
        input_per_million=Decimal("3.00"),
        output_per_million=Decimal("15.00"),
        cache_creation_per_million=Decimal("3.75"),
        cache_read_per_million=Decimal("0.30"),
        cache_creation_1h_per_million=Decimal("6.00"),
    ),
    # --- Claude 3.5 family ---
    ModelId.CLAUDE_SONNET_3_5: ModelPricing(
        model_id=ModelId.CLAUDE_SONNET_3_5,
        input_per_million=Decimal("3.00"),
        output_per_million=Decimal("15.00"),
        cache_creation_per_million=Decimal("3.75"),
        cache_read_per_million=Decimal("0.30"),
        cache_creation_1h_per_million=Decimal("6.00"),
    ),
    ModelId.CLAUDE_HAIKU_3_5: ModelPricing(
        model_id=ModelId.CLAUDE_HAIKU_3_5,
        # Haiku 3.5 is $0.80/$4.00, NOT Haiku 4.5's $1.00/$5.00. The old row
        # carried 4.5's rates under 3.5's id (25% over) - found by cross-model
        # review of #816.
        input_per_million=Decimal("0.80"),
        output_per_million=Decimal("4.00"),
        cache_creation_per_million=Decimal("1.00"),
        cache_read_per_million=Decimal("0.08"),
        cache_creation_1h_per_million=Decimal("1.60"),
    ),
    # --- Claude 3 family (legacy) ---
    ModelId.CLAUDE_OPUS_3: ModelPricing(
        model_id=ModelId.CLAUDE_OPUS_3,
        input_per_million=Decimal("15.00"),
        output_per_million=Decimal("75.00"),
        cache_creation_per_million=Decimal("18.75"),
        cache_read_per_million=Decimal("1.50"),
        cache_creation_1h_per_million=Decimal("30.00"),
    ),
    ModelId.CLAUDE_HAIKU_3: ModelPricing(
        model_id=ModelId.CLAUDE_HAIKU_3,
        input_per_million=Decimal("0.25"),
        output_per_million=Decimal("1.25"),
        cache_creation_per_million=Decimal("0.30"),
        cache_read_per_million=Decimal("0.03"),
        cache_creation_1h_per_million=Decimal("0.50"),
    ),
}

# Models whose rates are not yet confirmed against the vendor's published
# pricing. A cost computed from these is real arithmetic on an unverified
# rate, so it is reported with PricingStatus.PLACEHOLDER rather than PRICED
# and must not be presented with the same confidence as a verified figure.
PLACEHOLDER_PRICED_MODELS: frozenset[ModelId] = frozenset()

# CLI alias → canonical model ID.
# The workflow YAML and AgentConfiguration use short names like
# ``sonnet``/``opus``/``haiku``; resolve them so pricing lookups don't
# silently fall back to the default.
#
# NOTE: no "codex" -> "gpt-5.6" alias. "codex" is a provider name
# (AgentProvider.CODEX), not a model id, and an earlier fix briefly used it
# as both at once - synthesizing "codex" as the model for a codex phase
# with no explicit `model:`. That collapsed "provider" and "model unknown"
# into the same string, which then silently priced unspecified-model codex
# phases as GPT-5.6 (issue #788 follow-up). A truly unknown model must
# resolve to no pricing, not a guessed one - see
# syn_shared.agents.DEFAULT_CLAUDE_MODEL.
#
# ADR-067 phase 0: these aliases pointed at superseded models (opus -> Opus 4,
# sonnet -> Sonnet 4, haiku -> Haiku 3.5) while the CLI resolved them to the
# current generation. Costs happened to survive because the CLI reports its
# own total, but every session was ATTRIBUTED to a model two generations old,
# and any fallback pricing used the wrong rate. Aliases must track whatever
# the harness currently resolves them to; when a new generation ships, this
# map moves with it.
MODEL_ALIASES: dict[str, ModelId] = {
    "gpt-codex": ModelId.GPT_5_6,
    # The platform's codex aliases: what a codex phase STORES, so the
    # requested-model pricing path (CodexStreamProcessor._estimate_cost) sees
    # `gpt-sol`, not the slug `codex exec --model` was given.
    **CODEX_MODEL_ALIAS_TARGETS,
    # Claude aliases: the same map definition surfaces show (single source).
    **CLAUDE_MODEL_ALIAS_TARGETS,
    # agy reports the model it ran with its effort attached.
    **ANTIGRAVITY_MODEL_SLUGS,
    # Undated family names the CLI also accepts. Only ids that DIFFER from a
    # ModelId value need an entry: canonical_model_id() already falls back to
    # ModelId(value), so the Claude 5 ids (which are undated) resolve on their
    # own. Listing them here would also trip the bare-model-literal poka-yoke.
    "claude-haiku-4-5": ModelId.CLAUDE_HAIKU_4_5,
    "claude-opus-4-5": ModelId.CLAUDE_OPUS_4_5,
    "claude-sonnet-4-5": ModelId.CLAUDE_SONNET_4_5,
    "claude-sonnet-4": ModelId.CLAUDE_SONNET_4,
    "claude-opus-4": ModelId.CLAUDE_OPUS_4,
}


def canonical_model_id(model_id: str) -> ModelId | None:
    """Map an alias or raw identifier onto a known ``ModelId``, else ``None``.

    Returning ``None`` rather than echoing the input keeps "unknown model"
    a distinct, typed outcome instead of a plausible-looking string that
    later reads as a real id (issue #788).
    """
    aliased = MODEL_ALIASES.get(model_id)
    if aliased is not None:
        return aliased
    try:
        return ModelId(model_id)
    except ValueError:
        return None


def resolve_model_pricing(model_id: str) -> ModelPricing | None:
    """Resolve pricing for a known model. Returns ``None`` when unknown.

    Exact resolution only: an alias, or an id present in the table. There is
    deliberately NO prefix matching.

    A prefix heuristic used to live here, mapping any id that started with a
    known family and ended in 8 digits onto that family's current rate - so a
    future snapshot like ``claude-sonnet-4-20991231`` silently priced at
    today's Sonnet 4 rate, with no signal that the price was inferred rather
    than looked up. Vendors reprice across snapshots (Opus 4 at $15/$75 versus
    Opus 4.5 at $5/$25), so guessing by family name is guessing at money
    (ADR-067 D4).
    """
    canonical = canonical_model_id(model_id)
    if canonical is not None:
        return MODEL_PRICING_TABLE[canonical]
    return None


def price_tokens(
    model: str | None,
    input_tokens: int,
    output_tokens: int,
    cache_creation: int = 0,
    cache_read: int = 0,
    *,
    cache_creation_1h: int = 0,
    context: str = "",
) -> PricedAmount:
    """Price token usage, or say why it could not be priced.

    This is the only cost entry point production code should use. It never
    substitutes a model and never returns a bare zero: an unknown or missing
    model yields an unpriced ``PricedAmount`` and a WARNING naming the model,
    so unpriced runs are greppable rather than silently rendered as ``$0.00``.

    Args:
        model: Recorded model id or alias. ``None`` when the harness reported
            no model (codex does not report one on the wire).
        cache_creation: 5-minute cache writes.
        cache_creation_1h: 1-hour cache writes, priced at their own rate.
        context: Optional identifier (session id, execution id) for the log
            line, so an unpriced run can be traced back to its source.
    """
    if not (input_tokens or output_tokens or cache_creation or cache_read or cache_creation_1h):
        # Zero tokens cost zero at every rate, so no rate is needed to answer.
        # Resolving the model first made a no-token observation with no model
        # report as UNPRICED - claiming we cannot say what it cost, when we can
        # say exactly. That erodes the very distinction this module exists to
        # protect: "the cost is zero" must not collapse into "the cost is
        # unknown" (issue #890).
        return PricedAmount(cost=Decimal("0"), status=PricingStatus.PRICED, model=model or None)

    if not model:
        logger.warning(
            "unpriced token usage: no model recorded (in=%d out=%d cache_creation=%d cache_creation_1h=%d cache_read=%d) %s",
            input_tokens,
            output_tokens,
            cache_creation,
            cache_creation_1h,
            cache_read,
            context,
        )
        return PricedAmount.unpriced(PricingStatus.UNPRICED_UNKNOWN_MODEL)

    pricing = resolve_model_pricing(model)
    if pricing is None:
        logger.warning(
            "unpriced token usage: no rate for model %r (in=%d out=%d cache_creation=%d cache_creation_1h=%d cache_read=%d) %s",
            model,
            input_tokens,
            output_tokens,
            cache_creation,
            cache_creation_1h,
            cache_read,
            context,
        )
        return PricedAmount.unpriced(PricingStatus.UNPRICED_NO_RATE, model=model)

    cost = pricing.calculate_cost(
        input_tokens,
        output_tokens,
        cache_creation,
        cache_read,
        cache_creation_1h=cache_creation_1h,
    )
    status = (
        PricingStatus.PLACEHOLDER
        if pricing.model_id in PLACEHOLDER_PRICED_MODELS
        else PricingStatus.PRICED
    )
    return PricedAmount(cost=cost, status=status, model=str(pricing.model_id))


def require_model_pricing(model_id: str) -> ModelPricing:
    """Resolve pricing or raise. Use when a caller cannot proceed unpriced.

    Replaces the former ``get_model_pricing``, which fell back to Sonnet 4 for
    any unknown model - including the empty string - and so priced unknown
    models confidently and wrongly (ADR-067 D4).
    """
    pricing = resolve_model_pricing(model_id)
    if pricing is None:
        msg = (
            f"No pricing for model {model_id!r}. Add it to MODEL_PRICING_TABLE "
            f"rather than pricing it as a different model."
        )
        raise UnknownModelPricingError(msg)
    return pricing


def calculate_cost(
    input_tokens: int,
    output_tokens: int,
    model: str,
    cache_creation: int = 0,
    cache_read: int = 0,
    *,
    cache_creation_1h: int = 0,
) -> Decimal:
    """Calculate cost for token usage, raising when the model has no rate.

    ``model`` is REQUIRED. It previously defaulted to Sonnet 4, which meant a
    caller that forgot to pass one silently billed at Sonnet rates; the same
    default made unknown models resolve to a confident, wrong number
    (ADR-067 D4).

    Prefer :func:`price_tokens` in production paths - it reports "unpriced"
    instead of raising, which is usually what an observability pipeline wants.
    Use this when a caller genuinely cannot proceed without a rate.

    Raises:
        UnknownModelPricingError: If no rate exists for ``model``.
    """
    pricing = require_model_pricing(model)
    return pricing.calculate_cost(
        input_tokens,
        output_tokens,
        cache_creation,
        cache_read,
        cache_creation_1h=cache_creation_1h,
    )


# ---------------------------------------------------------------------------
# Vendor-reported cost canonicalisation
# ---------------------------------------------------------------------------

VENDOR_COST_QUANTUM = Decimal("1E-10")
"""The precision every harness-reported cost is held to: 1e-10 USD.

Why this number, from both sides:

- It is far BELOW any real price. The cheapest rate in ``MODEL_PRICING_TABLE``
  is $0.02 per million tokens, i.e. 2e-8 USD for one token, so a single token
  of the cheapest kind is still 200 quanta. No real charge is rounded away.
- It is far ABOVE double-precision noise. The Claude CLI reports cost as a JS
  double, so ``0.3056678`` arrives as ``0.30566780000000005``: the noise sits in
  the 17th significant digit. A double carries ~15.9 significant decimal
  digits, so for any cost below $100,000 the representation error is under
  ~1.5e-11, less than the 5e-11 half-quantum, and rounding lands exactly on the
  value the vendor meant.

Summed values stay clean too: a sum of already-quantized Decimals is exact, and
a SQL ``SUM`` over the raw text of N noisy rows carries at most N times the
per-row noise, still orders of magnitude below the half-quantum.
"""


@overload
def canonical_cost_usd(raw: Decimal | float | int | str) -> Decimal: ...
@overload
def canonical_cost_usd(raw: None) -> None: ...
def canonical_cost_usd(raw: Decimal | float | int | str | None) -> Decimal | None:
    """Convert a harness-reported cost into a canonical Decimal, or pass ``None`` on.

    THE ONE PLACE a vendor/SDK cost (``total_cost_usd`` from a harness, however it
    reaches us: a parsed JSON float, a Postgres ``numeric`` read of the stored
    JSON text, or a SUM of those) becomes a Decimal. It quantizes to
    ``VENDOR_COST_QUANTUM`` so double noise (``0.30566780000000005``) never
    reaches an API response, then strips trailing zeros WITHOUT exponent
    notation: ``Decimal.normalize()`` alone turns ``100`` into ``1E+2``, which
    pydantic would serialize verbatim. The one exception is a non-zero value
    under 1e-6 (at most a few quanta): Python's ``Decimal.__str__`` always
    renders those in scientific form (``1E-10``) whatever the exponent, so no
    Decimal value can avoid it and JSON clients must accept that form. No real
    phase, session or execution cost is that small.

    ``None`` means the harness reported no cost and stays ``None``; it is not
    zero (see ``PricedAmount``).

    Also the form every reported cost TOTAL is put in. A Python ``Decimal`` sum
    keeps its operands' exponent (``0.3056678 + 0.1324232`` is ``0.4380910``),
    and quantizing a table-priced cost is lossless: every rate has at most two
    decimals per million tokens, so a whole number of tokens costs at most 8
    decimal places, well inside the 10 kept here.

    Raises:
        ValueError: the value is NaN or infinite, which no real cost can be.
    """
    if raw is None:
        return None
    # str() of a float is its shortest round-trip repr, the digits the JSON
    # carried; Decimal(float) would instead expand the binary value exactly.
    value = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    if not value.is_finite():
        msg = f"vendor cost must be finite, got {raw!r}"
        raise ValueError(msg)
    quantized = value.quantize(VENDOR_COST_QUANTUM, rounding=ROUND_HALF_EVEN)
    if quantized.is_zero():
        return Decimal("0")
    normalized = quantized.normalize()
    exponent = normalized.as_tuple().exponent
    if isinstance(exponent, int) and exponent > 0:
        return normalized.quantize(Decimal("1"))
    return normalized


def parse_vendor_cost(raw: object) -> Decimal | None:
    """``canonical_cost_usd`` for a value read from an untyped row or payload.

    For the boundary where the cost arrives as ``object`` (an asyncpg record
    column, a JSON payload value). Rejects anything that is not a number
    rather than guessing, so a malformed payload fails loudly instead of
    becoming a plausible price.

    Raises:
        TypeError: ``raw`` is not ``None``, a Decimal, an int, a float or a str.
        ValueError: see ``canonical_cost_usd``.
    """
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, Decimal | float | int | str):
        msg = f"vendor cost must be numeric, got {type(raw).__name__}"
        raise TypeError(msg)
    return canonical_cost_usd(raw)


def cost_json_number(cost: Decimal | float) -> float:
    """A cost in the form an observation payload stores it: a clean JSON number.

    Observation payloads are JSON, so a cost leaves this process as a float. It
    is canonicalised first, and that is what makes the float lossless: a
    canonical cost has at most 15 significant digits for any value under
    $100,000 (10 decimals, 5 integer digits), and a double round-trips every
    decimal of up to 15 significant digits, so ``repr`` (what ``json.dumps``
    writes) prints exactly the canonical digits. A harness double such as
    ``0.30566780000000005`` is therefore stored as ``0.3056678`` and every
    later ``::numeric`` read of the row starts clean.
    """
    return float(canonical_cost_usd(cost))


# ---------------------------------------------------------------------------
# Cache rate multipliers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CacheRateMultipliers:
    """How cache reads and writes are billed relative to fresh input, per scope.

    Each field is ``None`` when no single multiplier describes the scope: no
    models, a model with no rate, a zero input rate, or models that disagree.
    """

    cache_read: Decimal | None
    cache_write: Decimal | None


def _uniform(values: list[Decimal | None]) -> Decimal | None:
    """The one shared value, or ``None`` when absent, unknown or mixed."""
    if not values or any(v is None for v in values):
        return None
    distinct = set(values)
    return distinct.pop() if len(distinct) == 1 else None


def cache_rate_multipliers(models: Iterable[str]) -> CacheRateMultipliers:
    """Cache read and write rates as multiples of the input rate, across ``models``.

    ``cache_read_per_million / input_per_million`` (and the same for cache
    creation) for every model. A multiplier is returned only when every model
    resolves to a rate and they all agree: Opus 5.5 reads cache at 0.05x while
    GPT-6-Sol reads at 0.1x, so a scope that ran both has no single read rate
    and saying "0.1x" would be wrong for part of it.
    """
    reads: list[Decimal | None] = []
    writes: list[Decimal | None] = []
    for model in set(models):
        pricing = resolve_model_pricing(model)
        if pricing is None or pricing.input_per_million <= 0:
            reads.append(None)
            writes.append(None)
            continue
        reads.append(pricing.cache_read_per_million / pricing.input_per_million)
        writes.append(pricing.cache_creation_per_million / pricing.input_per_million)
    return CacheRateMultipliers(cache_read=_uniform(reads), cache_write=_uniform(writes))


__all__ = [
    "MODEL_ALIASES",
    "MODEL_PRICING_TABLE",
    "PLACEHOLDER_PRICED_MODELS",
    "VENDOR_COST_QUANTUM",
    "CacheRateMultipliers",
    "CacheWrites",
    "CostSplitBasis",
    "ModelPricing",
    "PricedAmount",
    "PricingStatus",
    "TokenTypeCost",
    "UnknownModelPricingError",
    "cache_rate_multipliers",
    "calculate_cost",
    "canonical_cost_usd",
    "cost_json_number",
    "parse_vendor_cost",
    "price_tokens",
    "require_model_pricing",
    "resolve_model_pricing",
]
