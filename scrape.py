"""Public company & HR-email scraper. Runs back-to-back on GitHub Actions.

Only public company data lives here: company names, domains and the HR/careers
emails those companies publish. No sending, no inbox, no personal data.
Usage: python scrape.py [seconds]   (one chunk; the workflow loops and saves between chunks)
"""
import json, sys, time, threading
from app import db, discover, finder

BUDGET = int(sys.argv[1]) if len(sys.argv) > 1 else 900
WORKERS = 16
t0 = time.time()
end = t0 + BUDGET

db.init()
from app.web import get, mx
if not (get("https://example.com", timeout=10) and mx("gmail.com")):
    sys.exit("no internet/DNS on this runner, skipping so companies aren't wrongly marked")
db.cleanup()

def new_count():
    with db.conn() as c:
        return c.execute("SELECT COUNT(*) FROM companies WHERE status='new'").fetchone()[0]

# Discovery in its own thread so the queue never runs dry.
stop = threading.Event()

def discover_loop():
    while time.time() < end - 60 and not stop.is_set():
        if new_count() < 300:
            try:
                discover.tick(n_queries=2)
            except Exception as e:
                db.log("error", f"discover: {e}")
        else:
            stop.wait(20)

dt = threading.Thread(target=discover_loop, daemon=True)
dt.start()
searched = found = 0
while time.time() < end - 45:
    if not new_count():
        time.sleep(15)
        continue
    ts, st = finder.run_parallel(min(end - 45, time.time() + 240), WORKERS)
    for t in ts:
        t.join(timeout=max(1, end - time.time()))
    searched += st[0]; found += st[1]

stop.set()
dt.join(timeout=180)  # let discovery finish its write before we save

# Export for the private sender.
with db.conn() as c:
    rows = c.execute("""SELECT ct.email, ct.confidence, ct.source, ct.created_at, co.name, co.domain, co.source AS co_source, co.city
                        FROM contacts ct JOIN companies co ON co.id=ct.company_id
                        WHERE ct.status='new' AND co.status!='skip' ORDER BY ct.id""").fetchall()
    stats = {k: c.execute(q).fetchone()[0] for k, q in {
        "companies": "SELECT COUNT(*) FROM companies",
        "waiting_to_search": "SELECT COUNT(*) FROM companies WHERE status='new'",
        "no_email": "SELECT COUNT(*) FROM companies WHERE status='no_email'",
        "with_email": "SELECT COUNT(*) FROM companies WHERE status='ready'"}.items()}
json.dump({"updated": db.now(), "stats": stats, "contacts": [dict(r) for r in rows]},
          open("data/contacts.json", "w"), indent=0)
with db.conn() as c:
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)"); c.execute("PRAGMA journal_mode=DELETE")
print(f"chunk done: searched {searched}, found {found}, total emails {len(rows)}, stats {stats}")
