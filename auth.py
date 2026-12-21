"""One-time Google sign-in so the bot can read your channel's YouTube Analytics.

Opens a browser, you sign in with the account that owns the channel, and it writes token.json.
Run it on a computer with a browser, then copy token.json next to bot.py wherever the bot runs.

    python auth.py                       # reads client_secret.json from this folder
    python auth.py --client-secret path/to/client_secret.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from google_auth_oauthlib.flow import InstalledAppFlow

BASE_DIR = Path(__file__).resolve().parent
SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]


def main() -> None:
    load_dotenv(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--client-secret", default=str(BASE_DIR / "client_secret.json"))
    parser.add_argument("--out", default=os.environ.get("GOOGLE_TOKEN_FILE") or "token.json")
    parser.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening a browser")
    args = parser.parse_args()

    secret = Path(args.client_secret).expanduser()
    if not secret.exists():
        sys.exit(f"{secret} not found. Download it from Google Cloud Console (OAuth client ID, type Desktop app).")

    proxy = os.environ.get("PROXY", "").strip()
    if proxy:
        os.environ.setdefault("HTTPS_PROXY", proxy)

    flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=not args.no_browser, prompt="consent", access_type="offline")
    if not creds.refresh_token:
        sys.exit("Google returned no refresh token. Remove the app at https://myaccount.google.com/permissions and try again.")

    out = Path(args.out).expanduser()
    if not out.is_absolute():
        out = BASE_DIR / out
    out.write_text(
        json.dumps(
            {"client_id": creds.client_id, "client_secret": creds.client_secret, "refresh_token": creds.refresh_token},
            indent=2,
        )
    )
    out.chmod(0o600)
    print(f"Saved {out}. The bot will now include YouTube Analytics in its reports.")


if __name__ == "__main__":
    main()
