"""Erase only the isolated guest credentials and database after the deadline."""
import os
import time

from backend.db import connect
from backend.guest import ACCESS_DIR, GUEST_MODE, lifecycle
from datetime import datetime, timezone


def cleanup_once():
    if not GUEST_MODE or os.getenv("DATABASE_HOST") != "mexico-guest-db" or os.getenv("DATABASE_NAME") != "mexico_agents_guest":
        raise RuntimeError("Guest cleanup must never target the owner's database")
    deadline = lifecycle()
    if deadline and datetime.now(timezone.utc) < deadline:
        return False
    # Delete login/hash and one-time handoff even if PostgreSQL is unavailable.
    for path in (ACCESS_DIR / "credentials.json", ACCESS_DIR / "handoff.json"):
        path.unlink(missing_ok=True)
    with connect() as db:
        db.execute("TRUNCATE sessions,login_attempts,workspace,jobs,search_runs,generation_runs CASCADE")
        db.execute("INSERT INTO workspace(id) VALUES (1)")
    return True


def main():
    cleaned = False
    while True:
        try:
            if not cleaned:
                cleaned = cleanup_once()
        except Exception:
            # Never log credentials, SQL contents, or exception details.
            pass
        # Stay alive after deletion so Docker can reliably restart this service
        # after a daemon/host reboot. Never recreate a removed account.
        time.sleep(60 if cleaned else min(30, max(1, int(os.getenv("GUEST_CLEANUP_POLL_SECONDS", "30")))))


if __name__ == "__main__":
    main()
