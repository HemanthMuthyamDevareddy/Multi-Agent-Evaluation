import html
import logging
import re
from typing import Optional
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from GoogleNews import GoogleNews

from essay_agent.configs.app_config import settings

logger = logging.getLogger(__name__)


def _strip_html(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _fetch_google_news_rss(
    topic: str,
    lang: str,
    region: str,
    limit: int,
) -> list[dict[str, str]]:
    """Fetch news articles via Google News public RSS feed (resilient against HTML search 429s)."""
    region_code = region.upper() if len(region) == 2 else "IN"
    hl = f"{lang.lower()}-{region_code}"
    params = urllib.parse.urlencode(
        {
            "q": topic,
            "hl": hl,
            "gl": region_code,
            "ceid": f"{region_code}:{lang.lower()}",
        }
    )
    url = f"https://news.google.com/rss/search?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        xml_bytes = resp.read()

    root = ET.fromstring(xml_bytes)
    articles: list[dict[str, str]] = []
    for item in root.findall("./channel/item")[:limit]:
        title = _strip_html(item.findtext("title") or "")
        desc = _strip_html(item.findtext("description") or "")
        source_el = item.find("source")
        source = (source_el.text or "").strip() if source_el is not None else ""
        pub_date = (item.findtext("pubDate") or "").strip()
        link = (item.findtext("link") or "").strip()
        articles.append(
            {
                "title": title,
                "summary": desc,
                "source": source,
                "date": pub_date,
                "link": link,
            }
        )
    return articles


def get_related_news(
    topic: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    period: Optional[str] = None,
    max_results: Optional[int] = None,
) -> list[dict[str, str]]:
    """Fetch recent related news articles (title, summary, source, date, link) for a topic."""
    if not topic or not topic.strip():
        return []

    lang = str(settings.get("news.lang", "en"))
    region = str(settings.get("news.region", "IN"))
    effective_period = period or str(settings.get("news.period", "7d"))
    limit = max_results if max_results is not None else int(settings.get("news.max_results", 10))

    logger.info("News tool called for topic=%r", topic)

    # Prefer RSS for standard queries (avoids Google search 429 blocking); use GoogleNews when explicit dates are passed or RSS fails.
    if not (start and end):
        try:
            rss_articles = _fetch_google_news_rss(topic, lang, region, limit)
            if rss_articles:
                return rss_articles
        except Exception as exc:
            logger.warning("Google News RSS fallback to GoogleNews scraper for %r: %s", topic, exc)

    try:
        if start and end:
            google_news = GoogleNews(lang=lang, region=region, start=start, end=end)
        else:
            google_news = GoogleNews(lang=lang, region=region, period=effective_period)
        google_news.clear()
        google_news.search(topic)
        results = google_news.result() or []
    except Exception as exc:
        logger.warning("Failed to fetch GoogleNews for %r: %s", topic, exc)
        return [{"error": f"Failed to fetch news for '{topic}': {exc}"}]

    articles: list[dict[str, str]] = []
    for res in results[:limit]:
        if not isinstance(res, dict):
            continue
        articles.append(
            {
                "title": str(res.get("title") or "").strip(),
                "summary": str(res.get("desc") or "").strip(),
                "source": str(res.get("media") or "").strip(),
                "date": str(res.get("date") or "").strip(),
                "link": str(res.get("link") or "").strip(),
            }
        )
    return articles
