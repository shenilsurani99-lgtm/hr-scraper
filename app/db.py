import sqlite3, datetime as dt
from contextlib import contextmanager
from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies(
  id INTEGER PRIMARY KEY, name TEXT, domain TEXT UNIQUE, city TEXT, industry TEXT,
  source TEXT, ats TEXT, ats_slug TEXT, matched_role TEXT, job_url TEXT,
  status TEXT DEFAULT 'new',          -- new|searched|no_email|ready|contacted|done|skip
  created_at TEXT, searched_at TEXT);
CREATE TABLE IF NOT EXISTS contacts(
  id INTEGER PRIMARY KEY, company_id INTEGER, email TEXT UNIQUE, name TEXT,
  source TEXT, confidence INTEGER, status TEXT DEFAULT 'new', -- new|sent|followed|replied|bounced|unsub
  created_at TEXT);
CREATE TABLE IF NOT EXISTS emails(
  id INTEGER PRIMARY KEY, contact_id INTEGER, kind TEXT, subject TEXT, body TEXT,
  message_id TEXT, sent_at TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS queries(
  q TEXT PRIMARY KEY, source TEXT, last_run TEXT, hits INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS suppress(email TEXT PRIMARY KEY, reason TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, at TEXT, kind TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""


def now():
    return dt.datetime.utcnow().isoformat(timespec="seconds")


@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init():
    with conn() as c:
        c.executescript(SCHEMA)


def log(kind, msg):
    print(f"[{kind}] {msg}", flush=True)
    with conn() as c:
        c.execute("INSERT INTO events(at,kind,msg) VALUES(?,?,?)", (now(), kind, str(msg)[:500]))


def kv_get(k, default=None):
    with conn() as c:
        r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default


def kv_set(k, v):
    with conn() as c:
        c.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def add_company(name, domain, source, **kw):
    domain = (domain or "").lower().strip().removeprefix("www.")
    if not domain or "." not in domain:
        return False
    with conn() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO companies(name,domain,city,industry,source,ats,ats_slug,matched_role,job_url,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (name, domain, kw.get("city"), kw.get("industry"), source, kw.get("ats"), kw.get("ats_slug"),
             kw.get("matched_role"), kw.get("job_url"), now()))
        return cur.rowcount > 0


FREE_MAIL = ("gmail.com", "googlemail.com", "yahoo.", "hotmail.", "outlook.com", "live.com", "icloud.com", "me.com",
             "protonmail.", "proton.me", "aol.com", "gmx.", "zoho.com", "yandex.", "mail.com", "hey.com", "fastmail.")


import re as _re
# Universities, schools, government and military: not companies.
NOT_COMPANY = _re.compile(r"(\.edu|\.ac\.[a-z]{2}|\.edu\.[a-z]{2}|\.gov|\.gov\.[a-z]{2}|\.mil|\.nic\.in|\.k12\.[a-z.]+|\.sch\.[a-z]{2})$"
                         r"|(^|\.)(univ|university|college|school)[a-z-]*\.", _re.I)


def cleanup():
    """Remove contacts that must never be emailed: job seekers, personal mailboxes, job-board domains."""
    from .web import is_aggregator
    with conn() as c:
        if not c.execute("SELECT v FROM kv WHERE k='hn_purged_v2'").fetchone():
            # One-time: early Hacker News imports mixed in job seekers. Drop every unsent HN contact and
            # re-import from the "Who is hiring?" thread only (already-emailed people are kept for history).
            ids = [r[0] for r in c.execute("SELECT id FROM companies WHERE source='hn-hiring' AND id NOT IN "
                                           "(SELECT company_id FROM contacts WHERE status!='new')")]
            if ids:
                q = ",".join("?" * len(ids))
                c.execute(f"DELETE FROM contacts WHERE company_id IN ({q})", ids)
                c.execute(f"DELETE FROM companies WHERE id IN ({q})", ids)
            c.execute("DELETE FROM kv WHERE k='api_hn'")
            c.execute("INSERT INTO kv(k,v) VALUES('hn_purged_v2','1')")
        bad_co = [r[0] for r in c.execute(
            "SELECT id FROM companies WHERE name LIKE 'Location:%' OR name LIKE '%Willing to relocate%' "
            "OR name LIKE 'Remote:%' OR name LIKE '%SEEKING WORK%' OR name LIKE '%Technologies:%' "
            "OR name LIKE '%University%' OR name LIKE '%College%' OR name LIKE '%School of%' OR name LIKE '%Government%'")]
        for cid, dom in c.execute("SELECT id, domain FROM companies WHERE status!='skip'").fetchall():
            if is_aggregator(dom) or NOT_COMPANY.search(dom or ""):
                bad_co.append(cid)
        n1 = 0
        if bad_co:
            q = ",".join("?" * len(bad_co))
            c.execute(f"UPDATE companies SET status='skip' WHERE id IN ({q})", bad_co)
            n1 = c.execute(f"UPDATE contacts SET status='unsub' WHERE status='new' AND company_id IN ({q})", bad_co).rowcount
        n2 = 0
        for cid, email in c.execute("SELECT id, email FROM contacts WHERE status='new'").fetchall():
            dom = email.split("@")[-1]
            if any(dom.startswith(f) or dom == f for f in FREE_MAIL) or NOT_COMPANY.search(dom):
                c.execute("UPDATE contacts SET status='unsub' WHERE id=?", (cid,))
                n2 += 1
    if n1 or n2:
        log("cleanup", f"removed {n1} job-seeker/job-board contacts and {n2} personal mailboxes from the send queue")
