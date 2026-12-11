import os, yaml
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)


def _load_env():
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


_load_env()
_cfg_file = ROOT / "config.yaml"
if not _cfg_file.exists():
    _cfg_file = ROOT / "config.example.yaml"
CFG = yaml.safe_load(_cfg_file.read_text())

GMAIL = os.environ.get("GMAIL_ADDRESS", "")
GMAIL_PW = os.environ.get("GMAIL_APP_PASSWORD", "")
DB_PATH = os.environ.get("DB_PATH", str(DATA / "mailer.db"))
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
