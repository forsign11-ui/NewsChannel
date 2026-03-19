import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any, Dict, List

from flask import Flask, render_template
from main_bot import NewsAnalysisBot


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
LOGGER = logging.getLogger("news-analysis-web")

DB_PATH = os.getenv("SQLITE_DB_PATH", "news_analysis.db")
AUTO_UPDATE_INTERVAL_SECONDS = int(os.getenv("AUTO_UPDATE_INTERVAL_SECONDS", "1800"))

app = Flask(__name__)
analysis_lock = threading.Lock()
background_worker_started = False


def get_db_connection() -> sqlite3.Connection:
    try:
        connection = sqlite3.connect(DB_PATH)
        connection.row_factory = sqlite3.Row
        return connection
    except sqlite3.Error as exc:
        LOGGER.exception("SQLite bağlantısı qurulmadı.")
        raise RuntimeError("Verilənlər bazasına qoşulmaq mümkün olmadı.") from exc


def ensure_database() -> None:
    try:
        with get_db_connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS analyses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    analysis_text TEXT NOT NULL,
                    articles_json TEXT NOT NULL
                )
                """
            )
            connection.commit()
    except Exception as exc:
        LOGGER.error("Database hazırlığı zamanı xəta: %s", exc)
        raise


def parse_articles(raw_json: str) -> List[Dict[str, Any]]:
    if not raw_json:
        return []

    try:
        payload = json.loads(raw_json)
        if isinstance(payload, list):
            return payload
    except (TypeError, ValueError) as exc:
        LOGGER.warning("articles_json parse olunmadı: %s", exc)
    return []


def format_timestamp(raw_value: str) -> str:
    if not raw_value:
        return "Tarix yoxdur"

    try:
        normalized = raw_value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        return parsed.strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return raw_value


def fetch_analyses() -> List[Dict[str, Any]]:
    ensure_database()

    try:
        with get_db_connection() as connection:
            rows = connection.execute(
                """
                SELECT id, created_at, analysis_text, articles_json
                FROM analyses
                ORDER BY datetime(created_at) DESC, id DESC
                """
            ).fetchall()
    except sqlite3.Error as exc:
        LOGGER.exception("Analizlər oxunmadı.")
        return []

    analyses: List[Dict[str, Any]] = []
    for row in rows:
        articles = parse_articles(row["articles_json"])
        analyses.append(
            {
                "id": row["id"],
                "created_at": format_timestamp(row["created_at"]),
                "analysis_text": row["analysis_text"],
                "articles": articles,
                "article_count": len(articles),
                "has_articles": len(articles) > 0,
            }
        )
    return analyses


def run_analysis_job() -> None:
    if not analysis_lock.acquire(blocking=False):
        LOGGER.info("Analiz yenilemesi artiq isleyir, yeni job kecilir.")
        return

    try:
        LOGGER.info("Fon job baslayir: yeni xeber analizi yaradilir.")
        bot = NewsAnalysisBot()
        analysis_id = bot.run()
        LOGGER.info("Fon job tamamlandi. Yeni analiz ID=%s", analysis_id)
    except Exception as exc:
        LOGGER.exception("Fon yenileme job-u xeta ile dayandi: %s", exc)
    finally:
        analysis_lock.release()


def background_refresh_loop() -> None:
    LOGGER.info(
        "Avtomatik yenileme aktivdir. Interval: %s saniye.",
        AUTO_UPDATE_INTERVAL_SECONDS,
    )

    run_analysis_job()

    while True:
        time.sleep(AUTO_UPDATE_INTERVAL_SECONDS)
        run_analysis_job()


def start_background_worker() -> None:
    global background_worker_started

    if background_worker_started:
        return

    worker = threading.Thread(
        target=background_refresh_loop,
        name="analysis-refresh-worker",
        daemon=True,
    )
    worker.start()
    background_worker_started = True


@app.before_request
def ensure_background_worker() -> None:
    start_background_worker()


@app.route("/")
def index():
    analyses = fetch_analyses()
    latest_analysis = next((item for item in analyses if item["has_articles"]), None)
    if latest_analysis is None:
        latest_analysis = analyses[0] if analyses else None
    return render_template(
        "index.html",
        analyses=analyses,
        latest_analysis=latest_analysis,
    )


if __name__ == "__main__":
    ensure_database()
    debug_mode = os.getenv("FLASK_DEBUG", "1") == "1"

    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not debug_mode:
        start_background_worker()

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=debug_mode,
    )
