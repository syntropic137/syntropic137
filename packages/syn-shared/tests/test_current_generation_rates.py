"""Pin the Opus 5.5, Sonnet 5.5, GPT-6-Sol, GPT-6.1-Sol and GPT-6-Luna rates field by field.

Opus 5.5 and GPT-6-Sol were read 2026-09-24, GPT-6.1-Sol on 2026-10-06,
Sonnet 5.5 and GPT-6-Luna on 2026-10-07. The models in
``READ_2026_12_28`` were read on that day.

Same discipline as ``test_openai_published_rates``: the numbers are
transcribed from the vendor pages and asserted literally, so a diff here is
read against the page rather than reasoned about from the code.

Opus 5.5 is the case the old table header got wrong by construction. The
header said "cache read 0.10x of input" for every Claude row; Opus 5.5 reads
at $0.20 on a $4.00 input, which is 0.05x. Deriving it would have billed cache
reads at twice the published rate.

GPT-6-Sol publishes no cache-write rate. The table's codex convention (1.25x
input) supplies one, and the test says so rather than presenting it as
published.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from syn_shared.agents import (
    CODEX_MODEL_ALIAS_TARGETS,
    CodexModelAlias,
    ModelAlias,
    ModelId,
    resolve_codex_model_alias,
)
from syn_shared.pricing import price_tokens, resolve_model_pricing

#: (input, 5-min cache write, cache read, output) in USD per million tokens.
OPUS_5_5_PUBLISHED = ("4.00", "5.00", "0.20", "20.00")

#: Same shape. Cache read is $0.10 per the what's-new page, anthropic.com and
#: the pricing page's prose; that page's table says $0.20 (see the row comment).
SONNET_5_5_PUBLISHED = ("2.00", "2.50", "0.10", "10.00")

#: (input, cached input, output) in USD per million tokens, short context,
#: Standard tier. Cache write is not published.
GPT_6_SOL_PUBLISHED = ("2.00", "0.20", "10.00")
GPT_6_SOL_CACHE_WRITE_BY_CONVENTION = "2.50"

#: (input, cached input, cache write, output) in USD per million tokens, short
#: context (<=272K input), Standard tier. Read 2026-10-06 from
#: https://developers.openai.com/api/docs/pricing and
#: https://developers.openai.com/api/docs/models/gpt-6.1-sol ; unlike
#: gpt-6-sol, the cache-write rate IS published.
GPT_6_1_SOL_PUBLISHED = ("2.00", "0.10", "2.50", "10.00")

#: Same shape and tier. Read 2026-10-07 from
#: https://developers.openai.com/api/docs/pricing and
#: https://developers.openai.com/api/docs/models/gpt-6-luna .
GPT_6_LUNA_PUBLISHED = ("0.10", "0.01", "0.125", "0.50")


#: (input, 5-min cache write, 1-hour cache write, cache read, output), from
#: https://platform.claude.com/docs/en/about-claude/pricing and
#: https://developers.openai.com/api/docs/pricing (short context, Standard).
#: OpenAI has no 1-hour write; its rows repeat the 30-minute rate.
READ_2026_12_28 = {
    ModelId.CLAUDE_FABLE_5_2: ("8.00", "10.00", "16.00", "0.20", "40.00"),
    ModelId.CLAUDE_OPUS_5_6: ("4.00", "5.00", "8.00", "0.20", "20.00"),
    ModelId.CLAUDE_SONNET_5_6: ("2.00", "2.50", "4.00", "0.10", "10.00"),
    ModelId.CLAUDE_HAIKU_5_5: ("0.10", "0.125", "0.20", "0.01", "0.50"),
    ModelId.GPT_6_3_ASTRA: ("8.00", "10.00", "10.00", "0.40", "40.00"),
    ModelId.GPT_6_2_SOL: ("2.00", "2.50", "2.50", "0.10", "10.00"),
    # https://aistudio.google.com/docs/pricing ; it has no cache-write price.
    ModelId.GEMINI_4_NEON: ("3.00", "3.00", "3.00", "0.15", "15.00"),
}


@pytest.mark.unit
@pytest.mark.parametrize("model", READ_2026_12_28)
def test_rates_match_the_vendor_page(model: ModelId) -> None:
    pricing = resolve_model_pricing(model)
    assert pricing is not None
    assert (
        pricing.input_per_million,
        pricing.cache_creation_per_million,
        pricing.cache_creation_1h_per_million,
        pricing.cache_read_per_million,
        pricing.output_per_million,
    ) == tuple(Decimal(rate) for rate in READ_2026_12_28[model])


@pytest.mark.unit
class TestOpus55:
    def test_every_field_matches_the_vendor_page(self) -> None:
        pricing = resolve_model_pricing(ModelId.CLAUDE_OPUS_5_5)
        assert pricing is not None
        expected_input, expected_write, expected_read, expected_output = OPUS_5_5_PUBLISHED
        assert pricing.input_per_million == Decimal(expected_input)
        assert pricing.cache_creation_per_million == Decimal(expected_write)
        assert pricing.cache_read_per_million == Decimal(expected_read)
        assert pricing.output_per_million == Decimal(expected_output)

    def test_cache_read_is_not_the_blanket_tenth_of_input(self) -> None:
        """Guard the specific wrong derivation the old header invited."""
        pricing = resolve_model_pricing(ModelId.CLAUDE_OPUS_5_5)
        assert pricing is not None
        assert pricing.cache_read_per_million != pricing.input_per_million * Decimal("0.10")

    def test_opus_alias_prices_as_opus_5_5(self) -> None:
        pricing = resolve_model_pricing(ModelAlias.OPUS)
        assert pricing is not None
        assert pricing.model_id is ModelId.CLAUDE_OPUS_5_5

    def test_the_id_the_cli_reports_prices_directly(self) -> None:
        """claude-code 2.1.281 reports exactly ``claude-opus-5-5`` (probed)."""
        priced = price_tokens("claude-opus-5-5", 1_000_000, 1_000_000, 1_000_000, 1_000_000)
        assert priced.model == ModelId.CLAUDE_OPUS_5_5
        assert priced.cost == Decimal("4.00") + Decimal("20.00") + Decimal("5.00") + Decimal("0.20")


@pytest.mark.unit
class TestSonnet55:
    def test_every_field_matches_the_vendor_page(self) -> None:
        pricing = resolve_model_pricing(ModelId.CLAUDE_SONNET_5_5)
        assert pricing is not None
        expected_input, expected_write, expected_read, expected_output = SONNET_5_5_PUBLISHED
        assert pricing.input_per_million == Decimal(expected_input)
        assert pricing.cache_creation_per_million == Decimal(expected_write)
        assert pricing.cache_read_per_million == Decimal(expected_read)
        assert pricing.output_per_million == Decimal(expected_output)

    def test_a_known_token_mix_against_opus_5_5(self) -> None:
        """2M in / 500k out / 1M cache write / 10M cache read, priced by the
        id the CLI reports. Sonnet: 4.00 + 5.00 + 2.50 + 1.00; Opus: 8.00 +
        10.00 + 5.00 + 2.00. Cache reads dominate an agent session, so a
        cache-read price copied from Sonnet 5 ($0.20) shows up here as 13.50."""
        mix = (2_000_000, 500_000, 1_000_000, 10_000_000)
        sonnet = price_tokens("claude-sonnet-5-5", *mix)
        opus = price_tokens("claude-opus-5-5", *mix)
        assert sonnet.model == ModelId.CLAUDE_SONNET_5_5
        assert sonnet.cost == Decimal("12.50")
        assert opus.cost == Decimal("25.00")

    def test_sonnet_alias_prices_as_sonnet_5_5(self) -> None:
        pricing = resolve_model_pricing(ModelAlias.SONNET)
        assert pricing is not None
        assert pricing.model_id is ModelId.CLAUDE_SONNET_5_5

    def test_sonnet_5_is_still_priced_as_itself(self) -> None:
        """Runs observed on Sonnet 5 (every run on the 2.1.281 CLI) keep their
        own $0.20 cache read; retargeting the alias must not reprice them."""
        pricing = resolve_model_pricing(ModelId.CLAUDE_SONNET_5)
        assert pricing is not None
        assert pricing.model_id is ModelId.CLAUDE_SONNET_5
        assert pricing.cache_read_per_million == Decimal("0.20")


@pytest.mark.unit
class TestGpt6Sol:
    def test_every_published_field_matches(self) -> None:
        pricing = resolve_model_pricing(ModelId.GPT_6_SOL)
        assert pricing is not None
        expected_input, expected_cached, expected_output = GPT_6_SOL_PUBLISHED
        assert pricing.input_per_million == Decimal(expected_input)
        assert pricing.cache_read_per_million == Decimal(expected_cached)
        assert pricing.output_per_million == Decimal(expected_output)

    def test_cache_write_follows_the_codex_convention(self) -> None:
        pricing = resolve_model_pricing(ModelId.GPT_6_SOL)
        assert pricing is not None
        assert pricing.cache_creation_per_million == Decimal(GPT_6_SOL_CACHE_WRITE_BY_CONVENTION)
        assert pricing.cache_creation_per_million == pricing.input_per_million * Decimal("1.25")

    def test_gpt_6_sol_stays_priced_for_historical_runs(self) -> None:
        """Runs recorded before the alias moved to gpt-6.1-sol name gpt-6-sol."""
        priced = price_tokens("gpt-6-sol", 1_000_000, 1_000_000, 0, 1_000_000)
        assert priced.model == ModelId.GPT_6_SOL
        assert priced.cost == Decimal("2.00") + Decimal("10.00") + Decimal("0.20")


@pytest.mark.unit
class TestGpt61Sol:
    def test_every_published_field_matches(self) -> None:
        pricing = resolve_model_pricing(ModelId.GPT_6_1_SOL)
        assert pricing is not None
        expected_input, expected_cached, expected_write, expected_output = GPT_6_1_SOL_PUBLISHED
        assert pricing.input_per_million == Decimal(expected_input)
        assert pricing.cache_read_per_million == Decimal(expected_cached)
        assert pricing.cache_creation_per_million == Decimal(expected_write)
        assert pricing.output_per_million == Decimal(expected_output)

    def test_gpt_sol_alias_prices_as_gpt_6_1_sol(self) -> None:
        """The requested-model path sees the stored alias, not the slug."""
        alias = resolve_model_pricing(CodexModelAlias.GPT_SOL)
        concrete = resolve_model_pricing(ModelId.GPT_6_1_SOL)
        assert alias is not None
        assert alias is concrete


@pytest.mark.unit
class TestGpt6Luna:
    def test_every_published_field_matches(self) -> None:
        pricing = resolve_model_pricing(ModelId.GPT_6_LUNA)
        assert pricing is not None
        expected_input, expected_cached, expected_write, expected_output = GPT_6_LUNA_PUBLISHED
        assert pricing.input_per_million == Decimal(expected_input)
        assert pricing.cache_read_per_million == Decimal(expected_cached)
        assert pricing.cache_creation_per_million == Decimal(expected_write)
        assert pricing.output_per_million == Decimal(expected_output)

    def test_the_slug_codex_runs_prices_directly(self) -> None:
        """The eval variant passes ``--model gpt-6-luna`` verbatim, so the
        observed and the requested model are both this string. 1M of each:
        0.10 + 0.50 + 0.125 + 0.01."""
        priced = price_tokens("gpt-6-luna", 1_000_000, 1_000_000, 1_000_000, 1_000_000)
        assert priced.model == ModelId.GPT_6_LUNA
        assert priced.cost == Decimal("0.735")

    def test_it_is_a_codex_model_and_no_alias_targets_it(self) -> None:
        """Added for an eval variant only: no default may move to it."""
        from syn_shared.agents import CODEX_MODEL_IDS, AgentProvider, model_is_for_provider

        assert ModelId.GPT_6_LUNA in CODEX_MODEL_IDS
        assert model_is_for_provider(ModelId.GPT_6_LUNA, AgentProvider.CODEX) is True
        assert model_is_for_provider(ModelId.GPT_6_LUNA, AgentProvider.CLAUDE) is False
        assert ModelId.GPT_6_LUNA not in CODEX_MODEL_ALIAS_TARGETS.values()


@pytest.mark.unit
class TestCodexAliasTranslation:
    def test_every_codex_alias_has_a_target(self) -> None:
        assert set(CODEX_MODEL_ALIAS_TARGETS) == set(CodexModelAlias)

    def test_every_codex_alias_target_is_priced(self) -> None:
        for alias, target in CODEX_MODEL_ALIAS_TARGETS.items():
            assert resolve_model_pricing(target) is not None, alias

    def test_gpt_sol_translates_to_gpt_6_1_sol(self) -> None:
        assert resolve_codex_model_alias(CodexModelAlias.GPT_SOL) == ModelId.GPT_6_1_SOL

    def test_a_concrete_slug_passes_through(self) -> None:
        assert resolve_codex_model_alias(ModelId.GPT_5_6_SOL) == ModelId.GPT_5_6_SOL

    def test_codex_aliases_are_not_claude_aliases(self) -> None:
        """A codex phase drops every ModelAlias, so overlap would drop gpt-sol."""
        assert not ({str(a) for a in CodexModelAlias} & {str(a) for a in ModelAlias})


@pytest.mark.unit
class TestModelFamilies:
    def test_the_families_partition_model_id(self) -> None:
        """A new ModelId must declare which harness runs it."""
        from syn_shared.agents import (
            ANTIGRAVITY_MODEL_IDS,
            CLAUDE_MODEL_IDS,
            CODEX_MODEL_IDS,
        )

        families = (CLAUDE_MODEL_IDS, CODEX_MODEL_IDS, ANTIGRAVITY_MODEL_IDS)
        assert sorted(m for family in families for m in family) == sorted(ModelId)

    @pytest.mark.parametrize("model", ["gemini-4-neon", "gemini-4-neon-high"])
    def test_neither_claude_nor_codex_runs_gemini(self, model: str) -> None:
        """Otherwise a claude phase would launch ``claude --model gemini-...``."""
        from syn_shared.agents import AgentProvider, model_is_for_provider

        for provider in (AgentProvider.CLAUDE, AgentProvider.CODEX, None):
            assert model_is_for_provider(model, provider) is False
        priced = price_tokens(model, 1_000_000, 1_000_000, 0, 1_000_000)
        assert (priced.model, priced.cost) == (ModelId.GEMINI_4_NEON, Decimal("18.15"))

    def test_unknown_strings_are_not_judged(self) -> None:
        from syn_shared.agents import AgentProvider, model_is_for_provider

        assert model_is_for_provider("gpt-future-slug", AgentProvider.CLAUDE) is None
        assert model_is_for_provider(ModelId.GPT_6_SOL, AgentProvider.CLAUDE) is False
        assert model_is_for_provider(ModelId.GPT_6_SOL, AgentProvider.CODEX) is True
