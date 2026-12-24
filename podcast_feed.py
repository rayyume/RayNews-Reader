"""Render the public podcast feed from its release records."""

from email.utils import formatdate
from html import escape
import os
import re
from xml.etree import ElementTree as ET

from auth_validation import is_valid_email
from podcast_audio import AUDIO_MIME
from public_urls import safe_absolute_http_url


def uses_admin_email(settings):
    selected = settings.get("use_admin_email")
    return not settings.get("owner_email") if selected is None else selected


def rss_owner_email(settings):
    if not uses_admin_email(settings):
        return settings.get("owner_email", "")
    email = os.environ.get("RAYNEWS_ADMIN_EMAIL", "").strip()
    return email if len(email) <= 254 and is_valid_email(email) else ""


ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM = "http://www.w3.org/2005/Atom"
ET.register_namespace("itunes", ITUNES)
ET.register_namespace("atom", ATOM)


def _tag(parent, name, value, **attributes):
    element = ET.SubElement(parent, name, attributes)
    # Provider output and source names may include non-XML control characters.
    element.text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", str(value))
    return element


def show_notes(record, origin):
    lines = []
    for event in record["selected"]:
        links = []
        for source in event.get("sources", []):
            url = source.get("url") or ""
            if re.fullmatch(r"/#/article/[0-9-]+", url) and origin:
                url = origin + url
            if safe_absolute_http_url(url):
                links.append(f'<a href="{escape(url, quote=True)}">{escape(source["media"])}</a>')
        heading = escape(event["headline"])
        lines.append(f"<li>{heading}" + (" · " + " · ".join(links) if links else "") + "</li>")
    note = record.get("revision_note") or ""
    return (f"<p>修订说明：{escape(note)}</p>" if note else "") + "<ul>" + "".join(lines) + "</ul>"


def rss_feed(settings, episodes, origin, *, feed_url=None):
    root = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(root, "channel")
    _tag(channel, "title", settings["title"])
    _tag(channel, "link", origin)
    _tag(channel, "description", settings["description"])
    _tag(channel, "language", "zh-cn")
    ET.SubElement(channel, f"{{{ATOM}}}link", {
        "rel": "self", "type": "application/rss+xml", "href": feed_url or f"{origin}/podcast/feed.xml",
    })
    _tag(channel, f"{{{ITUNES}}}author", settings["author"])
    _tag(channel, f"{{{ITUNES}}}explicit", "false")
    email = rss_owner_email(settings)
    if email and (episodes or not uses_admin_email(settings)):
        owner = ET.SubElement(channel, f"{{{ITUNES}}}owner")
        _tag(owner, f"{{{ITUNES}}}name", settings["author"])
        _tag(owner, f"{{{ITUNES}}}email", email)
    _tag(channel, f"{{{ITUNES}}}category", "", text="News")
    if settings["cover_url"]:
        ET.SubElement(channel, f"{{{ITUNES}}}image", {"href": settings["cover_url"]})
        image = ET.SubElement(channel, "image")
        _tag(image, "url", settings["cover_url"])
        _tag(image, "title", settings["title"])
        _tag(image, "link", origin)
    for episode in episodes:
        published = episode["published"]
        item = ET.SubElement(channel, "item")
        _tag(item, "title", published["title"])
        _tag(item, "description", published.get("description") or show_notes(published, origin))
        _tag(item, "guid", episode["guid"], isPermaLink="false")
        _tag(item, "pubDate", formatdate(published["published_at"], usegmt=True))
        _tag(item, f"{{{ITUNES}}}duration", int(round(published["audio"]["duration"])))
        audio_url = published.get("audio_url") or f"{origin}/podcast/audio/{episode['digest_date']}/{published['revision']}.mp3"
        ET.SubElement(item, "enclosure", {
            "url": audio_url,
            "length": str(published["audio"]["size"]), "type": AUDIO_MIME,
        })
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
