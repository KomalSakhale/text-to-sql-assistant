"""Give someone who lost both the password and the recovery code a new code.

    uv run python scripts/new_recovery_code.py USERNAME            # the app on this computer
    uv run python scripts/new_recovery_code.py USERNAME --hosted   # the site that is online

Only for whoever runs the site. Make sure first that you are talking to the owner of the account:
with the code, "Forgot your password?" on the sign-in page accepts a new password.
"""

import argparse
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from app.accounts import Accounts  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.storage import Storage  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Make a new recovery code for an account.")
    parser.add_argument("username")
    parser.add_argument("--hosted", action="store_true", help="use the database in .env.hosted")
    options = parser.parse_args()
    url = get_settings().import_database_url.get_secret_value()
    if options.hosted:
        url = dotenv_values(ROOT / ".env.hosted").get("IMPORT_DATABASE_URL") or ""
        if not url:
            print("There is no .env.hosted. See docs/guide.md, Put it online.")
            return 1
    with Storage(url, wait_seconds=30) as storage:
        code = Accounts(storage).replace_recovery_code(options.username.strip().lower())
    print(f"Recovery code: {code}" if code else "There is no account with that name.")
    return 0 if code else 1


if __name__ == "__main__":
    sys.exit(main())
