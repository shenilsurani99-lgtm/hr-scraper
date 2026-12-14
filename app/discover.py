"""Never-ending company discovery, worldwide.

Sources (all free, no keys):
  1. Public ATS job boards (Greenhouse, Lever, Ashby, Workable) found via DuckDuckGo,
     then confirmed through their public JSON APIs: only companies with an open job
     that matches your role keywords are kept.
  2. General web search for "<role> jobs <location> careers" -> company sites.
  3. Y Combinator companies currently hiring (public open-data list).
  4. Your own data/companies.csv (optional).
  5. Wikidata companies by country (India weighted), plus YC / HWW / remoteintech lists.

Every query is remembered and re-run after `REFRESH_DAYS`, so new postings keep
feeding the pipeline for as long as the server runs.
"""
import csv, datetime as dt, itertools, random, re, time
from . import db
from .config import CFG, DATA
from .web import ddg, get, root_domain, is_aggregator, mx, sleep

P = CFG["profile"]
REFRESH_DAYS = 7
ROLE_KW = [k.lower() for k in P.get("role_keywords", [])]
EXCL_KW = [k.lower() for k in P.get("exclude_keywords", [])]
LOCS = [l.lower() for l in P.get("locations", [])]

ATS = {
    "greenhouse": (r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([A-Za-z0-9_-]+)", "site:boards.greenhouse.io OR site:job-boards.greenhouse.io"),
    "lever": (r"jobs\.lever\.co/([A-Za-z0-9_.-]+)", "site:jobs.lever.co"),
    "ashby": (r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)", "site:jobs.ashbyhq.com"),
    "workable": (r"apply\.workable\.com/([A-Za-z0-9_-]+)", "site:apply.workable.com"),
}
BAD_SLUGS = {"embed", "api", "j", "jobs", "v1", "search", "careers"}


ANY_COMPANY = not P.get("require_role_match", False)
INDUSTRIES = P.get("target_industries", [])


def role_match(title, location=""):
    if ANY_COMPANY:
        return True  # we email every company; a matching job is a bonus, not a requirement
    return strict_role_match(title, location)


def strict_role_match(title, location=""):
    t = (title or "").lower()
    if not any(k in t for k in ROLE_KW) or any(k in t for k in EXCL_KW):
        return False
    if LOCS and not any(l in (location or "").lower() for l in LOCS):
        return False
    return True


# ---------- ATS public APIs ----------
def ats_jobs(ats, slug):
    """Return (company_name, [(title, location, url)], website_hint)."""
    if ats == "greenhouse":
        meta = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
        r = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        if not r:
            return None, [], None
        name = meta.json().get("name") if meta else slug
        jobs = [(j["title"], (j.get("location") or {}).get("name", ""), j["absolute_url"]) for j in r.json().get("jobs", [])]
        return name, jobs, None
    if ats == "lever":
        r = get(f"https://api.lever.co/v0/postings/{slug}?mode=json")
        if not r or not isinstance(r.json(), list):
            return None, [], None
        jobs = [(j["text"], (j.get("categories") or {}).get("location", ""), j["hostedUrl"]) for j in r.json()]
        return slug.replace("-", " ").title(), jobs, None
    if ats == "ashby":
        r = get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        if not r:
            return None, [], None
        jobs = [(j["title"], j.get("location", ""), j.get("jobUrl", "")) for j in r.json().get("jobs", [])]
        return slug.replace("-", " ").title(), jobs, None
    if ats == "workable":
        r = get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
        if not r:
            return None, [], None
        d = r.json()
        jobs = [(j["title"], f'{j.get("city","")} {j.get("country","")}', j.get("url", "")) for j in d.get("jobs", [])]
        return d.get("name", slug), jobs, None
    return None, [], None


def _resembles(domain, name):
    key = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    base = re.sub(r"[^a-z0-9]", "", domain.split(".")[0])
    return bool(key) and len(base) >= 3 and (base in key or key[:6] in base)


def find_domain(name, slug, job_urls=()):
    """Company website domain: from job URLs, then guesses, then a search."""
    for u in job_urls:
        d = root_domain(u) if u else ""
        if d and not is_aggregator(d) and _resembles(d, name or slug):
            return d
    base = re.sub(r"[^a-z0-9]", "", (slug or name or "").lower())
    for tld in ("com", "io", "ai", "co", "in", "app", "dev", "tech"):
        d = f"{base}.{tld}"
        if mx(d) and get(f"https://{d}", timeout=8):
            return d
    for url, _ in ddg(f'"{name}" official website', 8):
        d = root_domain(url)
        if not is_aggregator(d) and _resembles(d, name) and mx(d):
            return d
    return None


def process_ats(ats, slug):
    with db.conn() as c:
        if c.execute("SELECT 1 FROM companies WHERE ats=? AND ats_slug=?", (ats, slug)).fetchone():
            return 0
    name, jobs, _ = ats_jobs(ats, slug)
    if not jobs:
        return 0
    matches = [j for j in jobs if strict_role_match(j[0], j[1])] or (jobs if ANY_COMPANY else [])
    if not matches:
        return 0
    domain = find_domain(name, slug, [m[2] for m in matches])
    if not domain:
        db.log("discover", f"no domain for {name} ({ats}/{slug})")
        return 0
    t, loc, url = matches[0]
    t = t if strict_role_match(t, loc) else None
    added = db.add_company(name, domain, f"ats:{ats}", ats=ats, ats_slug=slug,
                           matched_role=t, job_url=url, city=loc)
    if added:
        db.log("discover", f"+ {name} [{domain}] hiring '{t}' ({loc}) via {ats}")
    return int(added)


# ---------- query planning ----------
def all_queries():
    roles = P.get("target_roles", [])
    locs = P.get("search_locations", [""])
    qs = []
    for role, loc, ats in itertools.product(roles, locs, ATS):
        qs.append((f'"{role}" {loc} {ATS[ats][1]}'.replace("  ", " "), f"ats:{ats}"))
    for ind, loc in itertools.product(INDUSTRIES, locs):
        for ats in ATS:
            qs.append((f'{ind} {loc} {ATS[ats][1]}'.replace("  ", " "), f"ats:{ats}"))
    return qs


def due_queries(n):
    cutoff = (dt.datetime.utcnow() - dt.timedelta(days=REFRESH_DAYS)).isoformat()
    with db.conn() as c:
        done = {r["q"]: r["last_run"] for r in c.execute("SELECT q,last_run FROM queries")}
    qs = [q for q in all_queries() if q[0] not in done or done[q[0]] < cutoff]
    random.shuffle(qs)
    qs.sort(key=lambda q: q[0] in done)  # never-run first
    return qs[:n]


def run_query(q, source):
    added = 0
    results = ddg(q)
    if source.startswith("ats:"):
        ats = source[4:]
        pat = re.compile(ATS[ats][0])
        slugs = {m.group(1) for u, _ in results if (m := pat.search(u)) and m.group(1).lower() not in BAD_SLUGS}
        for slug in slugs:
            try:
                added += process_ats(ats, slug)
            except Exception as e:
                db.log("error", f"ats {ats}/{slug}: {e}")
            sleep()
    else:
        role = q.split('"')[1] if q.startswith('"') else None
        for url, title in results:
            d = root_domain(url)
            if is_aggregator(d) or not mx(d):
                continue
            name = re.split(r"[|\-–:]", title)[-1].strip() or d
            if db.add_company(name[:80], d, "web", matched_role=role, job_url=url):
                added += 1
                db.log("discover", f"+ {name} [{d}] via web search")
    with db.conn() as c:
        c.execute("INSERT INTO queries(q,source,last_run,hits) VALUES(?,?,?,?) "
                  "ON CONFLICT(q) DO UPDATE SET last_run=excluded.last_run, hits=hits+excluded.hits",
                  (q, source, db.now(), added))
    return added


# ---------- other free sources ----------
def import_csv():
    f = DATA / "companies.csv"
    if not f.exists():
        return 0
    n = 0
    for row in csv.DictReader(f.open()):
        n += db.add_company(row.get("name"), row.get("domain"), "csv", city=row.get("city"), industry=row.get("industry"))
    return n


def import_yc():
    """Y Combinator companies marked as hiring (public open data, refreshed weekly)."""
    last = db.kv_get("yc_last")
    if last and last > (dt.datetime.utcnow() - dt.timedelta(days=REFRESH_DAYS)).isoformat():
        return 0
    r = get("https://yc-oss.github.io/api/companies/hiring.json", timeout=60)
    db.kv_set("yc_last", db.now())
    if not r:
        return 0
    n = 0
    for co in r.json():
        if not co.get("website") or co.get("status") not in (None, "Active"):
            continue
        if LOCS and not any(l in (co.get("all_locations") or "").lower() for l in LOCS):
            continue
        n += db.add_company(co["name"], root_domain(co["website"]), "yc",
                            city=co.get("all_locations"), industry=co.get("industry"))
    db.log("discover", f"YC hiring list: +{n} companies")
    return n


def import_lists():
    """More free company lists, refreshed weekly: every active YC company, Hiring Without Whiteboards,
    and the Remote In Tech directory. Companies only; emails are found later on their own sites."""
    if not _due("lists_last", hours=24 * REFRESH_DAYS):
        return 0
    db.kv_set("lists_last", db.now())
    n = 0
    r = get("https://yc-oss.github.io/api/companies/all.json", timeout=90)
    if r:
        try:
            for co in r.json():
                if co.get("website") and co.get("status") in (None, "Active"):
                    n += db.add_company(co["name"], root_domain(co["website"]), "yc-all",
                                        city=co.get("all_locations"), industry=co.get("industry"))
        except ValueError:
            pass
    r = get("https://raw.githubusercontent.com/poteto/hiring-without-whiteboards/main/README.md", timeout=60)
    if r:
        for name, url in re.findall(r"^- \[([^\]]+)\]\((https?://[^)\s]+)\) \|", r.text, re.M):
            n += db.add_company(name.strip(), root_domain(url), "hww")
    r = get("https://api.github.com/repos/remoteintech/remote-jobs/git/trees/main?recursive=1", timeout=60)
    if r:
        try:
            paths = [t["path"] for t in r.json().get("tree", []) if re.match(r"src/companies/[^/]+\.md$", t["path"])]
        except ValueError:
            paths = []
        for pth in paths:
            if time.time() > _deadline[0] > 0:
                break
            m = get(f"https://raw.githubusercontent.com/remoteintech/remote-jobs/main/{pth}", timeout=20)
            if not m:
                continue
            w = re.search(r"^website:\s*['\"]?(https?://[^\s'\"]+)", m.text, re.M)
            t = re.search(r"^title:\s*['\"]?(.+?)['\"]?\s*$", m.text, re.M)
            if w:
                n += db.add_company((t.group(1) if t else root_domain(w.group(1))).strip(), root_domain(w.group(1)), "remoteintech")
    db.log("discover", f"company lists: +{n} companies")
    return n


# ---------- Wikidata: the open, community-checked database behind Wikipedia ----------
# Real registered companies with an official website, still operating, per country.
# One country per weekly slot so each query stays small and reliable.
WD_COUNTRIES = [("Q668", "India"), ("Q668", "India"), ("Q30", "United States"), ("Q145", "United Kingdom"),
                ("Q183", "Germany"), ("Q16", "Canada"), ("Q408", "Australia"), ("Q334", "Singapore"),
                ("Q878", "United Arab Emirates"), ("Q55", "Netherlands"), ("Q27", "Ireland"), ("Q142", "France"),
                ("Q34", "Sweden"), ("Q39", "Switzerland")]
WD_TYPES = "wd:Q4830453 wd:Q783794 wd:Q6881511 wd:Q891723 wd:Q18388277 wd:Q1589009 wd:Q21980538"
WD_Q = """SELECT ?c ?cLabel ?site (SAMPLE(?hqL) AS ?hq) WHERE {
  VALUES ?t { %s } ?c wdt:P31 ?t; wdt:P17 wd:%s; wdt:P856 ?site; rdfs:label ?cLabel. FILTER(LANG(?cLabel)="en")
  FILTER NOT EXISTS { ?c wdt:P576 ?end } FILTER NOT EXISTS { ?c wdt:P1366 ?succ }
  OPTIONAL { ?c wdt:P159 ?h. ?h rdfs:label ?hqL FILTER(LANG(?hqL)="en") }
} GROUP BY ?c ?cLabel ?site LIMIT 25000"""

def import_wikidata():
    """Every few hours, pull one country's companies from Wikidata (rotating; India twice per cycle)."""
    if not _due("wd_last", hours=4):
        return 0
    db.kv_set("wd_last", db.now())
    i = int(db.kv_get("wd_i") or 0)
    db.kv_set("wd_i", str((i + 1) % len(WD_COUNTRIES)))
    qid, country = WD_COUNTRIES[i % len(WD_COUNTRIES)]
    r = get("https://query.wikidata.org/sparql", timeout=90, params={"query": WD_Q % (WD_TYPES, qid), "format": "json"},
            headers={"Accept": "application/sparql-results+json", "User-Agent": "company-list-bot/1.0 (open-data research)"})
    if not r:
        db.log("discover", f"wikidata {country}: no answer")
        return 0
    n = 0
    try:
        rows = r.json()["results"]["bindings"]
    except (ValueError, KeyError):
        return 0
    for b in rows:
        name = b.get("cLabel", {}).get("value", "")
        dom = root_domain(b["site"]["value"])
        if not dom or re.fullmatch(r"Q\d+", name) or is_aggregator(dom):
            continue
        hq = b.get("hq", {}).get("value")
        n += db.add_company(name[:80], dom, "wikidata", city=f"{hq}, {country}" if hq else country)
    db.log("discover", f"wikidata {country}: {len(rows)} rows, +{n} companies")
    return n


# ---------- free public job APIs (no search engine needed) ----------
def _due(key, hours=24):
    last = db.kv_get(key)
    return not last or last < (dt.datetime.utcnow() - dt.timedelta(hours=hours)).isoformat()


_deadline = [0.0]


def _add_job(source, company, title, location, link, website=None):
    import time
    if time.time() > _deadline[0]:
        return 0  # out of time this run; known companies are skipped quickly next time
    if not company or not role_match(title, location):
        return 0
    with db.conn() as c:
        if c.execute("SELECT 1 FROM companies WHERE lower(name)=lower(?)", (company,)).fetchone():
            return 0
    domain = root_domain(website) if website else find_domain(company, None, [link] if link else [])
    if not domain or is_aggregator(domain):
        return 0
    title = title if strict_role_match(title, location) else None
    if db.add_company(company[:80], domain, source, matched_role=title, job_url=link, city=location):
        db.log("discover", f"+ {company} [{domain}] via {source}" + (f" (hiring '{title}')" if title else ""))
        return 1
    return 0


def import_job_apis(budget_sec=150):
    import time
    _deadline[0] = time.time() + budget_sec
    n = 0
    if _due("api_remotive"):
        db.kv_set("api_remotive", db.now())
        for cat in ("marketing", "sales-business", "all-others"):
            r = get(f"https://remotive.com/api/remote-jobs?category={cat}", timeout=40)
            for j in (r.json().get("jobs", []) if r else []):
                n += _add_job("remotive", j.get("company_name"), j.get("title"), j.get("candidate_required_location", ""), j.get("url"))
    if _due("api_remoteok"):
        db.kv_set("api_remoteok", db.now())
        r = get("https://remoteok.com/api", timeout=40)
        for j in (r.json()[1:] if r else []):
            n += _add_job("remoteok", j.get("company"), j.get("position"), j.get("location", ""), j.get("apply_url") or j.get("url"))
    if _due("api_arbeitnow"):
        db.kv_set("api_arbeitnow", db.now())
        for page in range(1, 6):
            r = get(f"https://www.arbeitnow.com/api/job-board-api?page={page}", timeout=40)
            for j in (r.json().get("data", []) if r else []):
                n += _add_job("arbeitnow", j.get("company_name"), j.get("title"), j.get("location", ""), j.get("url"))
    if _due("api_himalayas"):
        db.kv_set("api_himalayas", db.now())
        for off in range(0, 1000, 100):
            r = get(f"https://himalayas.app/jobs/api?limit=100&offset={off}", timeout=40)
            jobs = r.json().get("jobs", []) if r else []
            for j in jobs:
                n += _add_job("himalayas", j.get("companyName"), j.get("title"),
                              " ".join(j.get("locationRestrictions") or []), j.get("applicationLink"))
            if len(jobs) < 100:
                break
    if n:
        db.log("discover", f"job APIs: +{n} companies")
    return n


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def import_hn():
    """Hacker News 'Who is hiring?': founders post roles WITH their hiring email. Monthly thread."""
    if not _due("api_hn", 24 * 3):
        return 0
    db.kv_set("api_hn", db.now())
    r = get("https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&query=who%20is%20hiring", timeout=40)
    if not r:
        return 0
    n = 0
    stories = [h for h in r.json().get("hits", [])
               if (h.get("title") or "").lower().startswith("ask hn: who is hiring")]
    for story in stories[:1]:
        it = get(f"https://hn.algolia.com/api/v1/items/{story['objectID']}", timeout=60)
        for cmt in (it.json().get("children", []) if it else []):
            raw = cmt.get("text") or ""
            text = re.sub("<[^>]+>", " ", raw).replace("&#x2F;", "/").replace("&amp;", "&")
            text = re.sub(r"\s*[\[\(\{<]\s*at\s*[\]\)\}>]\s*", "@", text, flags=re.I)
            text = re.sub(r"\b([a-z0-9._+-]+)\s+at\s+([a-z0-9-]+)\s+dot\s+([a-z]{2,})\b", r"\1@\2.\3", text, flags=re.I)
            text = re.sub(r"\s*[\[\(]\s*dot\s*[\]\)]\s*|\s+dot\s+", ".", text, flags=re.I)
            head = text.split("|")
            if not ANY_COMPANY and not any(role_match(p) for p in head[:6]) and not role_match(text[:400]):
                continue
            import html as _html
            low = text.lower()
            if any(w in low[:600] for w in ("willing to relocate", "seeking work", "résumé:", "resume:", "i'm a ", "i am a ",
                                           "looking for a job", "looking for work", "hire me", "freelancer")):
                continue  # a job seeker's post, not a company
            company = _html.unescape(re.sub(r"\(?\s*https?://\S+\s*\)?", "", head[0])).strip(" -–:\n")[:80]
            if re.match(r"(location|remote|willing to relocate|technologies|résumé|resume)\s*:", company, re.I):
                continue  # a job seeker's post, not a company
            emails = [e.lower().rstrip(".") for e in EMAIL_RE.findall(text)]
            BADLOCAL = {"directly", "me", "us", "email", "contact", "reach", "apply", "send", "resume", "via"}
            emails = [e for e in emails if not is_aggregator(e.split("@")[1]) and "gmail" not in e
                      and e.split("@")[0] not in BADLOCAL]
            if not company or not emails:
                continue
            domain = root_domain(emails[0].split("@")[1])
            if db.add_company(company, domain, "hn-hiring", matched_role=None):
                with db.conn() as c:
                    cid = c.execute("SELECT id FROM companies WHERE domain=?", (domain,)).fetchone()[0]
                    for e in dict.fromkeys(emails[:2]):
                        c.execute("INSERT OR IGNORE INTO contacts(company_id,email,source,confidence,created_at) VALUES(?,?,?,?,?)",
                                  (cid, e, "hn", 95, db.now()))
                    c.execute("UPDATE companies SET status='ready', searched_at=? WHERE id=?", (db.now(), cid))
                n += 1
    db.log("discover", f"HN who-is-hiring: +{n} companies with posted hiring emails")
    return n


def tick(n_queries=4):
    """One discovery round. Called repeatedly by the scheduler."""
    added = import_csv() + import_yc()
    try:
        added += import_lists()
    except Exception as e:
        db.log("error", f"import_lists: {e}")
    for fn in (import_wikidata, import_hn, import_job_apis):
        try:
            added += fn()
        except Exception as e:
            db.log("error", f"{fn.__name__}: {e}")
    for q, src in due_queries(n_queries):
        added += run_query(q, src)
        sleep()
    return added
