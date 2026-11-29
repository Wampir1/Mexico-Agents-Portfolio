"""Initialize local database and editor credentials outside the tracked tree."""

from getpass import getpass
from pathlib import Path
import secrets

from backend.security import password_hash


def main():
    directory = Path(".local/secrets")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    account = directory / "app_password_hash"
    database = directory / "database_password"
    if account.exists() and database.exists():
        print("Local credentials already exist.")
        return

    if not account.exists():
        password = getpass("Choose a password for the local editor (at least 12 characters): ")
        if len(password) < 12 or getpass("Confirm the password: ") != password:
            raise SystemExit("Enter matching passwords of at least 12 characters.")
        # The non-root application reads each file through a Compose bind mount.
        # The parent directory stays private on the host.
        with account.open("x", encoding="utf-8") as stream:
            stream.write(password_hash(password) + "\n")
        account.chmod(0o644)

    if not database.exists():
        with database.open("x", encoding="utf-8") as stream:
            stream.write(secrets.token_urlsafe(32) + "\n")
        database.chmod(0o644)
    print("Local credentials initialized. Sign in as editor.")


if __name__ == "__main__":
    main()
