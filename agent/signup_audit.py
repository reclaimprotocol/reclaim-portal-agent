"""Passive audit of portal pages for account-signup and access-control cues.

This module only fetches public pages with GET requests. It does not submit
forms, create accounts, enter credentials, solve CAPTCHAs, or establish that a
portal is exclusive to current students. A human review is required for every
portal because public-page inspection cannot prove eligibility enforcement.
"""
from __future__ import annotations

import base64
import ipaddress
import http.client
import re
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from agent.signup_signals import public_signup_signal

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


def _public_http_url(raw_url: str) -> tuple[str | None, list[str], str]:
    """Normalize an HTTP(S) URL and return validated public IPs to pin to."""
    value = (raw_url or "").strip()
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None, [], "URL is not a valid HTTP(S) address"
    if parsed.username or parsed.password:
        return None, [], "URL contains embedded credentials"
    try:
        host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except (UnicodeError, ValueError):
        return None, [], "URL hostname or port is invalid"
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return None, [], "Local or internal host blocked by audit safety check"
    try:
        addresses = list(dict.fromkeys(
            item[4][0].split("%", 1)[0]
            for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ))
    except (OSError, ValueError):
        return None, [], "Host did not resolve"
    if not addresses:
        return None, [], "Host did not resolve"
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            return None, [], "Host resolves to a non-public address"
    authority_host = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        authority_host = f"{authority_host}:{parsed.port}"
    normalized = urlunsplit((parsed.scheme.lower(), authority_host,
                             parsed.path or "/", parsed.query, ""))
    return normalized, addresses, ""


def _pinned_http_get(
    url: str, address: str, *, proxy_url: str = "", proxy_address: str = "",
) -> tuple[int, dict[str, str], bytes]:
    """GET to a validated target IP directly or through a pinned HTTP proxy."""
    parsed = urlsplit(url)
    hostname = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    path = quote(path, safe="/%?&=:@!$'()*+,;~%-._")
    host_header = f"[{hostname}]" if ":" in hostname else hostname
    if port != (443 if parsed.scheme == "https" else 80):
        host_header = f"{host_header}:{port}"
    tunnel_socket = None
    if proxy_url:
        proxy = urlsplit(proxy_url)
        proxy_port = proxy.port or 80
        if proxy.scheme != "http" or not proxy_address:
            raise ValueError("Unsupported or unvalidated proxy endpoint")
        tunnel_socket = socket.create_connection((proxy_address, proxy_port), timeout=15)
        tunnel_socket.settimeout(15)
        connect_host = f"[{address}]" if ":" in address else address
        connect_headers = [
            f"CONNECT {connect_host}:{port} HTTP/1.1",
            f"Host: {connect_host}:{port}",
            "Proxy-Connection: keep-alive",
        ]
        if proxy.username is not None:
            credentials = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}"
            encoded = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
            connect_headers.append(f"Proxy-Authorization: Basic {encoded}")
        tunnel_socket.sendall(("\r\n".join(connect_headers) + "\r\n\r\n").encode("ascii"))
        connect_response = http.client.HTTPResponse(tunnel_socket)
        connect_response.begin()
        if connect_response.status != 200:
            status = connect_response.status
            connect_response.close()
            tunnel_socket.close()
            raise OSError(f"Proxy tunnel returned HTTP {status}")
        connect_response.close()
    raw_socket = tunnel_socket or socket.create_connection((address, port), timeout=15)
    try:
        raw_socket.settimeout(15)
        if parsed.scheme == "https":
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            raw_socket = context.wrap_socket(raw_socket, server_hostname=hostname)
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {host_header}\r\n"
            f"User-Agent: {_USER_AGENT}\r\nAccept: text/html,application/xhtml+xml,*/*;q=0.8\r\n"
            "Accept-Encoding: identity\r\nConnection: close\r\n\r\n"
        ).encode("ascii", errors="strict")
        raw_socket.sendall(request)
        response = http.client.HTTPResponse(raw_socket)
        response.begin()
        headers: dict[str, str] = {}
        for key, value in response.getheaders():
            normalized_key = key.lower()
            headers[normalized_key] = ", ".join(
                item for item in (headers.get(normalized_key), value) if item)
        body = response.read(_MAX_BODY_BYTES)
        return response.status, headers, body
    finally:
        raw_socket.close()


def _decode_html(body: bytes, headers: dict[str, str]) -> str:
    content_type = headers.get("content-type", "")
    match = re.search(r"charset\s*=\s*['\"]?([\w-]+)", content_type, re.I)
    charset = match.group(1) if match else ""
    if not charset:
        meta = BeautifulSoup(body[:8192], "html.parser").find(
            "meta", attrs={"charset": True})
        charset = str(meta.get("charset", "")) if meta else ""
    if not charset:
        try:
            from bs4 import UnicodeDammit
            charset = UnicodeDammit(body, is_html=True).original_encoding or ""
        except Exception:
            charset = ""
    return body.decode(charset or "utf-8", errors="replace")


def _bounded_get(url: str, proxy_candidates: list[tuple[str, dict[str, str]]] | None = None):
    """GET one URL using validated/pinned public IPs and same-host redirects."""
    original_host = (urlsplit(url).hostname or "").lower().rstrip(".")
    current = url
    for redirect_count in range(4):
        safe_url, addresses, reason = _public_http_url(current)
        if not safe_url:
            return None, "", {}, reason
        if (urlsplit(safe_url).hostname or "").lower().rstrip(".") != original_host:
            return None, "", {}, "Redirect to another host was not followed"
        routes: list[tuple[str, str]] = []
        if proxy_candidates:
            for _provider, proxies in proxy_candidates:
                proxy_url = str(proxies.get(urlsplit(safe_url).scheme, "") or "")
                if not proxy_url:
                    continue
                proxy_parts = urlsplit(proxy_url)
                proxy_host = proxy_parts.hostname or ""
                proxy_authority = f"[{proxy_host}]" if ":" in proxy_host else proxy_host
                if proxy_parts.port is not None:
                    proxy_authority = f"{proxy_authority}:{proxy_parts.port}"
                proxy_validation_url = urlunsplit((proxy_parts.scheme, proxy_authority, "/", "", ""))
                safe_proxy, proxy_addresses, _proxy_reason = _public_http_url(
                    proxy_validation_url)
                if safe_proxy and proxy_parts.scheme == "http":
                    routes.extend((proxy_url, proxy_address)
                                  for proxy_address in proxy_addresses)
        if not proxy_candidates:
            routes = [("", "")]
        result = None
        for address in addresses:
            for proxy_url, proxy_address in routes:
                try:
                    result = _pinned_http_get(
                        safe_url, address, proxy_url=proxy_url,
                        proxy_address=proxy_address,
                    )
                    break
                except (OSError, ssl.SSLError, http.client.HTTPException, ValueError):
                    continue
            if result is not None:
                break
        if result is None:
            error = "Configured proxy routes failed" if proxy_candidates else "Page fetch failed"
            return None, "", {}, error
        status, headers, body = result
        if status in {301, 302, 303, 307, 308}:
            location = headers.get("location", "")
            if not location or redirect_count == 3:
                return None, "", {}, "Redirect could not be safely followed"
            next_url = urljoin(safe_url, location)
            if (urlsplit(next_url).hostname or "").lower().rstrip(".") != original_host:
                return None, "", {}, "Redirect to another host was not followed"
            current = next_url
            continue
        return status, _decode_html(body, headers), headers, ""
    return None, "", {}, "Redirect limit reached"


def _is_moodle_page(html: str, page_url: str, headers: dict[str, str]) -> bool:
    lowered = html.casefold()
    cookie = headers.get("set-cookie", "").casefold()
    return any(marker in lowered for marker in (
        "m.cfg", "moodle_session", "moodlesession", "/theme/styles.php",
        "/theme/yui_combo.php", 'name="generator" content="moodle"',
    )) or "moodlesession" in cookie or "/login/index.php" in (urlsplit(page_url).path or "").casefold()


def _extract_signals(
    html: str, page_url: str, headers: dict[str, str] | None = None,
) -> tuple[list[str], list[str], bool, bool, bool, bool]:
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
    # Moodle often hides its signup link. Detect the app from the page/cookie,
    # then resolve signup.php relative to its /login/ installation directory.
    moodle = _is_moodle_page(html, page_url, headers or {})
    path = urlsplit(page_url).path or ""
    if moodle and re.search(r"/login/(?:index\.php)?$", path, re.I):
        signup_links.append(urljoin(page_url, "signup.php"))
    return (
        list(dict.fromkeys(signup_links))[:_MAX_SIGNUP_LINKS],
        list(dict.fromkeys(signup_labels))[:_MAX_SIGNUP_LINKS],
        bool(_SIGNUP_TEXT_RE.search(text) or public_signup_signal(html, page_url)),
        bool(_DOMAIN_RESTRICTION_RE.search(text)),
        bool(_SSO_RE.search(text) or _INVITE_RE.search(text)),
        moodle,
    )


def _registration_form_visible(html: str, *, moodle: bool = False) -> bool:
    soup = BeautifulSoup(html, "html.parser")
    for form in soup.find_all("form"):
        fields = form.find_all(["input", "select"])
        field_names = [
            " ".join(str(field.get(key, "")) for key in ("name", "id", "autocomplete")).casefold()
            for field in fields
        ]
        if moodle and any(
            str(field.get(key, "")).casefold() in {"email2", "id_email2"}
            for field in fields for key in ("name", "id")
        ):
            return True
        has_password = any((field.get("type") or "").lower() == "password" for field in fields)
        has_identity = any(
            "email" in " ".join(str(field.get(key, "")) for key in ("type", "name", "id", "autocomplete")).lower()
            or any(token in " ".join(str(field.get(key, "")) for key in ("name", "id")).lower()
                   for token in ("username", "user_name", "studentid"))
            for field in fields
        )
        password_confirmation = any(
            token in name for name in field_names
            for token in ("password2", "password_confirm", "confirm_password", "retype_password")
        )
        email_confirmation = any(
            token in name for name in field_names
            for token in ("email2", "email_confirm", "confirm_email", "retype_email")
        )
        form_text = " ".join(form.get_text(" ", strip=True).split())
        submit_text = " ".join(
            str(field.get(key, "")) for field in form.find_all(["button", "input"])
            for key in ("value", "aria-label", "title")
        )
        action = str(form.get("action", ""))
        signup_cue = bool(
            _SIGNUP_TEXT_RE.search(" ".join((form_text, submit_text, action)))
            or _SIGNUP_PATH_RE.search(action)
        )
        if has_password and has_identity and (
            signup_cue or password_confirmation or email_confirmation
        ):
            return True
    return False


def audit_portal(
    portal: PortalInput,
    proxy_candidates: list[tuple[str, dict[str, str]]] | None = None,
) -> dict[str, str]:
    """Passively inspect a portal and limited same-host signup routes."""
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    output = {
        "signup_access_status": "audit_inconclusive",
        "manual_review_required": "true",
        "signup_evidence": "",
        "signup_checked_at": checked_at,
        "signup_audit_note": "Student-only eligibility is not established by a public-page scan; verify with the institution or an authorized controlled test.",
    }
    page_url, _addresses, safety_reason = _public_http_url(portal.portal_url)
    if not page_url:
        output["signup_evidence"] = safety_reason
        return output

    try:
        status_code, html, page_headers, error = _bounded_get(page_url, proxy_candidates)
        if error:
            output["signup_evidence"] = error
            return output
        signup_links, labels, signup_text, domain_claim, sso_or_invite, moodle = _extract_signals(
            html, page_url, page_headers)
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
            safe_signup_url, _signup_addresses, reason = _public_http_url(signup_url)
            if not safe_signup_url:
                signup_fetch_errors.append(reason)
                continue
            code, signup_html, signup_headers, signup_error = _bounded_get(
                safe_signup_url, proxy_candidates)
            if signup_error:
                signup_fetch_errors.append("Signup page could not be fetched safely")
                continue
            signup_page_text = BeautifulSoup(signup_html, "html.parser").get_text(" ", strip=True)
            if code and 200 <= code < 300:
                signup_form = _registration_form_visible(
                    signup_html,
                    moodle=moodle or _is_moodle_page(signup_html, safe_signup_url, signup_headers),
                )
                if signup_form:
                    reachable_signup = True
                    evidence.append("Signup-like identity/password form is publicly visible; eligibility still needs human verification")
                else:
                    evidence.append("Signup route responded, but no registration form was detected")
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
        if (signup_text or signup_links) and not reachable_signup:
            output["signup_access_status"] = "signup_language_found_route_unverified"
    except (OSError, ssl.SSLError, http.client.HTTPException):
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
