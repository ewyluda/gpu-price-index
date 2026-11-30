"""Lium marketplace via its public node feed.

Lium lists each rentable machine ("node") once, with its per-GPU hourly price, so the
median is over machines rather than over slices of them. ``secure`` nodes are rented on
demand; ``spot`` nodes can be reclaimed, so they feed the spot series. As with Vast.ai, a
median of a handful of nodes is one host's asking price, not a market, so models with
fewer than MIN_NODES available nodes are skipped.

Node operators are Bittensor subnet 51 miners, who can earn network rewards on top of
rental income, so some asking prices may sit below what renting alone would sustain.
See docs/methodology.md.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any

import httpx

from gpu_index.catalog import normalize_gpu_name
from gpu_index.http import get
from gpu_index.models import Observation, Pricing
from gpu_index.sources.base import SourceAdapter, Stamp, observation

API = "https://lium.io/api/public/v1/nodes"
PROVIDER = "Lium"
MIN_NODES = 5
TIERS: dict[str, Pricing] = {"secure": "on_demand", "spot": "spot"}


def fetch(client: httpx.Client) -> dict[str, Any]:
    payload: dict[str, Any] = get(client, API).json()
    return payload


def parse(payload: dict[str, Any], stamp: Stamp) -> list[Observation]:
    prices: dict[tuple[str, Pricing], list[float]] = defaultdict(list)
    for node in payload.get("nodes", []):
        gpu_model = normalize_gpu_name(str(node.get("gpu_model", "")))
        pricing = TIERS.get(str(node.get("tier")))
        price = float(node.get("price_per_gpu_hour") or 0)
        if gpu_model is None or pricing is None or price <= 0 or not node.get("available_now"):
            continue
        prices[(gpu_model, pricing)].append(price)

    return [
        observation(
            stamp,
            source="lium",
            provider=PROVIDER,
            segment="marketplace",
            pricing=pricing,
            gpu_model=gpu_model,
            sku="median-node",
            region="global",
            geo="Global",
            gpu_count=1,
            usd_per_hour=statistics.median(values),
            sample_size=len(values),
        )
        for (gpu_model, pricing), values in sorted(prices.items())
        if len(values) >= MIN_NODES
    ]


ADAPTER = SourceAdapter(
    id="lium",
    name=PROVIDER,
    homepage="https://lium.io/pricing",
    terms="Public node feed (/api/public/v1/nodes, no key); robots.txt allows /api/public/ "
    "and the Terms of Service (effective 2026-10-23) have no crawling or data-use "
    "restriction. One request per day.",
    min_rows=1,
    fetch=fetch,
    parse=parse,
)
