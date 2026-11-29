import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


def connect():
    return psycopg.connect(
        host=os.getenv("DATABASE_HOST", "db"), dbname=os.getenv("DATABASE_NAME", "mexico_agents"),
        user=os.getenv("DATABASE_USER", "mexico_agents"),
        password=Path(os.getenv("DATABASE_PASSWORD_FILE", "/run/secrets/database_password")).read_text().strip(),
        connect_timeout=5, options="-c statement_timeout=10000 -c lock_timeout=5000", row_factory=dict_row,
    )


def initialize():
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(20642102)")
        db.execute(Path(__file__).with_name("schema.sql").read_text())
