"""Backfill existing published grants on SubsyDo WordPress with OpenRouter/rule-based enrichment.

Populates:
- grant_industry taxonomy terms
- grant_demographic taxonomy terms
- grant_level taxonomy term (Federal / State / Foundation)
- amount_min, amount_max, is_rolling, plain_summary meta fields
- Cleaned, non-concatenated eligibility bullets
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from openrouter_ai import clean_text, enrich_grant

WP = os.environ.get("WP_URL", "https://subsydo.com").rstrip("/")
WP_USER = os.environ.get("WP_USER", "")
WP_APP_PASSWORD = os.environ.get("WP_APP_PASSWORD", "")
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"
LIMIT = int(os.environ.get("BACKFILL_LIMIT", "0"))  # 0 = all published grants

_TERM_CACHE: dict[tuple[str, str], int] = {}


def wp_request(path: str, data: dict[str, Any] | None = None, method: str | None = None) -> Any:
    token = base64.b64encode(f"{WP_USER}:{WP_APP_PASSWORD}".encode()).decode()
    headers = {
        "Authorization": f"Basic {token}",
        "User-Agent": "SubsyDo-Backfill/1.0",
    }
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{WP}/wp-json/wp/v2{path}", data=body, headers=headers, method=method or ("POST" if data else "GET"))
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_or_create_term(taxonomy: str, name: str) -> int:
    key = (taxonomy, name)
    if key in _TERM_CACHE:
        return _TERM_CACHE[key]
    results = wp_request(f"/{taxonomy}?search={urllib.parse.quote(name)}&per_page=50")
    for item in results:
        if item.get("name", "").lower() == name.lower():
            _TERM_CACHE[key] = item["id"]
            return item["id"]
    created = wp_request(f"/{taxonomy}", {"name": name}, "POST")
    _TERM_CACHE[key] = created["id"]
    return created["id"]


def parse_amount_bounds(amount_text: str) -> tuple[int, int]:
    nums = [int(n.replace(",", "")) for n in re.findall(r"\$?([\d,]+)", amount_text or "") if n.replace(",", "").isdigit()]
    if not nums:
        return 0, 0
    if len(nums) == 1:
        if "up to" in (amount_text or "").lower():
            return 0, nums[0]
        return nums[0], nums[0]
    return min(nums[0], nums[1]), max(nums[0], nums[1])


def fetch_all_published_grants() -> list[dict[str, Any]]:
    all_items: list[dict[str, Any]] = []
    page = 1
    while True:
        try:
            batch = wp_request(f"/grant?status=publish&per_page=100&page={page}")
        except urllib.error.HTTPError as e:
            if e.code == 400:
                break
            raise
        if not batch:
            break
        all_items.extend(batch)
        if len(batch) < 100 or (LIMIT and len(all_items) >= LIMIT):
            break
        page += 1
    return all_items[:LIMIT] if LIMIT else all_items


def main() -> None:
    if not DRY_RUN and not (WP_USER and WP_APP_PASSWORD):
        sys.exit("WP_USER / WP_APP_PASSWORD not set")

    grants = fetch_all_published_grants()
    print(f"Found {len(grants)} published grants to enrich (DRY_RUN={DRY_RUN}).")

    updated = 0
    for g in grants:
        gid = g["id"]
        slug = g.get("slug", "")
        title = clean_text(g.get("title", {}).get("rendered", ""))
        desc = clean_text(g.get("content", {}).get("rendered", ""))
        meta = g.get("meta") or {}
        agency = clean_text(meta.get("agency", ""))
        amount_text = clean_text(meta.get("amount", ""))
        deadline_text = clean_text(meta.get("deadline", ""))
        eligibility_raw = clean_text(meta.get("eligibility", ""))
        source = "state" if slug.startswith("state-") else "sam"

        enriched = enrich_grant(
            title=title,
            desc=desc,
            agency=agency,
            eligibility_raw=eligibility_raw,
            source=source,
            amount_text=amount_text,
            deadline_text=deadline_text,
        )

        amount_min, amount_max = parse_amount_bounds(amount_text)
        is_rolling = deadline_text.lower() == "rolling"

        if DRY_RUN:
            print(
                f"[DRY_RUN] {gid} ({slug[:40]}): level={enriched['grant_level']} "
                f"industries={enriched['industries']} demo={enriched['demographics']} "
                f"via={enriched['ai_provider']}"
            )
            updated += 1
            continue

        industry_ids = [get_or_create_term("grant_industry", name) for name in enriched["industries"]]
        demo_ids = [get_or_create_term("grant_demographic", name) for name in enriched["demographics"]]
        level_ids = [get_or_create_term("grant_level", enriched["grant_level"])]

        payload: dict[str, Any] = {
            "grant_industry": industry_ids,
            "grant_demographic": demo_ids,
            "grant_level": level_ids,
            "meta": {
                "eligibility": " | ".join(enriched["eligibility_bullets"]),
                "plain_summary": enriched["plain_summary"],
                "amount_min": amount_min,
                "amount_max": amount_max,
                "is_rolling": is_rolling,
            },
        }
        wp_request(f"/grant/{gid}", payload, "POST")
        print(f"UPDATED {gid} ({slug[:40]}) -> {enriched['industries']} [{enriched['ai_provider']}]")
        updated += 1

    print(f"Done: {updated}/{len(grants)} grants processed.")


if __name__ == "__main__":
    main()
