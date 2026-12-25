"""Create .env with a fresh random Fernet key for local development (stdlib only).

Does nothing if .env already exists, so an existing key is never replaced.
"""

import base64
import os
from pathlib import Path

env = Path(".env")
if not env.exists():
    key = base64.urlsafe_b64encode(os.urandom(32)).decode()
    env.write_text(f"LEDGERPAY_SECRETS_KEY={key}\n")
    print("created .env")
