import pytest

from gpu_index.index import daily_values, estimate_cost, history, pct_change, snapshot
from gpu_index.models import Observation
from tests.conftest import make_obs


def test_provider_with_many_regions_does_not_outvote_others() -> None:
    # One hyperscaler with 50 regional rows at $12, two neoclouds at $2 and $3.
    rows = [
        make_obs(
            source="az",
            provider="Azure",
            segment="hyperscaler",
            region=f"r{i}",
            usd_per_gpu_hour=12.0,
        )
        for i in range(50)
    ]
    rows += [
        make_obs(provider="Neo A", usd_per_gpu_hour=2.0),
        make_obs(provider="Neo B", usd_per_gpu_hour=3.0),
    ]
    values = daily_values(rows)["H100"]
    assert values["index"] == (3.0, 3)  # median of [12, 2, 3], one vote per provider
    assert values["hyperscaler"] == (12.0, 1)
    assert values["neocloud"] == (2.5, 2)


def test_spot_is_tracked_separately_from_on_demand() -> None:
    rows = [
        make_obs(provider="Azure", segment="hyperscaler", usd_per_gpu_hour=12.0),
        make_obs(
            provider="Azure", segment="hyperscaler", pricing="spot", sku="s", usd_per_gpu_hour=3.0
        ),
    ]
    values = daily_values(rows)["H100"]
    assert values["index"] == (12.0, 1)
    assert values["spot"] == (3.0, 1)


def test_pct_change_uses_last_value_on_or_before_the_window() -> None:
    dates = ["2026-09-01", "2026-09-05", "2026-09-08", "2026-09-12"]
    assert pct_change(dates, [2.0, 2.5, None, 3.0], 7) == pytest.approx(0.2)  # vs 09-05
    assert pct_change(dates, [2.0, 2.5, None, 3.0], 30) is None  # not enough history
    assert pct_change(dates, [2.0, 2.5, 2.8, None], 7) is None


def _two_days() -> list[Observation]:
    return [
        make_obs(date="2026-09-01", provider="Neo", usd_per_gpu_hour=2.0),
        make_obs(date="2026-09-08", provider="Neo", usd_per_gpu_hour=2.2),
        make_obs(
            date="2026-09-08",
            provider="Hyper",
            segment="hyperscaler",
            usd_per_gpu_hour=6.6,
            geo="NA",
            region="eastus",
        ),
    ]


def test_snapshot_derives_premium_changes_and_price_performance() -> None:
    snap = snapshot(_two_days())
    assert snap["as_of"] == "2026-09-08" and snap["days_of_history"] == 2
    (h100,) = snap["gpus"]
    assert h100["series"]["neocloud"]["change_7d"] == pytest.approx(0.1)
    assert h100["hyperscaler_premium"] == pytest.approx(2.0)  # 6.6 / 2.2 - 1
    assert h100["series"]["index"]["value"] == pytest.approx(4.4)
    assert h100["usd_per_pflop_hour"] == pytest.approx(4.4 / 0.989, abs=0.005)  # cents
    assert h100["regional"] == {"NA": {"hyperscaler": 6.6}}
    assert [p["provider"] for p in h100["providers"]] == ["Neo", "Hyper"]


def test_estimate_cost_quotes_cheapest_first_and_filters_segment() -> None:
    snap = snapshot(_two_days())
    quote = estimate_cost(snap, "H100", gpu_count=512, hours=24 * 30)
    assert quote["gpu_hours"] == 512 * 720
    assert [q["provider"] for q in quote["quotes"]] == ["Neo", "Hyper"]
    assert quote["quotes"][0]["total_usd"] == pytest.approx(2.2 * 512 * 720)
    only_hyper = estimate_cost(snap, "H100", 8, 1, segment="hyperscaler")
    assert [q["provider"] for q in only_hyper["quotes"]] == ["Hyper"]
    with pytest.raises(KeyError):
        estimate_cost(snap, "B200", 1, 1)


def test_snapshot_on_real_fixtures_covers_headline_gpus(fixture_rows: list[Observation]) -> None:
    snap = snapshot(fixture_rows)
    keys = {g["key"] for g in snap["gpus"]}
    assert {"H100", "H200", "B200", "A100-80GB", "MI300X", "L40S"} <= keys
    h100 = next(g for g in snap["gpus"] if g["key"] == "H100")
    assert h100["series"]["index"]["n_providers"] >= 5
    assert h100["hyperscaler_premium"] > 0


def test_outage_carries_forward_instead_of_moving_the_index() -> None:
    day1 = [
        make_obs(date="2026-09-01", provider="Hyper", segment="hyperscaler", usd_per_gpu_hour=9.0),
        make_obs(date="2026-09-01", provider="Neo", usd_per_gpu_hour=2.0),
        make_obs(date="2026-09-01", provider="Market", segment="marketplace", usd_per_gpu_hour=1.0),
    ]
    # Day 2: "Hyper" is missing entirely (source outage) -> carried forward, flagged.
    day2 = [
        make_obs(date="2026-09-02", provider="Neo", usd_per_gpu_hour=2.0),
        make_obs(date="2026-09-02", provider="Market", segment="marketplace", usd_per_gpu_hour=1.0),
    ]
    snap = snapshot(day1 + day2)
    assert snap["carried_forward"] == ["Hyper"]
    assert snap["gpus"][0]["series"]["index"]["value"] == 2.0  # not 1.5
    # After CARRY_FORWARD_DAYS without data the provider drops out.
    later = [
        make_obs(date="2026-09-06", provider="Neo", usd_per_gpu_hour=2.0),
        make_obs(date="2026-09-06", provider="Market", segment="marketplace", usd_per_gpu_hour=1.0),
    ]
    assert snapshot(day1 + day2 + later)["carried_forward"] == []


def test_delisting_one_gpu_is_not_treated_as_an_outage() -> None:
    rows = [
        make_obs(date="2026-09-01", provider="Neo", gpu_model="B200", usd_per_gpu_hour=6.0),
        make_obs(date="2026-09-01", provider="Neo", usd_per_gpu_hour=2.0),
        make_obs(date="2026-09-02", provider="Neo", usd_per_gpu_hour=2.0),  # B200 gone
    ]
    snap = snapshot(rows)
    assert snap["carried_forward"] == []
    assert [g["key"] for g in snap["gpus"]] == ["H100"]


def test_gpu_with_only_spot_prices_is_skipped_not_crashed() -> None:
    rows = [
        make_obs(provider="Neo", usd_per_gpu_hour=2.0),
        make_obs(provider="Azure", gpu_model="H200", pricing="spot", usd_per_gpu_hour=3.0),
    ]
    assert [g["key"] for g in snapshot(rows)["gpus"]] == ["H100"]


def test_percentages_round_half_up_to_whole_percent() -> None:
    rows = [
        make_obs(provider="Neo", usd_per_gpu_hour=2.0),
        make_obs(provider="Hyper", segment="hyperscaler", usd_per_gpu_hour=2.69),  # +34.5%
    ]
    assert snapshot(rows)["gpus"][0]["hyperscaler_premium"] == 0.35


def test_new_provider_shifts_level_but_not_the_reported_change() -> None:
    week1 = [
        make_obs(date="2026-09-01", provider="Neo A", usd_per_gpu_hour=2.0),
        make_obs(date="2026-09-01", provider="Neo B", usd_per_gpu_hour=3.0),
    ]
    # A week later prices are unchanged, but an expensive provider joins.
    week2 = [
        make_obs(date="2026-09-08", provider="Neo A", usd_per_gpu_hour=2.0),
        make_obs(date="2026-09-08", provider="Neo B", usd_per_gpu_hour=3.0),
        make_obs(date="2026-09-08", provider="Neo C", usd_per_gpu_hour=9.0),
    ]
    snap = snapshot(week1 + week2)
    index = snap["gpus"][0]["series"]["index"]
    assert index["value"] == 3.0  # level moved from 2.5 to 3.0 ...
    assert index["change_7d"] == 0.0  # ... but no matched provider changed price
    assert snap["coverage_changes"] == [{"date": "2026-09-08", "added": ["Neo C"], "removed": []}]


def test_matched_change_still_reports_real_moves() -> None:
    rows = [
        make_obs(date="2026-09-01", provider="Neo A", usd_per_gpu_hour=2.0),
        make_obs(date="2026-09-08", provider="Neo A", usd_per_gpu_hour=2.2),
        make_obs(date="2026-09-08", provider="Neo B", usd_per_gpu_hour=5.0),
    ]
    assert snapshot(rows)["gpus"][0]["series"]["index"]["change_7d"] == 0.1


def test_new_region_shifts_level_but_not_the_reported_change() -> None:
    # A hyperscaler adds a pricier region; its existing regions keep their prices.
    def hyper(date: str, region: str, price: float) -> Observation:
        return make_obs(
            date=date, provider="AWS", segment="hyperscaler", region=region, usd_per_gpu_hour=price
        )

    rows = [
        hyper("2026-09-01", "us-east-1", 16.0),
        hyper("2026-09-01", "us-west-2", 18.0),
        hyper("2026-09-08", "us-east-1", 16.0),
        hyper("2026-09-08", "us-west-2", 18.0),
        hyper("2026-09-08", "eu-west-2", 27.0),
    ]
    hyperscaler = snapshot(rows)["gpus"][0]["series"]["hyperscaler"]
    assert hyperscaler["value"] == 18.0  # level moved from 17 to 18 ...
    assert hyperscaler["change_7d"] == 0.0  # ... but no matched region changed price


def test_sku_rename_in_the_same_region_still_reports_the_move() -> None:
    rows = [
        make_obs(date="2026-09-01", provider="Lambda", sku="gpu_8x_a100", usd_per_gpu_hour=2.0),
        make_obs(date="2026-09-08", provider="Lambda", sku="gpu_8x_hgx_a100", usd_per_gpu_hour=2.2),
    ]
    assert snapshot(rows)["gpus"][0]["series"]["index"]["change_7d"] == 0.1


def test_coverage_markers_are_per_gpu_and_include_regions() -> None:
    def obs(date: str, provider: str, region: str, gpu: str = "B300", **kw: str) -> Observation:
        return make_obs(
            date=date, provider=provider, gpu_model=gpu, region=region, sku=f"{gpu}-x", **kw
        )

    aws = {"segment": "hyperscaler"}
    vast = {"segment": "marketplace"}
    rows = [
        obs("2026-09-01", "AWS", "us-east-1", **aws),
        obs("2026-09-01", "Neo", "global", gpu="H100"),
        # 09-02: AWS adds a B300 region, Neo starts listing B300, Vast's listing appears.
        obs("2026-09-02", "AWS", "us-east-1", **aws),
        obs("2026-09-02", "AWS", "eu-west-2", **aws),
        obs("2026-09-02", "Neo", "global"),
        obs("2026-09-02", "Neo", "global", gpu="H100"),
        obs("2026-09-02", "Vast", "global", **vast),
    ]
    gpus = {g["key"]: g for g in snapshot(rows)["gpus"]}
    assert gpus["B300"]["coverage_changes"] == [
        {
            "date": "2026-09-02",
            "added": ["Neo"],
            "removed": [],
            "regions_added": ["AWS eu-west-2"],
            "regions_removed": [],
        }
    ]  # marketplace listings come and go with supply, so Vast isn't marked
    assert gpus["H100"]["coverage_changes"] == []  # nothing changed for H100


def _market(prices: dict[str, float | None]) -> list[Observation]:
    """Two neoclouds at $5.40 and $6.30 plus one marketplace provider, by date.

    The marketplace price decides the index whenever it falls between the neoclouds,
    as Vast.ai's H200 median did.
    """
    rows = []
    for date, price in prices.items():
        rows += [
            make_obs(date=date, provider="Neo A", usd_per_gpu_hour=5.40),
            make_obs(date=date, provider="Neo B", usd_per_gpu_hour=6.30),
        ]
        # The marketplace keeps publishing other models, so a missing H100 price is a
        # listing that dropped below the offer minimum, not a source outage.
        rows.append(make_obs(date=date, provider="Mkt", segment="marketplace", gpu_model="L40S"))
        if price is not None:
            rows.append(
                make_obs(date=date, provider="Mkt", segment="marketplace", usd_per_gpu_hour=price)
            )
    return rows


def test_one_day_marketplace_spike_does_not_move_the_index() -> None:
    rows = _market({"2026-09-01": 4.6, "2026-09-02": 4.6, "2026-09-03": 6.0, "2026-09-04": 4.6})
    assert history(rows)["series"]["H100"]["index"] == [5.4, 5.4, 5.4, 5.4]


def test_sustained_marketplace_move_reaches_the_index() -> None:
    rows = _market({"2026-09-01": 4.6, "2026-09-02": 4.6, "2026-09-03": 6.0, "2026-09-04": 6.0})
    assert history(rows)["series"]["H100"]["index"] == [5.4, 5.4, 5.4, 6.0]


def test_marketplace_listing_missing_for_a_day_is_carried_forward() -> None:
    rows = _market({"2026-09-01": 4.6, "2026-09-02": None, "2026-09-03": 4.6})
    index = history(rows)["series"]["H100"]["index"]
    assert index == [5.4, 5.4, 5.4]  # without the carry, day 2 is the 2-provider mean 5.85


def test_provider_table_keeps_the_marketplace_price_actually_listed() -> None:
    rows = _market({"2026-09-01": 4.6, "2026-09-02": 4.6, "2026-09-03": 6.0})
    gpu = snapshot(rows)["gpus"][0]
    assert {p["provider"]: p["median"] for p in gpu["providers"]}["Mkt"] == 6.0
    assert gpu["series"]["marketplace"]["value"] == 4.6  # the segment uses the smoothed input
