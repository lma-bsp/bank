"""Company details from the DemocracyCraft company register ("docket").

The register (https://www.democracycraft.net/forums/company-register.2135/) is a forum: one
thread per company, a free-form first post of bold "Label value" lines, and a title such as
"WillowLoans - Corporation" or "Theory, Talion and Partners (DOC-CO-0132)". There is no API, so an
admin pastes a thread URL, we fetch the public page and pre-fill fields. Nothing here is trusted:
the result only fills an editable form, and the admin saves what they see.
"""

import html
import re
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import HTTPException

HOST = "www.democracycraft.net"
TIMEOUT = 10.0
MAX_BYTES = 2_000_000
MAX_HOPS = 3
# Tests swap in an httpx.MockTransport, as with exchange_client.
transport: httpx.AsyncBaseTransport | None = None

# Labels as they appear in the first post -> our field. Posts are free-form, so every one is
# optional and matched loosely.
LABELS = {
    "entity_name": "Entity Name",
    "ingame_firm": "In-game Firm",
    "designee": "Legal Correspondence Designee",
    "firm_type": "Type of Firm",
    "purpose": "Purpose",
}
_PREFIX_RE = re.compile(r"^(Ongoing|Pending|Denied)\s+", re.I)
_DOCKET_RE = re.compile(r"\bDOC-[A-Z]{2}-\d{3,6}\b")
_ECON_RE = re.compile(r'https://economy\.democracycraft\.net/firms/[^\s"<>\']+')


def check_url(url: str) -> str:
    """Only https thread pages on the register's own host, no credentials, no port."""
    try:
        u = urlsplit(url.strip())
        port = u.port
    except ValueError:
        raise HTTPException(400, "not a valid URL") from None
    if (
        u.scheme != "https"
        or u.hostname != HOST
        or u.username
        or u.password
        or port not in (None, 443)
        or not u.path.startswith("/threads/")
    ):
        raise HTTPException(400, f"expected an https://{HOST}/threads/... link")
    return u._replace(fragment="").geturl()


async def fetch(url: str) -> str:
    url = check_url(url)
    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT, transport=transport, follow_redirects=False
        ) as http:
            for _ in range(MAX_HOPS + 1):
                async with http.stream(
                    "GET", url, headers={"user-agent": "bank-invoicing/1.0"}
                ) as r:
                    if r.is_redirect:
                        # XenForo redirects /threads/123/ to the slug URL; re-check every hop.
                        url = check_url(urljoin(url, r.headers.get("location", "")))
                        continue
                    if r.status_code != 200:
                        raise HTTPException(502, f"the docket answered {r.status_code}")
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf += chunk
                        if len(buf) > MAX_BYTES:
                            raise HTTPException(502, "the docket page is too large")
                    return buf.decode(r.encoding or "utf-8", errors="replace")
    except httpx.HTTPError:
        raise HTTPException(502, "could not reach the docket") from None
    raise HTTPException(502, "too many redirects")


def _text(fragment: str) -> str:
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", fragment)
    s = re.sub(r"(?s)<[^>]+>", "", s)
    s = html.unescape(s).replace("​", "").replace("\xa0", " ")
    return "\n".join(re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines())


def parse(page: str, url: str | None = None) -> dict:
    """Fields from a company-register thread page. Missing ones are None."""
    out: dict = {k: None for k in LABELS}
    out.update(docket_no=None, status=None, title=None, economy_link=None, url=url)

    h1 = re.search(r'(?s)<h1 class="p-title-value">(.*?)</h1>', page)
    title = _text(h1.group(1)).strip() if h1 else ""
    if title:
        m = _PREFIX_RE.match(title)
        if m:
            out["status"] = m.group(1).capitalize()
            title = title[m.end() :]
        out["title"] = title[:200]
        d = _DOCKET_RE.search(title)
        out["docket_no"] = d.group(0) if d else None

    # The first post only: replies (e.g. the moderator's decision) must not be read as fields.
    post = re.search(r'(?s)<div class="bbWrapper">(.*?)</article>', page)
    body = post.group(1) if post else ""
    # Drop spoilers (Directors, Share Register tables): they hold people, not company facts.
    flat = _text(re.sub(r'(?s)<div class="bbCodeSpoiler">.*?</div>\s*</div>\s*</div>\s*</div>', "", body))
    lines = [ln for ln in flat.splitlines() if ln]
    for key, label in LABELS.items():
        pat = re.compile(rf"^{re.escape(label)}\s*:?\s*(.*)$", re.I)
        for i, ln in enumerate(lines):
            m = pat.match(ln)
            if not m:
                continue
            val = m.group(1).strip()
            if not val and i + 1 < len(lines):
                val = lines[i + 1].strip()
            out[key] = val[:300] or None
            break
    econ = _ECON_RE.search(body)
    out["economy_link"] = econ.group(0) if econ else None
    # Fall back on the title ("Name - Type") when the labelled lines are absent.
    if title:
        name, sep, kind = title.rpartition(" - ")
        if not sep:
            name, kind = title, ""
        out["entity_name"] = out["entity_name"] or _DOCKET_RE.sub("", name).strip(" ()") or None
        out["firm_type"] = out["firm_type"] or kind.strip() or None
    return out


async def lookup(url: str) -> dict:
    url = check_url(url)
    return parse(await fetch(url), url)
