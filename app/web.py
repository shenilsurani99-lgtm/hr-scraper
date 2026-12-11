"""Polite HTTP + free DuckDuckGo HTML search + DNS helpers."""
import random, re, time, urllib.parse
import requests
import dns.resolver
from .config import UA, CFG

S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})

AGGREGATORS = {
    "linkedin.com", "naukri.com", "indeed.com", "indeed.co.in", "glassdoor.com", "glassdoor.co.in",
    "monster.com", "foundit.in", "shine.com", "timesjobs.com", "instahyre.com", "wellfound.com",
    "angel.co", "ziprecruiter.com", "simplyhired.com", "cutshort.io", "hirist.tech", "iimjobs.com",
    "facebook.com", "twitter.com", "x.com", "youtube.com", "wikipedia.org", "reddit.com",
    "quora.com", "medium.com", "github.com", "crunchbase.com", "ambitionbox.com", "google.com",
    "duckduckgo.com", "bing.com", "lever.co", "greenhouse.io", "ashbyhq.com", "workable.com",
    "builtin.com", "remoteok.com", "weworkremotely.com", "remotive.com", "dice.com", "apna.co",
    "instagram.com", "stackoverflow.com", "jooble.org", "careerbuilder.com", "workday.com",
    "myworkdayjobs.com", "smartrecruiters.com", "bamboohr.com", "zoho.com", "freshteam.com",
    "arbeitnow.com", "himalayas.app", "remotive.com", "remoteok.io", "ycombinator.com", "workatastartup.com",
    "coursehero.com", "microsoft.com", "apple.com", "amazon.com", "pinterest.com", "tiktok.com", "otta.com",
    "jobs.ashbyhq.com", "recruitee.com", "teamtailor.com", "breezy.hr", "jazzhr.com", "jobvite.com", "icims.com",
    "ycombinator.com", "news.ycombinator.com", "hn.algolia.com", "notion.site", "google.com", "forms.gle",
}


def is_aggregator(domain):
    d = domain.lower()
    if any(d == a or d.endswith("." + a) for a in AGGREGATORS):
        return True
    # country variants of job boards, e.g. arbeitnow.co.uk / arbeitnow.fr
    return any(d.split(".")[0] == a.split(".")[0] for a in ("arbeitnow.com", "himalayas.app", "remoteok.com",
                                                           "remotive.com", "indeed.com", "glassdoor.com", "naukri.com"))


def get(url, timeout=15, **kw):
    try:
        r = S.get(url, timeout=timeout, allow_redirects=True, **kw)
        if r.status_code == 200:
            return r
    except requests.RequestException:
        pass
    return None


def sleep():
    d = CFG["finder"].get("request_delay_sec", 3)
    time.sleep(d + random.random() * d)


def _parse_ddg(html):
    out = []
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*class="(?:result__a|result-link)"[^>]*>(.*?)</a>|'
                         r'<a[^>]+class="(?:result__a|result-link)"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
        href, title = (m.group(1) or m.group(3)), re.sub("<.*?>", "", m.group(2) or m.group(4) or "").strip()
        if "uddg=" in href:
            href = urllib.parse.unquote(href.split("uddg=")[1].split("&")[0])
        if href.startswith("http"):
            out.append((href, title))
    return out


def _parse_generic(html, skip):
    out = []
    for m in re.finditer(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', html, re.S):
        href, title = m.group(1), re.sub("<.*?>", "", m.group(2)).strip()
        if not any(x in href for x in skip) and title:
            out.append((href.replace("&amp;", "&"), title))
    return out


def _bing_url(href):
    # Bing wraps results as bing.com/ck/a?...&u=a1<base64url>
    m = re.search(r"[?&]u=a1([^&]+)", href)
    if m:
        import base64
        try:
            return base64.urlsafe_b64decode(m.group(1) + "==").decode()
        except Exception:
            return href
    return href


ENGINES = [
    ("ddg", lambda q: S.post("https://html.duckduckgo.com/html/", data={"q": q}, timeout=20), _parse_ddg),
    ("ddg-lite", lambda q: S.post("https://lite.duckduckgo.com/lite/", data={"q": q}, timeout=20), _parse_ddg),
    ("mojeek", lambda q: S.get("https://www.mojeek.com/search", params={"q": q}, timeout=20),
     lambda h: _parse_generic(h, ("mojeek.com",))),
    ("bing", lambda q: S.get("https://www.bing.com/search", params={"q": q, "count": 30}, timeout=20),
     lambda h: [(_bing_url(u), t) for u, t in _parse_generic(h, ("microsoft.com", "bing.com/search", "go.microsoft"))
                if "bing.com" not in u or "/ck/a" in u]),
]
_blocked = {}


def search(query, max_results=30):
    """Free web search across several engines; skips any engine that starts blocking us."""
    for name, fetch, parse in ENGINES:
        if _blocked.get(name, 0) > time.time():
            continue
        try:
            r = fetch(query)
            blocked = r.status_code != 200 or re.search(r"captcha|anomaly|unusual traffic|are you a robot", r.text[:20000], re.I)
            res = [] if blocked else parse(r.text)
        except requests.RequestException:
            blocked, res = True, []
        if blocked:
            _blocked[name] = time.time() + 1800  # rest a blocked engine for 30 min, try the next one
            continue
        return res[:max_results]  # engine answered (possibly with zero results)
    return []


ddg = search  # backwards compatible name


def root_domain(url_or_host):
    host = urllib.parse.urlparse(url_or_host).netloc if "//" in url_or_host else url_or_host
    host = host.lower().split(":")[0].removeprefix("www.")
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac", "gov") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


_mx_cache = {}


def mx(domain):
    if domain in _mx_cache:
        return _mx_cache[domain]
    try:
        ans = dns.resolver.resolve(domain, "MX", lifetime=8)
        hosts = sorted((r.preference, str(r.exchange).rstrip(".")) for r in ans)
        res = [h for _, h in hosts]
    except Exception:
        res = []
    _mx_cache[domain] = res
    return res
