"""RayNews Notifier — Send notifications via Resend API."""

import html
from datetime import date
import os
import markdown
import requests
from urllib.parse import quote

import email_templates
from public_urls import public_site_origin, safe_absolute_http_url

from bs4 import BeautifulSoup, Comment, Declaration, Doctype, ProcessingInstruction

RESEND_API = "https://api.resend.com/emails"

_NOTIFICATION_EMAIL_TAGS = {
    "a", "blockquote", "br", "code", "em", "h1", "h2", "h3", "h4", "h5",
    "h6", "hr", "img", "li", "ol", "p", "pre", "strong", "table", "tbody",
    "td", "th", "thead", "tr", "ul",
}
_NOTIFICATION_EMAIL_ATTRIBUTES = {
    "a": {"href", "title"},
    "code": {"class"},
    "img": {"alt", "src", "title"},
    "td": {"align"},
    "th": {"align"},
}
_NOTIFICATION_EMAIL_DANGEROUS_TAGS = {
    "base", "button", "embed", "form", "iframe", "input", "link", "math",
    "meta", "noscript", "object", "script", "select", "style", "svg",
    "template", "textarea",
}


def render_notification_email_body(body: str, fmt: str = "plain") -> str:
    """Render a notification body for email, sanitizing Markdown as HTML."""
    body = body or ""
    if fmt != "markdown":
        return html.escape(body).replace("\n", "<br>")

    rendered = markdown.markdown(
        body,
        extensions=["fenced_code", "tables"],
        extension_configs={"tables": {"use_align_attribute": True}},
    )
    soup = BeautifulSoup(rendered, "html.parser")

    for node in list(soup.find_all(string=lambda value: isinstance(
        value,
        (Comment, Declaration, Doctype, ProcessingInstruction),
    ))):
        node.extract()

    for tag in list(soup.find_all(_NOTIFICATION_EMAIL_DANGEROUS_TAGS)):
        tag.decompose()

    public_url = public_site_origin()
    for tag in list(soup.find_all(True)):
        if tag.name not in _NOTIFICATION_EMAIL_TAGS:
            tag.unwrap()
            continue

        allowed_attributes = _NOTIFICATION_EMAIL_ATTRIBUTES.get(tag.name, set())
        tag.attrs = {
            name: value
            for name, value in tag.attrs.items()
            if name in allowed_attributes
        }

        if tag.name == "a":
            href = safe_absolute_http_url(tag.get("href", ""))
            if href:
                tag["href"] = href
                tag["target"] = "_blank"
                tag["rel"] = "noopener noreferrer"
            else:
                tag.attrs.pop("href", None)
        elif tag.name == "img":
            src = safe_absolute_http_url(tag.get("src", ""))
            if not src or not public_url:
                tag.decompose()
                continue
            tag["src"] = f"{public_url}/img-cache?url={quote(src, safe='')}"

    # Add only template-controlled presentation after removing untrusted attributes.
    for table in soup.find_all("table"):
        table["class"] = "md-table"
    for code in soup.select("pre > code"):
        if code.find(True) or not code.string or "=" not in code.string:
            continue
        lines = str(code.string).splitlines(keepends=True)
        code.clear()
        for line in lines:
            key, sep, value = line.partition("=")
            code.append(key + sep)
            if value:
                code.append(soup.new_tag("wbr"))
                code.append(value)
    return str(soup)


def _render_daily_summary_email_body(summary_text: str) -> str:
    """Give digest items explicit numbers that remain visible in email clients."""
    soup = BeautifulSoup(
        render_notification_email_body(summary_text, fmt="markdown"), "html.parser"
    )
    for link in soup.find_all("a", href=True):
        if link.get_text(strip=True) == "🔗":
            link["class"] = "rn-source"
            link.string = "原文 ↗"
    for ordered_list in reversed(soup.find_all("ol")):
        table = soup.new_tag("table", attrs={
            "role": "presentation", "cellpadding": "0", "cellspacing": "0",
            "width": "100%", "style": "border-collapse:collapse",
        })
        for number, item in enumerate(ordered_list.find_all("li", recursive=False), 1):
            row = soup.new_tag("tr")
            number_cell = soup.new_tag("td", attrs={
                "width": "32", "valign": "top", "style": "padding:7px 0",
            })
            badge = soup.new_tag("span", attrs={
                "class": "rn-num",
                "style": "display:inline-block;min-width:22px;line-height:22px;text-align:center;"
                         "font-size:12px;font-weight:700;background-color:#edf4ff;color:#095dce;border-radius:50%",
            })
            badge.string = str(number)
            number_cell.append(badge)
            content_cell = soup.new_tag("td", attrs={
                "valign": "top", "style": "padding:6px 0;font-size:14.5px;line-height:1.75",
            })
            headline = item.find("strong", recursive=False)
            if (headline and headline is item.contents[0] and not headline.find(True)
                    and headline.string and (headline.string.endswith("：") or headline.next_sibling is None
                                             or str(headline.next_sibling).lstrip().startswith("来源："))):
                headline["class"] = "rn-headline"
                headline["style"] = "display:block"
                headline.string = headline.string.removesuffix("：")
            for child in list(item.contents):
                content_cell.append(child.extract())
            row.append(number_cell)
            row.append(content_cell)
            table.append(row)
        ordered_list.replace_with(table)
    return str(soup)


class EmailDeliveryError(Exception):
    """Base class for delivery errors with a known certainty category."""


class EmailDeliveryRejected(EmailDeliveryError):
    """The provider definitively rejected the request before accepting it."""


class EmailDeliveryUncertain(EmailDeliveryError):
    """The request may have been accepted but its final response was lost."""


def send_email(api_key: str, to_email: str, subject: str,
               html_body: str, from_name: str = "RayNews",
               from_email: str | None = None,
               idempotency_key: str | None = None) -> dict:
    """Send an email via Resend API. Returns response dict.

    `idempotency_key`, when provided, is passed to Resend so that a retry of a
    send whose response we never saw (network timeout, non-JSON gateway error)
    replays the original send instead of delivering a second copy. Resend keys
    are honoured for 24h — long enough to cover the daily-summary send window.
    """
    from_email = (from_email or os.environ.get("RAYNEWS_FROM_EMAIL") or "").strip()
    if not from_email or not api_key:
        raise EmailDeliveryRejected("请配置 RESEND_API_KEY 和 RAYNEWS_FROM_EMAIL")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    try:
        resp = requests.post(
            RESEND_API,
            headers=headers,
            json={
                "from": f"{from_name} <{from_email}>",
                "to": [to_email],
                "subject": subject,
                "html": html_body,
            },
            timeout=15,
        )
    except requests.RequestException as exc:
        raise EmailDeliveryUncertain(
            "email delivery status is uncertain"
        ) from exc

    try:
        data = resp.json()
    except ValueError as exc:
        if 400 <= resp.status_code < 500:
            raise EmailDeliveryRejected(
                f"Resend error: {resp.status_code}"
            ) from exc
        raise EmailDeliveryUncertain(
            "email delivery status is uncertain"
        ) from exc
    if resp.status_code not in (200, 201):
        error_msg = data.get("message") or data.get("error", str(resp.status_code))
        error_type = (
            EmailDeliveryRejected
            if 400 <= resp.status_code < 500
            else EmailDeliveryUncertain
        )
        raise error_type(f"Resend error: {error_msg}")
    return data


def send_daily_summary_email(api_key: str, to_email: str,
                             summary_text: str, stats: dict,
                             idempotency_key: str | None = None) -> dict:
    """Keep stats in the scheduler API, but show readers only the digest."""
    day = date.today()
    body = email_templates.daily_digest(_render_daily_summary_email_body(summary_text), day)
    return send_email(
        api_key, to_email, f"RayNews 每日总结 — {day}", body,
        idempotency_key=idempotency_key,
    )
