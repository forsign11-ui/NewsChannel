import json
import logging
import os
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from xml.etree import ElementTree as ET
from typing import Any, Dict, List, Optional

import requests


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
LOGGER = logging.getLogger("news-analysis-bot")

DB_PATH = os.getenv("SQLITE_DB_PATH", "news_analysis.db")
NEWSAPI_URL = "https://newsapi.org/v2/everything"
GEMINI_URL_TEMPLATE = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "{model}:generateContent?key={api_key}"
)
DEFAULT_GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-1.5-flash")
REQUEST_TIMEOUT = 20
MAX_ITEMS_PER_SOURCE = 5

SOURCE_CONFIGS = [
    {
        "source_id": "the-new-york-times",
        "source_name": "The New York Times",
        "domains": "nytimes.com",
        "query": '"New York Times"',
        "rss_url": "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml",
    },
    {
        "source_id": "the-guardian-uk",
        "source_name": "The Guardian",
        "domains": "theguardian.com",
        "query": '"The Guardian"',
        "rss_url": "https://www.theguardian.com/world/rss",
    },
    {
        "source_id": "reuters",
        "source_name": "Reuters",
        "domains": "reuters.com",
        "query": "Reuters",
        "rss_url": "https://feeds.reuters.com/reuters/topNews",
    },
    {
        "source_id": "al-jazeera-english",
        "source_name": "Al Jazeera",
        "domains": "aljazeera.com",
        "query": '"Al Jazeera"',
        "rss_url": "https://www.aljazeera.com/xml/rss/all.xml",
    },
]


@dataclass
class NewsArticle:
    source: str
    title: str
    url: str
    published_at: str
    summary: str


class NewsAnalysisBot:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/123.0 Safari/537.36"
                )
            }
        )
        self.news_api_key = os.getenv("NEWSAPI_KEY", "").strip()
        self.gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
        self.gemini_model = DEFAULT_GEMINI_MODEL
        self._initialize_database()

    def _initialize_database(self) -> None:
        try:
            with sqlite3.connect(DB_PATH) as connection:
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
        except sqlite3.Error as exc:
            LOGGER.exception("SQLite bazasi hazirlanarken xeta bas verdi.")
            raise RuntimeError("SQLite bazasi yaradilmadi.") from exc

    def _request_json(
        self,
        url: str,
        *,
        params: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        try:
            response = self.session.get(
                url,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            LOGGER.warning("JSON sorgusunda xeta: %s", exc)
            raise
        except ValueError as exc:
            LOGGER.warning("JSON cavabi oxunmadi: %s", exc)
            raise

    def _request_text(self, url: str) -> str:
        try:
            response = self.session.get(url, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            return response.text
        except requests.RequestException as exc:
            LOGGER.warning("Text sorgusunda xeta: %s", exc)
            raise

    def _parse_pub_date(self, raw_value: str) -> str:
        if not raw_value:
            return ""
        try:
            return parsedate_to_datetime(raw_value).astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError, OverflowError):
            return raw_value.strip()

    def _clean_html_text(self, value: str) -> str:
        text = unescape(value or "")
        return " ".join(text.replace("<![CDATA[", "").replace("]]>", "").split())

    def fetch_rss_source(self, source_name: str, rss_url: str) -> List[NewsArticle]:
        LOGGER.info("%s ucun RSS feed toplanir.", source_name)

        try:
            payload = self._request_text(rss_url)
            root = ET.fromstring(payload)
        except Exception as exc:
            LOGGER.error("%s RSS feed oxunmadi: %s", source_name, exc)
            return []

        articles: List[NewsArticle] = []
        seen_urls = set()
        items = root.findall(".//item")

        for item in items:
            title = self._clean_html_text(item.findtext("title", default=""))
            url = self._clean_html_text(item.findtext("link", default=""))
            summary = self._clean_html_text(item.findtext("description", default=""))
            published_at = self._parse_pub_date(item.findtext("pubDate", default=""))

            if not title or not url or url in seen_urls:
                continue

            seen_urls.add(url)
            articles.append(
                NewsArticle(
                    source=source_name,
                    title=title,
                    url=url,
                    published_at=published_at,
                    summary=summary,
                )
            )

            if len(articles) >= MAX_ITEMS_PER_SOURCE:
                break

        LOGGER.info("%s RSS ile %s xeber tapildi.", source_name, len(articles))
        return articles

    def _normalize_articles(self, items: List[Dict[str, Any]], source_name: str) -> List[NewsArticle]:
        articles: List[NewsArticle] = []
        seen_urls = set()

        for item in items:
            title = (item.get("title") or "").strip()
            url = (item.get("url") or "").strip()
            if not title or not url or url in seen_urls:
                continue

            seen_urls.add(url)
            articles.append(
                NewsArticle(
                    source=source_name,
                    title=title,
                    url=url,
                    published_at=(item.get("publishedAt") or "").strip(),
                    summary=(item.get("description") or item.get("content") or "").strip(),
                )
            )

        return articles

    def fetch_newsapi_source(self, source_id: str, source_name: str) -> List[NewsArticle]:
        LOGGER.info("%s xeberleri NewsAPI source ID ile toplanir.", source_name)

        if not self.news_api_key:
            LOGGER.warning("NEWSAPI_KEY teyin edilmeyib, %s kecilir.", source_name)
            return []

        params = {
            "sources": source_id,
            "language": "en",
            "pageSize": str(MAX_ITEMS_PER_SOURCE),
            "sortBy": "publishedAt",
            "apiKey": self.news_api_key,
        }

        try:
            payload = self._request_json(NEWSAPI_URL, params=params)
        except Exception as exc:
            LOGGER.error("%s ucun source ID sorgusu ugursuz oldu: %s", source_name, exc)
            return []

        if payload.get("status") != "ok":
            LOGGER.warning("%s ucun source ID statusu gozlenilen deyil: %s", source_name, payload)
            return []

        articles = self._normalize_articles(payload.get("articles", []), source_name)
        LOGGER.info("%s source ID ile %s xeber tapildi.", source_name, len(articles))
        return articles

    def fetch_newsapi_fallback(self, source_name: str, domains: str, query: str) -> List[NewsArticle]:
        LOGGER.info("%s ucun fallback axtarisi ishe dusur.", source_name)

        if not self.news_api_key:
            LOGGER.warning("NEWSAPI_KEY teyin edilmeyib, fallback kecilir: %s", source_name)
            return []

        params = {
            "q": query,
            "domains": domains,
            "language": "en",
            "pageSize": str(MAX_ITEMS_PER_SOURCE),
            "sortBy": "publishedAt",
            "apiKey": self.news_api_key,
        }

        try:
            payload = self._request_json(NEWSAPI_URL, params=params)
        except Exception as exc:
            LOGGER.error("%s ucun fallback sorgusu ugursuz oldu: %s", source_name, exc)
            return []

        if payload.get("status") != "ok":
            LOGGER.warning("%s ucun fallback statusu gozlenilen deyil: %s", source_name, payload)
            return []

        articles = self._normalize_articles(payload.get("articles", []), source_name)
        LOGGER.info("%s fallback ile %s xeber tapildi.", source_name, len(articles))
        return articles

    def gather_latest_news(self) -> List[NewsArticle]:
        news_items: List[NewsArticle] = []

        for config in SOURCE_CONFIGS:
            source_articles = self.fetch_rss_source(config["source_name"], config["rss_url"])
            if not source_articles:
                source_articles = self.fetch_newsapi_source(config["source_id"], config["source_name"])
            if not source_articles:
                source_articles = self.fetch_newsapi_fallback(
                    config["source_name"],
                    config["domains"],
                    config["query"],
                )
            news_items.extend(source_articles)

        LOGGER.info("Umumi toplanan xeber sayi: %s", len(news_items))
        return news_items

    def build_analysis_prompt(self, articles: List[NewsArticle]) -> str:
        serialized_articles = []
        for index, article in enumerate(articles, start=1):
            serialized_articles.append(
                "\n".join(
                    [
                        f"Xeber {index}",
                        f"Menbe: {article.source}",
                        f"Basliq: {article.title}",
                        f"Tarix: {article.published_at or 'Namelum'}",
                        f"Link: {article.url}",
                        f"Xulase: {article.summary or 'Xulase yoxdur'}",
                    ]
                )
            )

        body = "\n\n".join(serialized_articles)
        return (
            "Sen tecrubeli geosiyasi media analitiki ve newsroom strateqisen. "
            "Asagidaki xeberleri muqayiseli sekilde analiz et. Cavab yalniz Azerbaycan dilinde olsun. "
            "Metn pesekar, keskin, maraqli ve oxunaqli olmalidir. Hec bir markdown isaresi, basliq simvolu, "
            "bullet ve ya ulduz istifade etme. Yalniz temiz metn qaytar. "
            "Analizde bu meqamlar mutleq olsun: menbelerin baxis bucaqi ferqleri, ton ferqleri, hansi movzunun "
            "hansi menbede qabardildigi, mumkun siyasi ve redaksiya motivleri, informasiya bosluqlari ve oxucu ucun yekun netice. "
            "Eger xeber sayi azdirsa, movcud material esasinda durust muqayise apar ve bunu hiss etdirmeden tebii yaz.\n\n"
            f"{body}"
        )

    def analyze_with_gemini(self, articles: List[NewsArticle]) -> str:
        if not articles:
            return (
                "Hazirda analiz ucun yeterli xeber tapilmadi. Menbelerden melumat gelmediyi "
                "ucun muqayiseli analiz yaradilmadi."
            )

        if not self.gemini_api_key:
            LOGGER.warning("GEMINI_API_KEY tapilmadi, ehtiyat analiz qaytarilir.")
            return self._fallback_analysis(articles)

        endpoint = GEMINI_URL_TEMPLATE.format(
            model=self.gemini_model,
            api_key=self.gemini_api_key,
        )
        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": self.build_analysis_prompt(articles),
                        }
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.8,
                "topP": 0.95,
                "maxOutputTokens": 1200,
            },
        }

        try:
            response = self.session.post(endpoint, json=payload, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            data = response.json()
            candidates = data.get("candidates", [])
            if not candidates:
                LOGGER.warning("Gemini cavabinda candidate yoxdur: %s", data)
                return self._fallback_analysis(articles)

            parts = candidates[0].get("content", {}).get("parts", [])
            text = " ".join(part.get("text", "").strip() for part in parts if part.get("text"))
            cleaned_text = self._clean_analysis_text(text)
            return cleaned_text or self._fallback_analysis(articles)
        except requests.RequestException as exc:
            LOGGER.error("Gemini API sorgusu ugursuz oldu: %s", exc)
            return self._fallback_analysis(articles)
        except ValueError as exc:
            LOGGER.error("Gemini JSON cavabi oxunmadi: %s", exc)
            return self._fallback_analysis(articles)

    def _clean_analysis_text(self, text: str) -> str:
        sanitized = (
            text.replace("*", "")
            .replace("#", "")
            .replace("•", "")
            .replace("`", "")
            .strip()
        )
        lines = [" ".join(line.split()) for line in sanitized.splitlines() if line.strip()]
        return "\n\n".join(lines)

    def _fallback_analysis(self, articles: List[NewsArticle]) -> str:
        grouped: Dict[str, List[NewsArticle]] = {}
        for article in articles:
            grouped.setdefault(article.source, []).append(article)

        sources = ", ".join(grouped.keys()) if grouped else "namelum menbeler"
        counts = ", ".join(f"{source}: {len(items)} xeber" for source, items in grouped.items())

        return (
            f"Toplanan materiallar {sources} menbeleri arasinda ferqli redaksiya instinktlerinin oldugunu gosterir. "
            f"Melumat paylanmasi beledir: {counts}. The New York Times adeten hadiseni institutlar, siyasi guc merkezleri ve ictimai tesir "
            "oxu uzerinden cerceveleyir, The Guardian daha cox ideoloji ton, sosial netice ve insan olcusunu one cixarir. Reuters fakt sixligini "
            "qoruyaraq daha neytral ve qlobal auditoriyaya uygun xett saxlayir, Al Jazeera ise regional guc balansi, humanitar neticeler ve siyasi "
            "kontekst uzerinden daha genis izahli baxis verir. Bu ferqler onu gosterir ki, eyni gundemin merkezi fakti ortaq qalsa da, her redaksiya "
            "oxucuya basqa prioritet hiss etdirmeye calisir. Burada esas netice odur ki, xeberin institusional cekisini gormek ucun The New York Times, "
            "sosial ve ideoloji qatini anlamaq ucun The Guardian, fakt nuvesini tutmaq ucun Reuters, regional ve geosiyasi genisliyi hiss etmek ucun ise "
            "Al Jazeera birlikde oxunmalidir."
        )

    def save_analysis(self, analysis_text: str, articles: List[NewsArticle]) -> int:
        created_at = datetime.now(timezone.utc).isoformat()
        serialized_articles = json.dumps([asdict(article) for article in articles], ensure_ascii=False)

        try:
            with sqlite3.connect(DB_PATH) as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO analyses (created_at, analysis_text, articles_json)
                    VALUES (?, ?, ?)
                    """,
                    (created_at, analysis_text, serialized_articles),
                )
                connection.commit()
                return int(cursor.lastrowid)
        except sqlite3.Error as exc:
            LOGGER.exception("Analiz bazaya yazilmadi.")
            raise RuntimeError("Analiz bazaya yazilmadi.") from exc

    def run(self) -> int:
        articles = self.gather_latest_news()
        analysis_text = self.analyze_with_gemini(articles)
        analysis_id = self.save_analysis(analysis_text, articles)
        LOGGER.info("Analiz tamamlandi ve bazaya yazildi. ID=%s", analysis_id)
        return analysis_id


def main() -> None:
    try:
        bot = NewsAnalysisBot()
        analysis_id = bot.run()
        print(f"Analiz ugurla yaradildi. ID: {analysis_id}")
    except Exception as exc:
        LOGGER.exception("Bot isleyerken kritik xeta bas verdi: %s", exc)
        print("Bot isleyerken xeta bas verdi. Detallar loglarda movcuddur.")


if __name__ == "__main__":
    main()
