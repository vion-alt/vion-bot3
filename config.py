import os

# ---- Credentials (hardcoded as requested; env vars override if set) ----
OWNER_ID = int(os.getenv("OWNER_ID", "8978984075"))
BOT_TOKEN = os.getenv("BOT_TOKEN", "9119853060:AAHFHvznghCj7EykEPt8_8kjOhoSkokgRX8")

# Log bot: a second bot that posts events/errors to the owner and to users with /access
LOG_BOT_TOKEN = os.getenv("LOG_BOT_TOKEN", "9038957271:AAGSZtqBKD0-Kn6MoRgyqqMr2gBbUMCw4Sw")

# ---- Behaviour ----
DEFAULT_DELAY = 0.1      # seconds between replies
POLL_INTERVAL = 0.2      # seconds between Instagram inbox checks
MIN_DELAY = 0.0
SEND_WORKERS = 3         # parallel senders for !swipe / !attack (higher = faster, riskier)

# Where state/session live. On Railway/Docker point this at a persistent volume.
DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
os.makedirs(DATA_DIR, exist_ok=True)
STATE_FILE = os.path.join(DATA_DIR, "state.json")
ACCOUNTS_DIR = os.path.join(DATA_DIR, "accounts")
os.makedirs(ACCOUNTS_DIR, exist_ok=True)
