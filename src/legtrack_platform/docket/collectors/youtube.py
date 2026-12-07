"""YouTube channel feeds (public Atom, no API key) and meeting matching.

A video is attached to a meeting only when all three agree:
- the title names the body ("Quorum Court Meeting", not "Committee"),
- the date in the title equals the meeting date,
- the upload date is on or after the meeting date and at most 10 days later.

The last rule rejects the Pope County uploads posted 2026-03-31 whose titles
carry future dates (October, November, December 2026).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ..parsing import find_date

NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}


def feed_url(channel_id: str) -> str:
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"


@dataclass
class FeedVideo:
    video_id: str
    title: str
    published_at: datetime
    url: str


def parse_feed(xml: str | bytes) -> list[FeedVideo]:
    root = ET.fromstring(xml)
    out: list[FeedVideo] = []
    for e in root.findall("a:entry", NS):
        vid = e.findtext("yt:videoId", namespaces=NS)
        title = e.findtext("a:title", namespaces=NS) or ""
        pub = e.findtext("a:published", namespaces=NS)
        if not vid or not pub:
            continue
        out.append(
            FeedVideo(
                video_id=vid,
                title=title.strip(),
                published_at=datetime.fromisoformat(pub),
                url=f"https://www.youtube.com/watch?v={vid}",
            )
        )
    return out


def match_video(
    videos: list[FeedVideo],
    meeting_date: date,
    include: str,
    exclude: str | None = None,
    max_days: int = 10,
) -> FeedVideo | None:
    inc = re.compile(include, re.I)
    exc = re.compile(exclude, re.I) if exclude else None
    hits = []
    for v in videos:
        if not inc.search(v.title) or (exc and exc.search(v.title)):
            continue
        if find_date(v.title) != meeting_date:
            continue
        uploaded = v.published_at.date()
        if not (meeting_date <= uploaded <= meeting_date + timedelta(days=max_days)):
            continue
        hits.append(v)
    if not hits:
        return None
    return max(hits, key=lambda v: v.published_at)
