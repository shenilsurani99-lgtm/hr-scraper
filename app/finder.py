"""Find HR / recruiting email addresses for a company, using only free sources."""
import re, smtplib, socket, random, string
from bs4 import BeautifulSoup
from . import db
from .config import CFG
from .web import get, ddg, mx, sleep

F = CFG["finder"]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
HR_WORDS = ("hr", "career", "careers", "jobs", "job", "talent", "recruit", "recruiting", "recruitment",
            "hiring", "people", "join", "work", "resume", "cv", "apply", "humanresources", "ta")
BAD_WORDS = ("noreply", "no-reply", "donotreply", "support", "privacy", "abuse", "security", "legal",
             "billing", "sales", "press", "media", "invoice", "unsubscribe", "webmaster", "postmaster",
             "example", "sentry", "wixpress", "domain", "email@", "name@", "user@", "test")
GENERIC = ["careers", "hr", "jobs", "talent", "recruitment", "hiring"]


def score(email, context=""):
    local = email.split("@")[0].lower()
    if any(b in email.lower() for b in BAD_WORDS):
        return 0
    s = 40
    if any(w == local or local.startswith(w) or local.endswith(w) for w in HR_WORDS):
        s = 90
    ctx = context.lower()
    if any(w in ctx for w in ("recruit", "talent", "hiring", "hr ", "human resource", "careers")):
        s = max(s, 75)
    if s == 40 and re.fullmatch(r"[a-z]+(\.[a-z]+)?", local):
        s = 50  # a person's address, HR context unknown
    return s


def _cf_decode(hexstr):
    """Decode Cloudflare 'email protection' (data-cfemail) addresses."""
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def _emails_in(html, domain):
    soup = BeautifulSoup(html, "html.parser")
    found = {}
    for el in soup.select("[data-cfemail]"):
        e = _cf_decode(el["data-cfemail"]).lower()
        if "@" in e:
            found[e] = el.parent.get_text(" ", strip=True)[:200]
    for a in soup.select('a[href*="/cdn-cgi/l/email-protection#"]'):
        e = _cf_decode(a["href"].split("#")[-1]).lower()
        if "@" in e:
            found[e] = a.parent.get_text(" ", strip=True)[:200]
    for m in re.finditer(r'"email"\s*:\s*"([^"]+@[^"]+)"', html):  # JSON-LD / schema.org
        found.setdefault(m.group(1).lower().replace("mailto:", ""), "organization contact")
    for a in soup.select('a[href^="mailto:"]'):
        e = a["href"][7:].split("?")[0].strip().lower()
        found[e] = a.parent.get_text(" ", strip=True)[:200]
    text = soup.get_text(" ", strip=True)
    text = re.sub(r"\s*[\[\(\{]\s*at\s*[\]\)\}]\s*", "@", text, flags=re.I)
    text = re.sub(r"\s*[\[\(\{]\s*dot\s*[\]\)\}]\s*", ".", text, flags=re.I)
    for m in EMAIL_RE.finditer(text):
        e = m.group(0).lower().rstrip(".")
        found.setdefault(e, text[max(0, m.start() - 100): m.end() + 100])
    return {e: c for e, c in found.items() if e.endswith("@" + domain) or e.endswith("." + domain)}


PAGE_HINT = re.compile(r"career|jobs?\b|join|hiring|work-with|contact|about|team|people|culture|talent|recruit|hr\b", re.I)


def _candidate_pages(domain):
    """Homepage links + sitemap URLs that look like careers/contact/about/team pages, plus common paths."""
    pages, base = [], None
    for b in (f"https://{domain}", f"https://www.{domain}"):
        r = get(b, timeout=12)
        if r:
            base, home = r.url.rstrip("/"), r
            break
    if not base:
        return []
    pages.append((base, home))
    soup = BeautifulSoup(home.text, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("/"):
            href = base + href
        if domain in href and (PAGE_HINT.search(href) or PAGE_HINT.search(a.get_text(" ", strip=True))):
            links.append(href.split("#")[0])
    sm = get(f"{base}/sitemap.xml", timeout=10)
    if sm:
        links += [u for u in re.findall(r"<loc>([^<]+)</loc>", sm.text)[:3000] if PAGE_HINT.search(u.split(domain)[-1])]
    links += [f"{base}/{p}" for p in F["pages"] if p]
    seen = {base}
    for u in links:
        u = u.rstrip("/")
        if u not in seen and not re.search(r"\.(pdf|jpg|png|zip)$|/blog/|/news/|/\d{4}/", u, re.I):
            seen.add(u)
            pages.append((u, None))
    return pages[: F.get("max_pages", 12)]


def crawl_site(domain):
    found = {}
    for url, resp in _candidate_pages(domain):
        r = resp or get(url, timeout=12)
        if r and "text/html" in r.headers.get("content-type", ""):
            for e, ctx in _emails_in(r.text, domain).items():
                found[e] = max(found.get(e, 0), score(e, ctx + " " + url))
        if any(v >= 90 for v in found.values()):
            break  # already have a dedicated HR/careers address
        sleep()
    return found


def search_web(domain, name):
    found = {}
    for q in (f'"@{domain}" recruiter OR "talent acquisition" OR HR OR careers',
              f'"{name}" HR email "@{domain}"'):
        for url, title in ddg(q, 10):
            r = get(url, timeout=10)
            if r:
                for e, ctx in _emails_in(r.text, domain).items():
                    found[e] = max(found.get(e, 0), score(e, ctx + " " + title) - 5)
            sleep()
    return found


def smtp_exists(email):
    """Optional mailbox check. Most cloud/home networks block port 25: returns None then."""
    if not F.get("smtp_verify"):
        return None
    hosts = mx(email.split("@")[1])
    if not hosts:
        return False
    try:
        with smtplib.SMTP(hosts[0], 25, timeout=10) as s:
            s.helo("mail.example.org")
            s.mail("check@example.org")
            code, _ = s.rcpt(email)
            fake = "".join(random.choices(string.ascii_lowercase, k=12)) + "@" + email.split("@")[1]
            code_fake, _ = s.rcpt(fake)
            if code_fake == 250:
                return None  # catch-all: can't tell
            return code == 250
    except (OSError, smtplib.SMTPException, socket.timeout):
        return None


def find_for(company):
    domain = company["domain"]
    if not mx(domain):
        return {}
    found = crawl_site(domain)
    if F.get("use_search", True) and not any(s >= 75 for s in found.values()):
        for e, s in search_web(domain, company["name"]).items():
            found[e] = max(found.get(e, 0), s)
    found = {e: s for e, s in found.items() if s >= 50}
    for e in list(found):
        ok = smtp_exists(e)
        if ok is False:
            found.pop(e)
        elif ok:
            found[e] = min(100, found[e] + 10)
    if not found and F.get("generic_fallback", True):
        for g in GENERIC:
            e = f"{g}@{domain}"
            ok = smtp_exists(e)
            if ok:
                found[e] = 70
                break
            if ok is None and g == "careers":
                found[e] = 55  # unverified best guess; bounce monitor guards this
    return found


def tick(n=3):
    """Search emails for the next `n` new companies."""
    with db.conn() as c:
        rows = c.execute("SELECT * FROM companies WHERE status='new' ORDER BY "
                         "CASE WHEN city LIKE '%India%' OR city LIKE '%United Kingdom%' OR city LIKE '%Germany%' OR city LIKE '%Australia%' "
            "OR city LIKE '%New Zealand%' OR domain LIKE '%.in' OR domain LIKE '%.uk' OR domain LIKE '%.de' OR domain LIKE '%.au' OR domain LIKE '%.nz' THEN 0 ELSE 1 END, "
            "CASE WHEN source LIKE 'ats:%' THEN 0 ELSE 1 END, id LIMIT ?", (n,)).fetchall()
    for co in rows:
        try:
            found = find_for(co)
        except Exception as e:
            db.log("error", f"finder {co['domain']}: {e}")
            found = {}
        best = sorted(found.items(), key=lambda x: -x[1])[: CFG["sending"].get("max_per_company", 2)]
        with db.conn() as c:
            for e, s in best:
                c.execute("INSERT OR IGNORE INTO contacts(company_id,email,source,confidence,created_at) VALUES(?,?,?,?,?)",
                          (co["id"], e, "crawl", s, db.now()))
            c.execute("UPDATE companies SET status=?, searched_at=? WHERE id=?",
                      ("ready" if best else "no_email", db.now(), co["id"]))
        db.log("finder", f"{co['domain']}: {', '.join(f'{e}({s})' for e, s in best) or 'none found'}")


def _save(co, found):
    best = sorted(found.items(), key=lambda x: -x[1])[: CFG["sending"].get("max_per_company", 2)]
    with db.conn() as c:
        for e, s in best:
            c.execute("INSERT OR IGNORE INTO contacts(company_id,email,source,confidence,created_at) VALUES(?,?,?,?,?)",
                      (co["id"], e, "crawl", s, db.now()))
        c.execute("UPDATE companies SET status=?, searched_at=? WHERE id=?",
                  ("ready" if best else "no_email", db.now(), co["id"]))
    db.log("finder", f"{co['domain']}: {', '.join(f'{e}({s})' for e, s in best) or 'none found'}")
    return bool(best)


def run_parallel(deadline, workers=16):
    """Crawl many companies at once (each worker hits a different site, so it's still polite).
    Stops taking new companies at `deadline` (time.time() value). Returns (searched, found)."""
    import threading, time as _t
    lock = threading.Lock()
    with db.conn() as c:
        queue = [dict(r) for r in c.execute(
            "SELECT * FROM companies WHERE status='new' ORDER BY "
            "CASE WHEN city LIKE '%India%' OR city LIKE '%United Kingdom%' OR city LIKE '%Germany%' OR city LIKE '%Australia%' "
            "OR city LIKE '%New Zealand%' OR domain LIKE '%.in' OR domain LIKE '%.uk' OR domain LIKE '%.de' OR domain LIKE '%.au' OR domain LIKE '%.nz' THEN 0 ELSE 1 END, "
            "CASE WHEN source LIKE 'ats:%' THEN 0 ELSE 1 END, id LIMIT 2000").fetchall()]
    stats = [0, 0]

    def work():
        while _t.time() < deadline:
            with lock:
                if not queue:
                    return
                co = queue.pop(0)
            try:
                found = find_for(co)
            except Exception as e:
                db.log("error", f"finder {co['domain']}: {e}")
                found = {}
            ok = _save(co, found)
            with lock:
                stats[0] += 1
                stats[1] += ok

    ts = [threading.Thread(target=work, daemon=True) for _ in range(workers)]
    for t in ts:
        t.start()
    return ts, stats
