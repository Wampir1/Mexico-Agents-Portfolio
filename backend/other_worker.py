"""Durable Other-only worker; never reads or writes other sections' jobs."""
import logging
import threading
import time

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from backend import site_access
from backend.other import generate_other, initialize_other
from backend.other_auth import initialize_other_auth
from backend.db import connect
from backend.generation import GenerationCancelled, GenerationError

INTERRUPTED = "Обработка прервана. Нажмите «Создать текст», чтобы начать заново."
VALID_SESSION = "EXISTS (SELECT 1 FROM other_sessions s WHERE s.token_hash=other_jobs.session_hash AND s.expires_at>clock_timestamp())"
SESSION_VERSION = "(SELECT s.credential_version FROM other_sessions s WHERE s.token_hash=other_jobs.session_hash)"


def valid_credential(row):
    try:
        site_access.validate_session(row)
        return True
    except HTTPException:
        return False


def claim():
    current = site_access.load()
    with connect() as db:
        db.execute(f"""UPDATE other_jobs SET status='failed',phase='Задание прервано',error=%s,
            lease_until=NULL,updated_at=clock_timestamp() WHERE status IN ('queued','running')
            AND ((status='running' AND (lease_until IS NULL OR lease_until<=clock_timestamp())) OR NOT {VALID_SESSION}
                 OR COALESCE({SESSION_VERSION},'!')<>%s)""", (INTERRUPTED, current.version))
        return db.execute(f"""UPDATE other_jobs SET status='running',phase='Пишу текст',
            lease_until=clock_timestamp()+interval '30 seconds',updated_at=clock_timestamp()
            WHERE id=(SELECT id FROM other_jobs WHERE status='queued' AND {VALID_SESSION} AND {SESSION_VERSION}=%s
                ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *""", (current.version,)).fetchone()


def lock_active(db, job_id):
    if not db.execute("SELECT id FROM other_jobs WHERE id=%s FOR UPDATE", (job_id,)).fetchone():
        return False
    row = db.execute(f"""SELECT status,lease_until>clock_timestamp() AS valid,{VALID_SESSION} AS session_valid,
        {SESSION_VERSION} AS credential_version
        FROM other_jobs WHERE id=%s""", (job_id,)).fetchone()
    return bool(row and row["status"] == "running" and row["valid"] and row["session_valid"] and valid_credential(row))


def progress(job_id, phase="Пишу текст"):
    with connect() as db:
        if not lock_active(db, job_id):
            return False
        return db.execute(f"""UPDATE other_jobs SET phase=%s,updated_at=clock_timestamp(),
            lease_until=clock_timestamp()+interval '30 seconds' WHERE id=%s
            AND status='running' AND lease_until>clock_timestamp() AND {VALID_SESSION} RETURNING id""",
            (phase, job_id)).fetchone() is not None


class Lease:
    def __init__(self, job_id):
        self.job_id = job_id
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.phase = "Пишу текст"
        self.phase_lock = threading.Lock()
        self.thread = threading.Thread(target=self.renew, daemon=True)

    def active(self):
        with self.phase_lock:
            return not self.lost.is_set() and progress(self.job_id, self.phase)

    def set_phase(self, phase):
        with self.phase_lock:
            self.phase = phase
            return not self.lost.is_set() and progress(self.job_id, self.phase)

    def renew(self):
        while not self.stop.wait(5):
            try:
                if not self.active():
                    self.lost.set()
                    return
            except Exception:
                self.lost.set()
                return

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop.set()
        self.thread.join(timeout=6)


def finish(job_id, *, result=None, error=None, metadata=None):
    with connect() as db:
        if not lock_active(db, job_id):
            return False
        original_lease = db.execute("SELECT lease_until FROM other_jobs WHERE id=%s", (job_id,)).fetchone()["lease_until"]
        status, phase = ("succeeded", "Текст готов") if result else ("failed", "Не удалось создать текст")
        row = db.execute(f"""UPDATE other_jobs SET status=%s,phase=%s,error=%s,html=%s,text=%s,
            metadata=%s,lease_until=NULL,updated_at=clock_timestamp() WHERE id=%s
            AND status='running' AND lease_until>clock_timestamp() AND {VALID_SESSION} RETURNING id""",
            (status, phase, error, result["html"] if result else "", result["text"] if result else "",
             Jsonb(result["metadata"] if result else metadata or {}), job_id)).fetchone()
        if row is None:
            return False
        # UPDATE eligibility is evaluated before triggers/storage work. Preserve
        # the old lease and check the wall clock again after the write, before
        # committing, so a slow write cannot publish after lease/session expiry.
        guard = db.execute(f"""SELECT %s>clock_timestamp() AND {VALID_SESSION} AS valid,
            {SESSION_VERSION} AS credential_version
            FROM other_jobs WHERE id=%s AND status=%s""", (original_lease, job_id, status)).fetchone()
        if not guard or not guard["valid"] or not valid_credential(guard):
            db.rollback()
            return False
        return True


def execute(job):
    with Lease(job["id"]) as lease:
        try:
            result = generate_other(job["source"], still_active=lease.active, on_progress=lease.set_phase)
        except GenerationCancelled:
            return
        except GenerationError as exc:
            if not lease.lost.is_set():
                finish(job["id"], error=str(exc), metadata=exc.metadata)
            return
        if not lease.lost.is_set():
            finish(job["id"], result=result)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    initialize_other_auth()
    initialize_other()
    logging.info("Other worker ready")
    while True:
        job = None
        try:
            job = claim()
            if job:
                execute(job)
            else:
                time.sleep(0.5)
        except Exception:
            logging.error("Other worker operation failed; details suppressed")
            if job:
                try:
                    finish(job["id"], error=INTERRUPTED)
                except Exception:
                    pass
            time.sleep(2)


if __name__ == "__main__":
    main()
