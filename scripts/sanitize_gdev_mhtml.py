"""Sanitize Google Developer MHTML files by stripping account widgets, tokens, CIDs, and PII."""

import email
import quopri
import re
import sys
from email import policy
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from bs4 import BeautifulSoup, Comment

LEARNINGS_LOCATION_MARKERS = (
    "profile/badges/recognitions/learnings",
    "me.developers.google.com/badges/recognitions/learnings",
)

IGNORED_FALLBACK_LOCATION_MARKERS = (
    "accounts.google.com",
    "ogs.google.com",
)

SENSITIVE_META_NAMES = (
    "og-profile-acct",
    "xsrf_token",
    "google-signin-client_id",
)

ACCOUNT_LINK_MARKERS = (
    "accounts.google.com/ListAccounts",
    "accounts.google.com/SignOutOptions",
    "accounts.google.com/ServiceLogin",
    "myaccount.google.com",
)


def sanitize_mhtml(content: str) -> str:
    """Scrub PII, CIDs, 21-digit UIDs, and XSRF tokens from raw HTML/MHTML text."""
    # Unfold Quoted-Printable soft line breaks so wrapped emails/tokens are matched completely
    content = re.sub(r"=\r?\n", "", content)

    # Remove MHTML CID "emails" (format: xxx@mhtml.blink)
    content = re.sub(r"[\w.\-]+@mhtml\.blink", "[CID_REDACTED]@mhtml.blink", content)

    # Remove <meta> tags carrying account email, XSRF tokens, or sign-in client IDs
    content = re.sub(
        r"<meta\b[^>]*\bname\s*(?:=3D|=)\s*[\"']?(?:og-profile-acct|xsrf_token|google-signin-[^\"'>\s]+)[\"']?[^>]*>",
        "",
        content,
        flags=re.IGNORECASE,
    )

    # Remove any real email patterns (preserving @mhtml.blink placeholders)
    content = re.sub(
        r"[A-Za-z0-9._%+\-]+@(?!mhtml\.blink)[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",
        "[EMAIL_REDACTED]",
        content,
    )

    # Remove potential Google UIDs (21-digit numbers in JSON contexts)
    content = re.sub(
        r'"(userId|uid|id)"\s*:\s*"\d{21}"', r'"\1": "[REDACTED]"', content
    )

    # Remove bare 21-digit Google UIDs in URLs, attributes, or plain text
    content = re.sub(r"(?<!\d)\d{21}(?!\d)", "[REDACTED_UID]", content)

    # Remove JSON-style and HTML-attribute XSRF tokens
    content = re.sub(
        r'(["\']_?xsrf(?:_token)?["\']\s*:\s*")[^"]+(")',
        r"\1[REDACTED]\2",
        content,
        flags=re.IGNORECASE,
    )
    content = re.sub(
        r'(\bxsrf(?:_token)?["\']?\s*(?:=3D|=)\s*["\'])[^"\']+(["\'])',
        r"\1[REDACTED]\2",
        content,
        flags=re.IGNORECASE,
    )

    # Scrub authuser query parameter
    content = re.sub(
        r"(authuser\s*(?:=3D|=))[^&\"'\s<>]+",
        r"\1[REDACTED]",
        content,
        flags=re.IGNORECASE,
    )

    return content


def _build_slim_learnings_html(soup: BeautifulSoup) -> str | None:
    """Extract only learning activity rows into minimal, diff-stable HTML."""
    new_rows = soup.select("li.badge-event-row")
    if new_rows:
        out = BeautifulSoup(
            "<!DOCTYPE html><html><head><meta charset='utf-8'></head>"
            "<body><ul></ul></body></html>",
            "html.parser",
        )
        ul = out.find("ul")
        kept = 0
        for row in new_rows:
            link = row.find("a", class_="badge-event-title", href=True)
            if not link:
                link = row.find("a", href=True)
            if not link:
                continue
            li = out.new_tag("li", attrs={"class": "badge-event-row"})
            a = out.new_tag(
                "a",
                attrs={"class": "badge-event-title", "href": str(link["href"])},
            )
            a.string = link.get_text(strip=True)
            li.append(a)
            date_span = row.find("span", class_="badge-event-date")
            if date_span:
                span = out.new_tag("span", attrs={"class": "badge-event-date"})
                span.string = date_span.get_text(strip=True)
                li.append(" ")
                li.append(span)
            ul.append(li)
            ul.append("\n")
            kept += 1
        return str(out) if kept else None

    old_rows = soup.find_all(class_="badge-event")
    if old_rows:
        out = BeautifulSoup(
            "<!DOCTYPE html><html><head><meta charset='utf-8'></head>"
            "<body></body></html>",
            "html.parser",
        )
        body = out.find("body")
        kept = 0
        for row in old_rows:
            link = row.find("a", href=True)
            if not link:
                continue
            div = out.new_tag("div", attrs={"class": "badge-event"})
            a = out.new_tag("a", attrs={"href": str(link["href"])})
            a.string = link.get_text(strip=True)
            div.append(a)
            date_p = row.find("p")
            if date_p:
                p = out.new_tag("p")
                p.string = date_p.get_text(strip=True)
                div.append(" ")
                div.append(p)
            body.append(div)
            body.append("\n")
            kept += 1
        return str(out) if kept else None

    return None


def _sanitize_learnings_html(html_content: str) -> str:
    """Strip scripts/widgets/bloat and slim matched learning rows in HTML."""
    soup = BeautifulSoup(html_content, "html.parser")

    for tag in soup.find_all(["script", "style", "svg", "noscript"]):
        tag.decompose()

    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    for meta in soup.find_all("meta"):
        name = (meta.get("name") or "").lower()
        if name in SENSITIVE_META_NAMES or "xsrf" in name or "acct" in name:
            meta.decompose()

    for link in soup.find_all("a", href=True):
        href = str(link["href"])
        if any(domain in href for domain in ACCOUNT_LINK_MARKERS):
            link.decompose()

    slimmed = _build_slim_learnings_html(soup)
    return sanitize_mhtml(slimmed if slimmed is not None else str(soup))


def _decode_html_part(part) -> str | None:
    """Decode a quoted-printable text/html MIME part to UTF-8 text."""
    raw_payload = part.get_payload(decode=False)
    if not isinstance(raw_payload, (str, bytes)):
        return None
    return quopri.decodestring(raw_payload).decode("utf-8", errors="replace")


def _serialize_mhtml_parts(kept_parts: list[tuple[str, str]]) -> bytes:
    """Re-serialize sanitized HTML parts into a minimal multipart/related MHTML."""
    out = MIMEMultipart("related", type="text/html")
    out["Subject"] = "Google Developer Profile Learnings (Sanitized)"
    for content_location, sanitized_html in kept_parts:
        html_part = MIMEText(sanitized_html, "html", "utf-8")
        html_part.replace_header("Content-Transfer-Encoding", "quoted-printable")
        qp_bytes = quopri.encodestring(sanitized_html.encode("utf-8"))
        html_part.set_payload(qp_bytes.decode("ascii"))
        html_part["Content-Location"] = content_location
        out.attach(html_part)
    return out.as_bytes()


def _build_sanitized_mhtml_bytes(
    raw_bytes: bytes, source_label: str = ""
) -> bytes | None:
    """Parse multipart MHTML, keep only sanitized learnings HTML, and re-serialize."""
    msg = email.message_from_bytes(raw_bytes, policy=policy.default)
    if not msg.is_multipart():
        return None

    html_parts: list[tuple[str, object]] = []
    matched_parts: list[tuple[str, str]] = []
    for part in msg.walk():
        if part.get_content_type() != "text/html":
            continue
        content_location = part.get("Content-Location", "")
        html_parts.append((content_location, part))
        if any(marker in content_location for marker in LEARNINGS_LOCATION_MARKERS):
            decoded_html = _decode_html_part(part)
            if decoded_html is not None:
                matched_parts.append(
                    (content_location, _sanitize_learnings_html(decoded_html))
                )

    if matched_parts:
        return _serialize_mhtml_parts(matched_parts)

    label = source_label or "<mhtml>"
    fallback_parts: list[tuple[str, str]] = []
    for content_location, part in html_parts:
        if any(
            domain in content_location for domain in IGNORED_FALLBACK_LOCATION_MARKERS
        ):
            continue
        decoded_html = _decode_html_part(part)
        if decoded_html is not None:
            fallback_parts.append(
                (content_location, _sanitize_learnings_html(decoded_html))
            )

    if fallback_parts:
        print(
            f"[WARN] No text/html part matched LEARNINGS_LOCATION_MARKERS in {label}; "
            f"applied full DOM sanitization to {len(fallback_parts)} fallback "
            "text/html part(s).",
            file=sys.stderr,
        )
        return _serialize_mhtml_parts(fallback_parts)

    print(
        f"[WARN] Multipart MHTML {label} had no eligible text/html parts; "
        "falling back to raw text sanitization.",
        file=sys.stderr,
    )
    return None


def process_file(file_path: Path):
    if not file_path.exists():
        print(f"Path not found, skipping: {file_path}")
        return

    if file_path.is_dir():
        targets = sorted(
            p for p in file_path.iterdir() if p.is_file() and ".mhtml" in p.name.lower()
        )
        if not targets:
            print(f"No MHTML files found in {file_path}")
            return
        for target in targets:
            process_file(target)
        return

    raw_bytes = file_path.read_bytes()
    sanitized_bytes = _build_sanitized_mhtml_bytes(
        raw_bytes, source_label=str(file_path)
    )
    if sanitized_bytes is not None:
        file_path.write_bytes(sanitized_bytes)
    else:
        content = raw_bytes.decode("utf-8", errors="ignore")
        if "<" in content and ">" in content:
            sanitized = _sanitize_learnings_html(content)
        else:
            sanitized = sanitize_mhtml(content)
        file_path.write_text(sanitized, encoding="utf-8")

    print(f"Sanitized {file_path}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python scripts/sanitize_gdev_mhtml.py <path-to-mhtml-or-dir>")
        sys.exit(1)
    process_file(Path(sys.argv[1]))
