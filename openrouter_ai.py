"""OpenRouter free-model client with multi-model fallback and rule-based NLP fallback.

Uses only the Python 3.12 standard library so subsydo-automation stays
dependency-free in GitHub Actions and local environments.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

DEFAULT_FREE_MODELS = [
    "deepseek/deepseek-chat-v3-0324:free",
    "google/gemini-2.0-flash-exp:free",
    "meta-llama/llama-3.3-70b-instruct:free",
    "qwen/qwen-2.5-72b-instruct:free",
]

INDUSTRY_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("Agriculture & Farming", re.compile(r"\b(agricult|farm|rural|crop|livestock|ranch|usda|forestry|fish|aquacult)\b", re.I)),
    ("Manufacturing", re.compile(r"\b(manufactur|industrial|factory|supply chain|machinery|production|mep)\b", re.I)),
    ("Technology & Research", re.compile(r"\b(sbir|sttr|r&d|research|technolog|software|ai|cyber|innovation|biotech|semiconductor)\b", re.I)),
    ("Clean Energy & Climate", re.compile(r"\b(clean energy|solar|wind|renewable|battery|ev|climate|sustainability|efficiency|grid)\b", re.I)),
    ("Restaurants & Food", re.compile(r"\b(restaurant|food|hospitality|culinary|beverage|kitchen|catering|bakery)\b", re.I)),
    ("Healthcare & Life Sciences", re.compile(r"\b(health|medical|clinic|pharma|telehealth|wellness|biomed)\b", re.I)),
    ("Workforce & Training", re.compile(r"\b(workforce|apprenticeship|job training|skills training|upskilling|incumbent worker|hiring)\b", re.I)),
    ("Export & Trade", re.compile(r"\b(export|trade|international market|step grant|global)\b", re.I)),
    ("Retail & Main Street", re.compile(r"\b(retail|main street|storefront|downtown|facade|merchant|shop)\b", re.I)),
]

DEMOGRAPHIC_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("Women-Owned", re.compile(r"\b(women[- ]owned|woman[- ]owned|female founder|wosb|edwosb)\b", re.I)),
    ("Minority-Owned", re.compile(r"\b(minority[- ]owned|disadvantaged business|8\(a\)|bipoc|black[- ]owned|hispanic|indigenous|tribal)\b", re.I)),
    ("Veteran-Owned", re.compile(r"\b(veteran[- ]owned|vosb|sdvosb|military spouse|service[- ]disabled)\b", re.I)),
    ("Rural Businesses", re.compile(r"\b(rural|non[- ]metro|agricultural producer|small town|appalachian|delta)\b", re.I)),
    ("Startups", re.compile(r"\b(startup|early[- ]stage|seed|pre[- ]revenue|new business|emerging business)\b", re.I)),
]

CANONICAL_INDUSTRIES = [name for name, _ in INDUSTRY_RULES] + ["General Small Business"]
CANONICAL_DEMOGRAPHICS = [name for name, _ in DEMOGRAPHIC_RULES] + ["All Small Businesses"]


def clean_text(raw: str) -> str:
    """Normalize whitespace and strip common HTML/catalog artifacts."""
    if not raw:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def split_concatenated_eligibility(raw: str) -> list[str]:
    """Fix concatenated SAM.gov eligibility strings into clean bullet items."""
    text = clean_text(raw)
    if not text:
        return ["Small businesses meeting program requirements (see official listing)."]

    # Insert boundaries where lowercase/paren meets TitleCase phrases common in SAM.gov
    # e.g. "Private nonprofit...Small business...State..."
    separated = re.sub(r"([a-z\)])([A-Z][a-z])", r"\1 | \2", text)
    parts = [p.strip(" .;,-") for p in re.split(r"\s*[|;•\n]+\s*", separated) if p.strip(" .;,-")]

    # Deduplicate while preserving order
    seen: set[str] = set()
    bullets: list[str] = []
    for p in parts:
        key = p.lower()
        if key not in seen and len(p) > 2:
            seen.add(key)
            bullets.append(p)
    return bullets[:8] if bullets else [text]


def rule_based_classify(title: str, desc: str, agency: str, eligibility_raw: str, source: str) -> dict[str, Any]:
    """Deterministic fallback classification and plain-English summary ($0, no API)."""
    blob = " ".join([title, desc, agency, eligibility_raw])

    industries = [name for name, pat in INDUSTRY_RULES if pat.search(blob)]
    if not industries:
        industries = ["General Small Business"]

    demographics = [name for name, pat in DEMOGRAPHIC_RULES if pat.search(blob)]
    if not demographics:
        demographics = ["All Small Businesses"]

    grant_level = "State" if source == "state" else ("Foundation" if source == "foundation" else "Federal")
    readiness_tags: list[str] = []
    if re.search(r"\b(reimburs|reimburses|reimbursement)\b", blob, re.I):
        readiness_tags.append("Reimbursement Grant")
    if re.search(r"\b(1:1|matching funds|cost share|cost-sharing|required match)\b", blob, re.I):
        readiness_tags.append("Match Required")
    if grant_level == "Federal":
        readiness_tags.append("SAM.gov UEI Required")
    if not readiness_tags:
        readiness_tags.append("Direct / No Match Noted")

    bullets = split_concatenated_eligibility(eligibility_raw)

    cleaned_desc = clean_text(desc)
    sentences = re.split(r"(?<=[.!?])\s+", cleaned_desc)
    short_sentences = [s for s in sentences if len(s) > 20][:2]
    plain_summary = " ".join(short_sentences) if short_sentences else cleaned_desc[:320]
    if len(plain_summary) > 360:
        plain_summary = plain_summary[:357].rsplit(" ", 1)[0] + "..."

    return {
        "plain_summary": plain_summary,
        "eligibility_bullets": bullets,
        "industries": industries[:3],
        "demographics": demographics[:3],
        "grant_level": grant_level,
        "readiness_tags": readiness_tags,
        "ai_provider": "rule-based",
    }


def _call_openrouter(model: str, api_key: str, prompt: str, timeout: int = 25) -> dict[str, Any]:
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a US small business grant SEO editor. Return ONLY valid JSON with keys: "
                    "plain_summary (3 clear, keyword-rich plain-English sentences covering who funds it, award/scope, and small business use-cases, max 520 chars), "
                    "eligibility_bullets (array of 2-6 short clear strings), "
                    f"industries (array of 1-3 from: {', '.join(CANONICAL_INDUSTRIES)}), "
                    f"demographics (array of 1-3 from: {', '.join(CANONICAL_DEMOGRAPHICS)})."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 450,
    }
    req = urllib.request.Request(
        OPENROUTER_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": os.environ.get("WP_URL", "https://subsydo.com"),
            "X-Title": "SubsyDo Grant Pipeline",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["choices"][0]["message"]["content"].strip()
    # Strip markdown code fences if a model wraps JSON in ```json ... ```
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.I | re.S).strip()
    return json.loads(content)


def enrich_grant(
    title: str,
    desc: str,
    agency: str,
    eligibility_raw: str,
    source: str,
    amount_text: str = "",
    deadline_text: str = "",
) -> dict[str, Any]:
    """Enrich a grant with OpenRouter free models, falling back to rule-based NLP."""
    fallback = rule_based_classify(title, desc, agency, eligibility_raw, source)
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return fallback

    models_env = os.environ.get("OPENROUTER_MODELS", "").strip()
    models = [m.strip() for m in models_env.split(",") if m.strip()] if models_env else DEFAULT_FREE_MODELS

    prompt = (
        f"Title: {title}\n"
        f"Agency: {agency}\n"
        f"Amount: {amount_text}\n"
        f"Deadline: {deadline_text}\n"
        f"Raw Eligibility: {clean_text(eligibility_raw)[:500]}\n"
        f"Description: {clean_text(desc)[:1400]}"
    )

    for model in models:
        try:
            parsed = _call_openrouter(model, api_key, prompt)
            plain_summary = clean_text(str(parsed.get("plain_summary", "")))
            bullets = [clean_text(str(b)) for b in parsed.get("eligibility_bullets", []) if clean_text(str(b))]
            industries = [i for i in parsed.get("industries", []) if i in CANONICAL_INDUSTRIES]
            demographics = [d for d in parsed.get("demographics", []) if d in CANONICAL_DEMOGRAPHICS]

            if not plain_summary:
                plain_summary = fallback["plain_summary"]
            if not bullets:
                bullets = fallback["eligibility_bullets"]
            if not industries:
                industries = fallback["industries"]
            if not demographics:
                demographics = fallback["demographics"]

            return {
                "plain_summary": plain_summary,
                "eligibility_bullets": bullets[:6],
                "industries": industries[:3],
                "demographics": demographics[:3],
                "grant_level": fallback["grant_level"],
                "readiness_tags": fallback["readiness_tags"],
                "ai_provider": model,
            }
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError):
            continue

    return fallback
