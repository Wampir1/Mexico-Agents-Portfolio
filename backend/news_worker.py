"""Durable News-only worker; never reads or writes Mexico workspaces/jobs."""
import logging
import threading
import time

from psycopg.types.json import Jsonb

from backend.news import generate_news, initialize_news
from backend.db import connect
from backend.generation import GenerationCancelled, GenerationError

INTERRUPTED = "Обработка прервана. Нажмите «Сгенерировать», чтобы начать заново."
VALID_SESSION = "EXISTS (SELECT 1 FROM news_sessions s WHERE s.token_hash=news_jobs.session_hash AND s.expires_at>clock_timestamp())"


def claim():
    with connect() as db:
        db.execute(f"""UPDATE news_jobs SET status='failed',phase='Задание прервано',error=%s,
            lease_until=NULL,updated_at=clock_timestamp() WHERE status IN ('queued','running')
            AND ((status='running' AND lease_until<clock_timestamp()) OR NOT {VALID_SESSION})""", (INTERRUPTED,))
        return db.execute(f"""UPDATE news_jobs SET status='running',phase='Пишу новости',
            lease_until=clock_timestamp()+interval '30 seconds',updated_at=clock_timestamp()
            WHERE id=(SELECT id FROM news_jobs WHERE status='queued' AND {VALID_SESSION}
                ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *""").fetchone()


def lock_active(db, job_id):
    if not db.execute("SELECT id FROM news_jobs WHERE id=%s FOR UPDATE", (job_id,)).fetchone():
        return False
    row = db.execute(f"""SELECT status,lease_until>clock_timestamp() AS valid,{VALID_SESSION} AS session_valid
        FROM news_jobs WHERE id=%s""", (job_id,)).fetchone()
    return bool(row and row["status"] == "running" and row["valid"] and row["session_valid"])


def progress(job_id, phase="Пишу новости"):
    with connect() as db:
        if not lock_active(db, job_id):
            return False
        return db.execute(f"""UPDATE news_jobs SET phase=%s,updated_at=clock_timestamp(),
            lease_until=clock_timestamp()+interval '30 seconds' WHERE id=%s
            AND status='running' AND lease_until>clock_timestamp() AND {VALID_SESSION} RETURNING id""",
            (phase, job_id)).fetchone() is not None


class Lease:
    def __init__(self, job_id):
        self.job_id = job_id
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.phase = "Пишу новости"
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
        original_lease = db.execute("SELECT lease_until FROM news_jobs WHERE id=%s", (job_id,)).fetchone()["lease_until"]
        status, phase = ("succeeded", "Новости готовы") if result else ("failed", "Не удалось создать новости")
        row = db.execute(f"""UPDATE news_jobs SET status=%s,phase=%s,error=%s,variants=%s,headlines=%s,
            metadata=%s,lease_until=NULL,updated_at=clock_timestamp() WHERE id=%s
            AND status='running' AND lease_until>clock_timestamp() AND {VALID_SESSION} RETURNING id""",
            (status, phase, error, Jsonb(result["variants"] if result else []), Jsonb(result["headlines"] if result else []),
             Jsonb(result["metadata"] if result else metadata or {}), job_id)).fetchone()
        if row is None:
            return False
        # UPDATE eligibility is evaluated before triggers/storage work. Preserve
        # the old lease and check the wall clock again after the write, before
        # committing, so a slow write cannot publish after lease/session expiry.
        guard = db.execute(f"""SELECT %s>clock_timestamp() AND {VALID_SESSION} AS valid
            FROM news_jobs WHERE id=%s AND status=%s""", (original_lease, job_id, status)).fetchone()
        if not guard or not guard["valid"]:
            db.rollback()
            return False
        return True


def execute(job):
    with Lease(job["id"]) as lease:
        try:
            result = generate_news(job["source"], still_active=lease.active, on_progress=lease.set_phase)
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
    initialize_news()
    logging.info("News worker ready")
    while True:
        job = None
        try:
            job = claim()
            if job:
                execute(job)
            else:
                time.sleep(0.5)
        except Exception:
            logging.error("News worker operation failed; details suppressed")
            if job:
                try:
                    finish(job["id"], error=INTERRUPTED)
                except Exception:
                    pass
            time.sleep(2)


if __name__ == "__main__":
    main()
