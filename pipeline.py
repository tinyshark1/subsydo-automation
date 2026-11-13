"""SubsyDo daily grants pipeline.

Fetches small-business grants from Grants.gov and a curated state-grants
list, runs 5 verification checks, and posts only fully verified grants to
WordPress via the REST API. Standard library only, so the GitHub Actions
job needs no installs.
"""
import base64
import csv
import datetime as dt
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.grants.gov/v1/api"
WP = os.environ.get("WP_URL", "https://subsydo.com").rstrip("/")
WP_USER = os.environ.get("WP_USER", "")
WP_APP_PASSWORD = os.environ.get("WP_APP_PASSWORD", "")
SAM_API_KEY = os.environ.get("SAM_API_KEY", "")
STATE_GRANTS_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state_grants.csv")
MAX_POSTS = int(os.environ.get("MAX_POSTS", "10"))
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"
SMALL_BUSINESS_CODE = "23"  # Grants.gov applicant type: Small businesses
ELIGIBLE_CODES = ("22", "23")  # 22 = for-profit organizations, 23 = small businesses
STRONG = re.compile(r"small business|sbir|sttr|entrepreneur|microenterprise|rural business|value-added|start-?up|manufactur|business development|farm|producer|rancher|rural", re.I)
BAD_AGENCY = re.compile(r"^(DOS|USDOJ|HHS-NIH|HHS-CDC|HHS-ACF)")
TRUSTED_AGENCY = re.compile(r"^(SBA|USDA-RB|DOC-EDA)")
MIN_DAYS_LEFT = 3


def http(url, data=None, headers=None, method=None, timeout=30):
    body = json.dumps(data).encode() if data is not None else None
    h = {"Content-Type": "application/json", "User-Agent": "SubsyDo-Pipeline/1.0"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def search(rows=50):
    _, txt = http(API + "/search2", {
        "rows": rows, "keyword": "", "oppStatuses": "posted",
        "eligibilities": "|".join(ELIGIBLE_CODES), "sortBy": "openDate|desc",
    })
    return json.loads(txt).get("data", {}).get("oppHits", [])


def fetch_detail(opp_id):
    _, txt = http(API + "/fetchOpportunity", {"opportunityId": int(opp_id)})
    return json.loads(txt).get("data", {})


def strip_html(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def parse_date(s):
    for fmt in ("%m/%d/%Y", "%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime((s or "").strip()[:12].strip(", "), fmt).date()
        except ValueError:
            continue
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s or "")
    return dt.date(int(m[1]), int(m[2]), int(m[3])) if m else None


def to_int(v):
    try:
        n = int(float(str(v).replace(",", "").replace("$", "")))
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def money(n):
    return "$" + format(n, ",")


def relevant(g):
    """Skip research and foreign-aid grants that merely list small businesses as eligible."""
    if g.get("source") == "state":
        return True  # hand-curated list is pre-vetted for relevance
    if BAD_AGENCY.match(g["agency_code"]):
        return False
    return bool(TRUSTED_AGENCY.match(g["agency_code"]) or STRONG.search(g["title"] + " " + g["desc"]))


def build(hit, detail):
    syn = detail.get("synopsis") or {}
    opp_id = str(hit.get("id"))
    return {
        "id": opp_id,
        "number": hit.get("number") or detail.get("opportunityNumber") or opp_id,
        "title": strip_html(hit.get("title") or detail.get("opportunityTitle")),
        "agency_code": hit.get("agencyCode") or "",
        "agency": strip_html(hit.get("agency") or syn.get("agencyName") or detail.get("agencyName")),
        "close": parse_date(hit.get("closeDate") or syn.get("responseDateStr") or syn.get("responseDate")),
        "floor": to_int(syn.get("awardFloor")),
        "ceiling": to_int(syn.get("awardCeiling")),
        "desc": strip_html(syn.get("synopsisDesc")),
        "applicants": [str(a.get("id")) + ":" + str(a.get("description", "")) for a in (syn.get("applicantTypes") or [])],
        "url": "https://www.grants.gov/search-results-detail/" + opp_id,
        "source": "federal",
        "rolling": False,
    }


def load_state_grants(path=STATE_GRANTS_CSV):
    """Hand-curated state/local grants, run through the same 5 checks."""
    if not os.path.exists(path):
        return []
    out = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            state = (row.get("state") or "").strip()
            title = (row.get("title") or "").strip()
            rolling = (row.get("rolling") or "").strip().lower() == "yes"
            out.append({
                "id": "state-" + slugify(state + "-" + title),
                "number": "STATE-" + state,
                "title": title,
                "agency_code": "STATE-" + state,
                "agency": (row.get("agency") or "").strip(),
                "close": None if rolling else parse_date(row.get("deadline")),
                "floor": to_int(row.get("amount_min")),
                "ceiling": to_int(row.get("amount_max")),
                "desc": (row.get("description") or "").strip(),
                "applicants": [],
                "url": (row.get("url") or "").strip(),
                "source": "state",
                "rolling": rolling,
                "eligibility_text": (row.get("eligibility") or "").strip(),
            })
    return out


# ---- the 5 verification layers: each returns (passed, reason) ----
def v1_official_source(g):
    host = urllib.parse.urlparse(g["url"]).hostname or ""
    official_tld = host.endswith(".gov") or (g.get("source") == "state" and host.endswith(".edu"))
    ok = official_tld and bool(g["agency"])
    return ok, "official source with named agency" if ok else "source not .gov (or .edu for state programs) or agency missing"


def v2_deadline_valid(g, today=None):
    if g.get("rolling"):
        return True, "rolling / no fixed deadline"
    today = today or dt.date.today()
    if not g["close"]:
        return False, "no parseable deadline"
    left = (g["close"] - today).days
    return left >= MIN_DAYS_LEFT, "%d days left" % left


def v3_amount_consistent(g):
    f, c = g["floor"], g["ceiling"]
    if not c:
        return False, "no award ceiling"
    if f and f > c:
        return False, "floor above ceiling"
    return True, "amount %s" % (money(c) if not f else money(f) + "-" + money(c))


def v4_eligibility_checked(g):
    if g.get("source") == "state":
        ok = len(g["desc"]) >= 80 and len(g.get("eligibility_text", "")) >= 20
        return ok, "eligibility and description present" if ok else "eligibility text or description too short"
    ok_type = any(a.split(":")[0] in ELIGIBLE_CODES for a in g["applicants"])
    ok_text = len(g["desc"]) >= 80
    return ok_type and ok_text, "small business eligible, description present" if ok_type and ok_text else "not small-business eligible or text too short"


def v5_link_live(g):
    try:
        status, _ = http(g["url"], headers={"Content-Type": "text/html"}, method="GET", timeout=20)
        ok = 200 <= status < 300
        return ok, "HTTP %s" % status
    except Exception as e:
        return False, "link check failed: %s" % e


LAYERS = [
    ("v1_official_source", v1_official_source),
    ("v2_deadline_valid", v2_deadline_valid),
    ("v3_amount_consistent", v3_amount_consistent),
    ("v4_eligibility_checked", v4_eligibility_checked),
    ("v5_link_live", v5_link_live),
]


def verify(g):
    results, flags = {}, {}
    for key, fn in LAYERS:
        ok, why = fn(g)
        flags[key] = ok
        results[key] = why
    return flags, results


def summary(g):
    kind = "a state program from" if g.get("source") == "state" else "a federal grant from"
    parts = ["%s is %s %s." % (g["title"], kind, g["agency"])]
    if g["ceiling"]:
        rng = money(g["ceiling"]) if not g["floor"] else "%s to %s" % (money(g["floor"]), money(g["ceiling"]))
        parts.append("Awards range %s." % rng if g["floor"] else "Awards go up to %s." % rng)
    if g.get("rolling"):
        parts.append("Applications are accepted on a rolling basis with no fixed deadline.")
    elif g["close"]:
        parts.append("Applications close %s." % g["close"].strftime("%B %d, %Y"))
    parts.append(g.get("eligibility_text") or "It is open to small businesses.")
    desc = g["desc"][:600].rsplit(" ", 1)[0] + "..." if len(g["desc"]) > 600 else g["desc"]
    return " ".join(parts), desc


def wp(path, data=None, method=None):
    token = base64.b64encode((WP_USER + ":" + WP_APP_PASSWORD).encode()).decode()
    return http(WP + "/wp-json/wp/v2" + path, data, {"Authorization": "Basic " + token}, method)


def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:80]


def exists(slug):
    _, txt = wp("/grant?status=any&slug=" + urllib.parse.quote(slug))
    return bool(json.loads(txt))


def nationwide_term():
    return term_id("grant_state", "Nationwide")


STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}


def state_term_id(code):
    return term_id("grant_state", STATE_NAMES.get(code, code))


def term_id(taxonomy, name):
    _, txt = wp("/%s?search=%s" % (taxonomy, urllib.parse.quote(name)))
    for t in json.loads(txt):
        if t["name"] == name:
            return t["id"]
    _, txt = wp("/%s" % taxonomy, {"name": name}, "POST")
    return json.loads(txt)["id"]


def post(g, flags):
    short, desc = summary(g)
    meta = {
        "amount": money(g["floor"]) + " - " + money(g["ceiling"]) if g["floor"] else "Up to " + money(g["ceiling"]),
        "deadline": "Rolling" if g.get("rolling") else g["close"].isoformat(),
        "agency": g["agency"],
        "eligibility": g.get("eligibility_text") or "Small businesses (federal grant, see official listing for full requirements)",
        "source_url": g["url"],
        "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    meta.update(flags)
    state_term = state_term_id(g["number"][6:]) if g.get("source") == "state" else nationwide_term()
    body = {"title": g["title"], "slug": slugify(g["number"] + "-" + g["title"]), "status": "publish",
            "excerpt": short, "content": "<p>%s</p><p>%s</p>" % (html.escape(short), html.escape(desc)),
            "meta": meta, "grant_state": [state_term]}
    _, txt = wp("/grant", body, "POST")
    return json.loads(txt)["id"]


def expire_old():
    """Unpublish grants whose deadline has passed (they go back to draft, never deleted)."""
    today = dt.date.today().isoformat()
    page, n = 1, 0
    while True:
        try:
            _, txt = wp("/grant?status=publish&per_page=100&page=%d" % page)
        except urllib.error.HTTPError:
            break
        items = json.loads(txt)
        for it in items:
            d = (it.get("meta") or {}).get("deadline", "")
            if d and d < today:
                wp("/grant/%d" % it["id"], {"status": "draft"}, "POST")
                n += 1
        if len(items) < 100:
            break
        page += 1
    return n


def process(g, counts):
    try:
        if not relevant(g):
            counts["filtered"] += 1
            return
        slug = slugify(g["number"] + "-" + g["title"])
        if not DRY_RUN and exists(slug):
            counts["skipped"] += 1
            return
        flags, why = verify(g)
        if not all(flags.values()):
            counts["rejected"] += 1
            print("REJECT %s: %s" % (g["number"], {k: why[k] for k, v in flags.items() if not v}))
            return
        if DRY_RUN:
            print("WOULD POST %s | %s" % (g["number"], g["title"]))
        else:
            print("POSTED %s -> id %s" % (g["number"], post(g, flags)))
        counts["posted"] += 1
    except Exception as e:
        print("ERROR on %s: %s" % (g.get("number", "?"), e), file=sys.stderr)


def main():
    if not DRY_RUN and not (WP_USER and WP_APP_PASSWORD):
        sys.exit("WP_USER / WP_APP_PASSWORD not set")
    counts = {"posted": 0, "skipped": 0, "rejected": 0, "filtered": 0}

    hits = search()
    print("fetched %d federal candidates" % len(hits))
    for hit in hits:
        if counts["posted"] >= MAX_POSTS:
            break
        try:
            g = build(hit, fetch_detail(hit["id"]))
        except Exception as e:
            print("ERROR on %s: %s" % (hit.get("id"), e), file=sys.stderr)
            continue
        process(g, counts)

    state_grants = load_state_grants()
    print("loaded %d state candidates" % len(state_grants))
    for g in state_grants:
        if counts["posted"] >= MAX_POSTS:
            break
        process(g, counts)

    expired = 0 if DRY_RUN else expire_old()
    line = "done: posted=%d skipped=%d rejected=%d filtered=%d expired=%d" % (
        counts["posted"], counts["skipped"], counts["rejected"], counts["filtered"], expired)
    print(line)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write("### SubsyDo daily run\n" + line + "\n")


if __name__ == "__main__":
    main()
