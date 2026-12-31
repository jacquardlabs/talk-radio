"""Build RSS strings for tests. guid and audio URL derive from the title."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from xml.sax.saxutils import quoteattr

SHELF = "https://books.example.lan"


def slug(title: str) -> str:
    return title.lower().replace(" ", "-")


def rss(feed_title: str, items: list[tuple], feed_description: str | None = None) -> str:
    """items: (title, published), (title, published, itunes_duration), or
    (title, published, itunes_duration, description)."""
    parts = []
    for item in items:
        title, pub = item[0], item[1]
        duration = item[2] if len(item) > 2 else None
        description = item[3] if len(item) > 3 else None
        s = slug(title)
        dur_tag = f"<itunes:duration>{duration}</itunes:duration>" if duration else ""
        desc_tag = f"<description>{description}</description>" if description else ""
        parts.append(
            f"<item><title>{title}</title><guid>guid-{s}</guid>"
            f"<pubDate>{format_datetime(pub)}</pubDate>{dur_tag}{desc_tag}"
            f'<enclosure url="https://cdn.example.com/{s}.mp3" length="1" type="audio/mpeg"/>'
            f"</item>"
        )
    channel_desc = (f"<description>{feed_description}</description>"
                    if feed_description else "")
    return (
        '<?xml version="1.0"?>'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
        f"<channel><title>{feed_title}</title>{channel_desc}"
        f"{''.join(parts)}</channel></rss>"
    )


def series_rss(series_title: str, books: list[tuple[str, list[tuple[str, str]]]]) -> str:
    """A feed as an audiobook server writes one. books: (title, chapters) in
    book order, chapters as (start, title). Dated a day apart, first book
    oldest."""
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    parts = []
    for n, (title, chapters) in enumerate(books, start=1):
        s = slug(title)
        marks = "".join(f"<psc:chapter start={quoteattr(start)} title={quoteattr(name)}/>"
                        for start, name in chapters)
        chapters_tag = (f'<psc:chapters version="1.2">{marks}</psc:chapters>'
                        if chapters else "")
        parts.append(
            f"<item><title>{title}</title><guid>guid-{s}</guid>"
            f"<pubDate>{format_datetime(first + timedelta(days=n - 1))}</pubDate>"
            f"<itunes:episode>{n}</itunes:episode>"
            f"<itunes:duration>{36000 + n}</itunes:duration>"
            f'<itunes:image href="{SHELF}/covers/{s}.jpg"/>{chapters_tag}'
            f'<enclosure url="{SHELF}/audio/{s}.m4b" length="1" type="audio/mp4"/>'
            f"</item>"
        )
    return (
        '<?xml version="1.0"?>'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"'
        ' xmlns:psc="http://podlove.org/simple-chapters">'
        f"<channel><title>{series_title}</title><itunes:type>serial</itunes:type>"
        f'<itunes:image href="{SHELF}/covers/series.jpg"/>'
        f"{''.join(parts)}</channel></rss>"
    )
