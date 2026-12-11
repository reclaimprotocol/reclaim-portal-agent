"""Passive audit of portal pages for account-signup and access-control cues.

This module only fetches public pages with GET requests. It does not submit
forms, create accounts, enter credentials, solve CAPTCHAs, or establish that a
portal is exclusive to current students. A human review is required for every
portal because public-page inspection cannot prove eligibility enforcement.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

_SIGNUP_TEXT_RE = re.compile(
    r"\b(create (?:an? )?account|register(?:ation)?|sign[ -]?up|"
    r"self[ -]?register|new account|create user|registrarse|crear cuenta|"
    r"cadastre[ -]?se|criar conta|créer un compte|créer compte|"
    r"kayıt ol|hesap oluştur|会員登録|新規登録|สมัครสมาชิก|ลงทะเบียน)\b|"
    r"إنشاء حساب", re.I,
)
_SIGNUP_PATH_RE = re.compile(r"(?:signup|sign-up|register|registration|create-account)", re.I)
_DOMAIN_RESTRICTION_RE = re.compile(
    r"(?:institutional|university|college|school|student)[\w -]{0,35}"
    r"(?:email|e-mail|domain)|(?:email|e-mail)[\w -]{0,35}"
    r"(?:domain|institutional|university|college|school)", re.I,
)
_SSO_RE = re.compile(r"\b(single sign[ -]?on|SAML|Shibboleth|institutional SSO|campus SSO)\b", re.I)
_INVITE_RE = re.compile(r"\b(invitation required|invite code|access code required)\b", re.I)
_MAX_BODY_BYTES = 512 * 1024
_MAX_SIGNUP_LINKS = 3
_USER_AGENT = "GenieV3-PassiveSignupAudit/1.0 (+read-only; no form submission)"


@dataclass(frozen=True)
class PortalInput:
    org_id: str
    org_name: str
    country: str
    website: str
    portal_url: str
    tnc_url: str
    source_tab: str = ""
    source_row: str = ""


def _public_http_url(raw_url: str) -> tuple[str | None, str]:
    """Normalize an HTTP(S) URL and reject localhost/private/reserved targets."""
    value = (raw_url or "").strip()
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None, "URL is not a valid HTTP(S) address"
    if parsed.username or parsed.password:
        return None, "URL contains embedded credentials"
    host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return None, "Local or internal host blocked by audit safety check"
    try:
        addresses = {item[4][0].split("%", 1)[0] for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
    except (OSError, ValueError):
        return None, "Host did not resolve"
    if not addresses:
        return None, "Host did not resolve"
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            return None, "Host resolves to a non-public address"
    normalized = urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path or "/", parsed.query, ""))
    return normalized, ""


def _bounded_get(session: requests.Session, url: str, proxy_candidates: list[tuple[str, dict[str, str]]]):
    """GET one URL, with bounded body and same-host redirects only."""
    original_host = (urlsplit(url).hostname or "").lower().rstrip(".")
    current = url
    response = None
    for redirect_count in range(4):
        safe_url, reason = _public_http_url(current)
        if not safe_url:
            return None, "", reason
        if (urlsplit(safe_url).hostname or "").lower().rstrip(".") != original_host:
            return None, "", "Redirect to another host was not followed"
        proxy_list = proxy_candidates or [("direct", {})]
        errors = []
        for _, proxies in proxy_list:
            try:
                response = session.get(
                    safe_url, headers={"User-Agent": _USER_AGENT}, timeout=(8, 15),
                    allow_redirects=False, stream=True, proxies=proxies or None,
                )
                if response.status_code == 407:
                    response.close()
                    response = None
                    continue
                break
            except requests.RequestException:
                errors.append("request failed")
        if response is None:
            return None, "", "Page fetch failed" if errors else "Page fetch failed"
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get("Location", "")
            response.close()
            if not location or redirect_count == 3:
                return None, "", "Redirect could not be safely followed"
            next_url = urljoin(safe_url, location)
            if (urlsplit(next_url).hostname or "").lower().rstrip(".") != original_host:
                return None, "", "Redirect to another host was not followed"
            current = next_url
            response = None
            continue
        body = bytearray()
        try:
            for chunk in response.iter_content(chunk_size=16 * 1024):
                if not chunk:
                    continue
                body.extend(chunk)
                if len(body) >= _MAX_BODY_BYTES:
                    del body[_MAX_BODY_BYTES:]
                    break
            text = bytes(body).decode(response.encoding or "utf-8", errors="replace")
            return response.status_code, text, ""
        finally:
            response.close()
    return None, "", "Redirect limit reached"


def _extract_signals(html: str, page_url: str) -> tuple[list[str], list[str], bool, bool, bool]:
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    signup_links: list[str] = []
    signup_labels: list[str] = []
    page_host = (urlsplit(page_url).hostname or "").lower().rstrip(".")
    for anchor in soup.find_all("a", href=True):
        label = " ".join(anchor.get_text(" ", strip=True).split())
        target = urljoin(page_url, str(anchor.get("href", "")))
        target_parts = urlsplit(target)
        if target_parts.scheme not in {"http", "https"}:
            continue
        target_host = (target_parts.hostname or "").lower().rstrip(".")
        if target_host != page_host:
            continue
        path = target_parts.path or ""
        if _SIGNUP_TEXT_RE.search(label) or _SIGNUP_PATH_RE.search(path):
            signup_links.append(target)
            if label:
                signup_labels.append(label[:100])
    for form in soup.find_all("form", action=True):
        action = urljoin(page_url, str(form.get("action", "")))
        form_host = (urlsplit(action).hostname or "").lower().rstrip(".")
        label_text = " ".join(form.get_text(" ", strip=True).split())
        if form_host == page_host and (
            _SIGNUP_PATH_RE.search(urlsplit(action).path or "")
            or _SIGNUP_TEXT_RE.search(label_text)
        ):
            signup_links.append(action)
    # Moodle's self-registration endpoint may be configured without a visible link.
    path = (urlsplit(page_url).path or "").lower()
    if "moodle" in page_url.lower() and "/login/" in path:
        signup_links.append(urljoin(page_url, "/login/signup.php"))
    return (
        list(dict.fromkeys(signup_links))[:_MAX_SIGNUP_LINKS],
        list(dict.fromkeys(signup_labels))[:_MAX_SIGNUP_LINKS],
        bool(_SIGNUP_TEXT_RE.search(text)),
        bool(_DOMAIN_RESTRICTION_RE.search(text)),
        bool(_SSO_RE.search(text) or _INVITE_RE.search(text)),
    )


def _registration_form_visible(html: str) -> bool:
    soup = BeautifulSoup(html, "html.parser")
    for form in soup.find_all("form"):
        fields = form.find_all(["input", "select"])
        has_password = any((field.get("type") or "").lower() == "password" for field in fields)
        has_identity = any(
            "email" in " ".join(str(field.get(key, "")) for key in ("type", "name", "id", "autocomplete")).lower()
            or any(token in " ".join(str(field.get(key, "")) for key in ("name", "id")).lower()
                   for token in ("username", "user_name", "studentid"))
            for field in fields
        )
        if has_password and has_identity:
            return True
    return False


def audit_portal(portal: PortalInput, proxy_candidates: list[tuple[str, dict[str, str]]] | None = None) -> dict[str, str]:
    """Passively inspect a portal and limited same-host signup routes."""
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    output = {
        "signup_access_status": "audit_inconclusive",
        "manual_review_required": "true",
        "signup_evidence": "",
        "signup_checked_at": checked_at,
        "signup_audit_note": "Student-only eligibility is not established by a public-page scan; verify with the institution or an authorized controlled test.",
    }
    page_url, safety_reason = _public_http_url(portal.portal_url)
    if not page_url:
        output["signup_evidence"] = safety_reason
        return output

    try:
        with requests.Session() as session:
            status_code, html, error = _bounded_get(session, page_url, proxy_candidates or [])
            if error:
                output["signup_evidence"] = error
                return output
            signup_links, labels, signup_text, domain_claim, sso_or_invite = _extract_signals(html, page_url)
            evidence = []
            if status_code:
                evidence.append(f"Login page HTTP {status_code}")
            if signup_text or signup_links:
                evidence.append("Public page exposes account-registration language or route")
            if domain_claim:
                evidence.append("Page claims an institutional email/domain restriction; not independently verified")
            if sso_or_invite:
                evidence.append("SSO or invitation cue found; does not prove current-student eligibility")
            if labels:
                evidence.append("Signup link label(s): " + "; ".join(labels))

            reachable_signup = False
            signup_fetch_errors = []
            for signup_url in signup_links:
                safe_signup_url, reason = _public_http_url(signup_url)
                if not safe_signup_url:
                    signup_fetch_errors.append(reason)
                    continue
                code, signup_html, signup_error = _bounded_get(session, safe_signup_url, proxy_candidates or [])
                if signup_error:
                    signup_fetch_errors.append("Signup page could not be fetched safely")
                    continue
                signup_page_text = BeautifulSoup(signup_html, "html.parser").get_text(" ", strip=True)
                if code and 200 <= code < 300:
                    reachable_signup = True
                    evidence.append("Same-site signup URL responded successfully; this alone does not prove registration is enabled")
                    if _registration_form_visible(signup_html):
                        evidence.append("Signup-like identity/password form is publicly visible; eligibility still needs human verification")
                if _DOMAIN_RESTRICTION_RE.search(signup_page_text):
                    domain_claim = True
                    evidence.append("Signup page claims an institutional email/domain restriction; not independently verified")
                if code and not 200 <= code < 300:
                    evidence.append(f"Same-site signup URL returned HTTP {code}")

            if reachable_signup and domain_claim:
                output["signup_access_status"] = "signup_route_reachable_domain_restriction_claimed"
            elif reachable_signup:
                output["signup_access_status"] = "signup_route_reachable_manual_verification_needed"
            elif domain_claim:
                output["signup_access_status"] = "institution_domain_restriction_claimed"
            elif sso_or_invite:
                output["signup_access_status"] = "sso_or_invitation_cue_only"
            else:
                output["signup_access_status"] = "no_public_signup_signal_exclusivity_unverified"
            if signup_fetch_errors:
                evidence.extend(signup_fetch_errors)
                if not reachable_signup:
                    output["signup_access_status"] = "audit_inconclusive"
            output["signup_evidence"] = "; ".join(dict.fromkeys(evidence)) or "No signup or eligibility restriction could be verified from the public page"
            if signup_text and not signup_links and not reachable_signup:
                output["signup_access_status"] = "signup_language_found_route_unverified"
    except requests.RequestException:
        output["signup_evidence"] = "Page fetch failed"
    except Exception as exc:  # Keep one malformed target from aborting a batch.
        output["signup_evidence"] = f"Audit could not complete ({type(exc).__name__})"
    return output


def audit_portals(portals: list[PortalInput], country_proxy_factory=None, max_workers: int = 6,
                  progress_callback=None) -> list[dict[str, str]]:
    """Audit rows concurrently while keeping output order stable."""
    def work(portal: PortalInput) -> dict[str, str]:
        proxy_candidates = []
        if country_proxy_factory:
            try:
                proxy_candidates = country_proxy_factory(portal.country, portal.portal_url)
            except Exception:
                proxy_candidates = []
        return audit_portal(portal, proxy_candidates)

    results: list[dict[str, str] | None] = [None] * len(portals)
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futures = {pool.submit(work, portal): index for index, portal in enumerate(portals)}
        completed = 0
        for future in as_completed(futures):
            results[futures[future]] = future.result()
            completed += 1
            if progress_callback:
                progress_callback(completed, len(portals))
    return [result or {} for result in results]
