"""Durable search and combined generation with renewable leases."""
import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from psycopg.types.json import Jsonb
from backend.db import connect, initialize
from backend.selection import SearchError, select_cards
from backend.sources import collect_sources
from backend.generation import generate_articles, GenerationError, GenerationCancelled
from backend.article_output import article_output
from backend.guest import GUEST_MODE, access_open, lifecycle, lease_sql, commit_allowed

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
PHASES = ["Изучаю ленты RSS", "Выбираю самые важные материалы", "Готовлю резюме"]
INTERRUPTED = "Обработка прервана. Запустите действие ещё раз."


def claim():
    if not access_open():
        return None
    with connect() as db:
        db.execute("UPDATE jobs SET status='failed',phase='Задание прервано',error=%s,updated_at=clock_timestamp(),lease_until=NULL WHERE status='running' AND lease_until<clock_timestamp()", (INTERRUPTED,))
        return db.execute("""UPDATE jobs SET status='running',lease_until=clock_timestamp()+interval '30 seconds',updated_at=clock_timestamp()
            WHERE id=(SELECT id FROM jobs WHERE status='queued' ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
            RETURNING *""".replace("clock_timestamp()+interval '30 seconds'", lease_sql())).fetchone()


def lock_active(db, job_id):
    if not access_open():
        return False
    # Lock acquisition can outlast the lease. Check the wall clock in a separate
    # statement after acquiring the lock, not transaction-start now().
    if not db.execute("SELECT id FROM jobs WHERE id=%s FOR UPDATE", (job_id,)).fetchone():
        return False
    current = db.execute("SELECT status,lease_until>clock_timestamp() AS valid FROM jobs WHERE id=%s", (job_id,)).fetchone()
    return bool(current and current["status"] == "running" and current["valid"])


def progress(job_id, phase):
    with connect() as db:
        if not lock_active(db, job_id):
            return False
        return db.execute("""UPDATE jobs SET phase=%s,updated_at=clock_timestamp(),lease_until=clock_timestamp()+interval '30 seconds',
            events=events || %s WHERE id=%s AND status='running' AND lease_until>clock_timestamp() RETURNING id""".replace("clock_timestamp()+interval '30 seconds'", lease_sql()),
            (phase, Jsonb([{"phase": phase, "at": datetime.now(timezone.utc).isoformat()}]), job_id)).fetchone() is not None


class Lease:
    def __init__(self, job_id):
        self.job_id = job_id
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(target=self.renew, daemon=True)

    def renew(self):
        while not self.stop.wait(5):
            try:
                with connect() as db:
                    row = db.execute("""UPDATE jobs SET lease_until=clock_timestamp()+interval '30 seconds',updated_at=clock_timestamp()
                        WHERE id=%s AND status='running' AND lease_until>clock_timestamp() RETURNING id""".replace("clock_timestamp()+interval '30 seconds'", lease_sql()), (self.job_id,)).fetchone() if lock_active(db, self.job_id) else None
                if not row:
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


def execute(job):
    if job["kind"] == "generate":
        return execute_generation(job)
    if job["kind"] != "search":
        raise SearchError("Неизвестный тип задания.")
    started = job["created_at"].astimezone(timezone.utc)
    config = json.loads(Path("config/rss-feeds.json").read_text(encoding="utf-8"))
    if config["lookback_hours"] != 8 or config["max_results"] != 3 or len([f for f in config["feeds"] if f["enabled"]]) != 15:
        raise SearchError("Конфигурация RSS не соответствует согласованным условиям.")
    with Lease(job["id"]) as lease:
        if not progress(job["id"], PHASES[0]):
            return
        with connect() as db:
            if not lock_active(db, job["id"]):
                return
            db.execute("INSERT INTO search_runs(job_id,started_at,window_start) VALUES (%s,%s,%s)", (job["id"], started, started - timedelta(hours=8)))
            db.execute("UPDATE workspace SET search_job_id=%s WHERE id=1 AND current_job_id=%s", (job["id"], job["id"]))
        async def collect():
            if GUEST_MODE:
                remaining = max(0, (lifecycle() - datetime.now(timezone.utc)).total_seconds()) if lifecycle() else 0
                return await asyncio.wait_for(collect_sources(started, config), timeout=remaining)
            return await collect_sources(started, config)
        audit = asyncio.run(collect())
        if lease.lost.is_set() or not access_open():
            return
        # Persist read originals and skip/feed reasons BEFORE any paid model call.
        with connect() as db:
            db.execute("UPDATE search_runs SET audit=%s,updated_at=now() WHERE job_id=%s", (Jsonb(audit), job["id"]))
        if not progress(job["id"], PHASES[1]):
            return
        if not any(f["status"] == "ok" for f in audit["feeds"]):
            raise SearchError("Все 15 лент недоступны. Подробности сохранены; запустите поиск позднее.")
        if not access_open():
            return
        result = select_cards(audit["articles"])
        if lease.lost.is_set() or not progress(job["id"], PHASES[2]):
            return
        with connect() as db:
            if not lock_active(db, job["id"]):
                return
            db.execute("UPDATE search_runs SET selection=%s,updated_at=now() WHERE job_id=%s", (Jsonb(result), job["id"]))
            db.execute("UPDATE workspace SET cards=%s,selected_id=NULL,results='{}',updated_at=now() WHERE id=1 AND current_job_id=%s", (Jsonb(result["cards"]), job["id"]))
            phase = "Поиск завершён" if result["cards"] else "Подходящих материалов нет"
            if lease.lost.is_set() or not db.execute("UPDATE jobs SET status='succeeded',phase=%s,updated_at=clock_timestamp(),lease_until=NULL WHERE id=%s AND status='running' AND lease_until>clock_timestamp() RETURNING id", (phase, job["id"])).fetchone():
                db.rollback()
            elif not commit_allowed(db):
                db.rollback()


def execute_generation(job):
    payload = job['payload']
    with Lease(job['id']) as lease:
        if not progress(job['id'], 'Готовлю исходный материал'):
            return
        with connect() as db:
            run = db.execute('SELECT audit,selection FROM search_runs WHERE job_id=%s', (payload['search_job_id'],)).fetchone()
            card = next((c for c in run['selection'].get('cards', []) if c['id'] == payload['card_id']), None) if run else None
            source = next((a for a in run['audit'].get('articles', []) if a['id'] == payload['card_id']), None) if run else None
            if not card or not source or not source.get('text', '').strip() or source['url'] != card['url']:
                raise SearchError('Сохранённый оригинал не найден. Запустите новый поиск.')
            db.execute('INSERT INTO generation_runs(job_id,search_job_id,source_id,source_url) VALUES (%s,%s,%s,%s)',
                       (job['id'], payload['search_job_id'], source['id'], source['url']))

        def active():
            return not lease.lost.is_set() and progress(job['id'], 'Пишу статью и перевод')

        try:
            result = generate_articles(source, still_active=active)
        except GenerationCancelled:
            return
        except GenerationError as exc:
            if lease.lost.is_set():
                return
            with connect() as db:
                if not lock_active(db, job['id']):
                    return
                db.execute('UPDATE generation_runs SET metadata=%s,updated_at=now() WHERE job_id=%s', (Jsonb(exc.metadata), job['id']))
                if lease.lost.is_set() or not db.execute("UPDATE jobs SET status='failed',phase='Не удалось завершить задание',error=%s,lease_until=NULL,updated_at=clock_timestamp() WHERE id=%s AND status='running' AND lease_until>clock_timestamp() RETURNING id", (str(exc), job['id'])).fetchone():
                    db.rollback()
            return
        if lease.lost.is_set() or not progress(job['id'], 'Сохраняю результат'):
            return
        articles = {lang: article_output(result[lang], source) for lang in ('en', 'sp')}
        with connect() as db:
            if not lock_active(db, job['id']):
                return
            db.execute('UPDATE generation_runs SET metadata=%s,results=%s,updated_at=now() WHERE job_id=%s',
                       (Jsonb(result['metadata']), Jsonb(articles), job['id']))
            db.execute("UPDATE workspace SET results=%s,updated_at=now() WHERE id=1 AND selected_id=%s AND search_job_id=%s AND current_job_id=%s",
                       (Jsonb(articles), source['id'], payload['search_job_id'], job['id']))
            if lease.lost.is_set() or not db.execute("UPDATE jobs SET status='succeeded',phase='Материалы готовы',updated_at=clock_timestamp(),lease_until=NULL WHERE id=%s AND status='running' AND lease_until>clock_timestamp() RETURNING id", (job['id'],)).fetchone():
                db.rollback()
            elif not commit_allowed(db):
                db.rollback()


def main():
    initialize()
    logging.info("Live search and generation worker ready")
    while True:
        job = None
        try:
            job = claim()
            if job:
                execute(job)
            else:
                time.sleep(0.5)
        except Exception as exc:
            logging.error("Worker operation failed; details suppressed")
            if job:
                message = str(exc) if isinstance(exc, SearchError) else INTERRUPTED
                try:
                    with connect() as db:
                        if lock_active(db, job["id"]):
                            db.execute("UPDATE jobs SET status='failed',phase='Не удалось завершить задание',error=%s,lease_until=NULL,updated_at=clock_timestamp() WHERE id=%s AND status='running' AND lease_until>clock_timestamp() RETURNING id", (message, job["id"]))
                except Exception:
                    pass
            time.sleep(2)


if __name__ == "__main__":
    main()
