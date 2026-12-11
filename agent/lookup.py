"""Genie-V3 · Single-domain lookup.

Give it one university domain and it returns that university's student portals
and the legal documents governing them — no spreadsheet, no org ID, no batch.

    .venv/bin/python -m agent.lookup buet.ac.bd
    .venv/bin/python -m agent.lookup sgu.edu.vn --name "Saigon University"
    .venv/bin/python -m agent.lookup unifran.edu.br --portals-only
    .venv/bin/python -m agent.lookup kbu.ac.th --json > result.json

Or from Python:

    from agent.lookup import find_portals
    result = await find_portals("buet.ac.bd")

WHY THIS IS A SEPARATE ENTRY POINT
----------------------------------
`v3_orchestrator` is sheet-driven end to end: it reads rows from Google Sheets,
writes CSVs under a run-wide date stamp, and records each organisation into the
resume shield. None of that belongs in a one-off lookup — a person checking a
single university should not need OAuth credentials, and should not have their
answer appended to a batch deliverable.

So this module reuses the same COMPONENTS (crawler, filter, cascade, guardrails,
portal-level harvest, graph matcher) in the same order, but returns a plain dict
instead of writing anywhere. The only shared mutable state it touches is the
Layer-5 vendor cache, and only for reading.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import os
import re
import sys
import weakref
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    from dotenv import load_dotenv; load_dotenv(ROOT / ".env")
except Exception:  # noqa: BLE001
    pass

from agent.crawler import (extract_static_university_links,     # noqa: E402
                           extract_targeted_university_links,
                           extract_links_from_evidence_pages)
from agent.filters import LocalKnowledgeMatrixFilter            # noqa: E402
from agent.graph_matcher import (GraphComplianceMatcher,           # noqa: E402
                                 DISTANCE_NATIVE_CRAWL, DISTANCE_SEARCH_FALLBACK,
                                 registrable_root)
from agent.guardrails import (verify_portal_endpoint_final,     # noqa: E402
                              verify_student_login_surface,
                              verify_student_login_surface_rendered,
                              verify_student_login_surface_hybrid, portal_url_allowed,
                              portal_dedupe_key, canonical_portal_url,
                              transport_ok, REQUIRE_HTTPS)
from agent.memory_cache import MemoryCache, signature           # noqa: E402
from agent.openai_cascade import execute_model_cascade          # noqa: E402
from agent.schemas import DiscoveredPortal, IntegratedDiscoveryOutput  # noqa: E402
from agent.search_fallback import (build_login_endpoint_query,  # noqa: E402
                                   build_student_system_followup_query,
                                   execute_search_fallback)
from agent.v3_orchestrator import (harvest_portal_legal_links,  # noqa: E402
                                   UniversityRow, GUARDRAIL_TIMEOUT_S,
                                   GUARDRAIL_RETRY_S)

logger = logging.getLogger("genie.lookup")

# Successful fast-pass results are immutable JSON-shaped dictionaries. Reusing
# them avoids repeating browser/search/model work when duplicate domains occur
# in a sheet. Deep mode deliberately remains uncached for diagnosis/retries.
_FAST_RESULT_CACHE: dict[tuple[str, str, bool, bool], dict[str, Any]] = {}

# Fast mode is a balanced first pass, not a race to mark rows complete.  These
# limits keep worst-case throughput near 10-15 organisations per 10 minutes
# with three sheet workers while preserving enough search and rendered-login
# coverage for unfamiliar countries and JavaScript-only student portals.
FAST_STATIC_TIMEOUT_S = max(
    4, int(os.getenv("GENIE_FAST_STATIC_TIMEOUT_SECONDS", "8")))
FAST_SEARCH_TIMEOUT_S = max(
    20, int(os.getenv("GENIE_FAST_SEARCH_TIMEOUT_SECONDS", "60")))
FAST_CANDIDATE_CAP = max(8, int(os.getenv("GENIE_FAST_CANDIDATE_CAP", "24")))
FAST_SEARCH_CANDIDATE_RESERVE = max(
    1, int(os.getenv("GENIE_FAST_SEARCH_CANDIDATE_RESERVE", "8")))
FAST_ENDPOINT_TIMEOUT_S = max(
    5, int(os.getenv("GENIE_FAST_ENDPOINT_TIMEOUT_SECONDS", "8")))
FAST_LOGIN_TIMEOUT_S = max(
    5, int(os.getenv("GENIE_FAST_LOGIN_TIMEOUT_SECONDS", "8")))
FAST_RENDER_LIMIT = max(0, int(os.getenv("GENIE_FAST_RENDER_LIMIT", "2")))
STABLE_FAST_RENDER_LIMIT = max(
    FAST_RENDER_LIMIT, int(os.getenv("GENIE_STABLE_FAST_RENDER_LIMIT", "4")))
FAST_RENDER_TIMEOUT_S = max(
    5, int(os.getenv("GENIE_FAST_RENDER_TIMEOUT_SECONDS", "15")))

_DIRECT_LOGIN_HINT_RE = re.compile(
    r"(?:login|logon|sign[\s_-]?in|auth(?:enticate|entication)?|sso|"
    r"moodle|canvas|blackboard|brightspace|lms|manaba|portal|"
    r"(?:^|[./_-])my(?:[./_-]|$))", re.I)

# Independent lookups may run in parallel, but each one starts a heavyweight
# Crawl4AI/Chromium session.  Serialising this one fragile stage avoids browser
# collisions while model calls, web search, and endpoint verification continue
# concurrently after a crawl completes.
_browser_sems: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


def _get_browser_sem() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _browser_sems.get(loop)
    if semaphore is None:
        limit = max(1, int(os.getenv("GENIE_LOOKUP_BROWSER_CONCURRENCY", "1")))
        semaphore = asyncio.Semaphore(limit)
        _browser_sems[loop] = semaphore
    return semaphore


def _clean_domain(raw: str) -> str:
    """Accept 'buet.ac.bd', 'https://buet.ac.bd/x', or 'www.buet.ac.bd/'."""
    d = (raw or "").strip()
    if "://" in d:
        d = urlsplit(d).netloc
    d = d.split("/")[0].split("@")[-1].split(":")[0].strip().strip(".")
    return d[4:] if d.startswith("www.") else d


def _crawl_target(raw: str) -> str:
    """Preserve the operator-supplied hostname for the first crawl.

    Many Japanese university bare domains have no DNS record while their
    published ``www`` host works.  Domain normalisation is still useful for
    ownership comparisons and search, but it must not rewrite the fetch URL.
    """
    value = (raw or "").strip()
    if not value:
        return value
    if "://" in value:
        return value
    return "https://" + value.lstrip("/")


def _is_university_host(url: str, official_domain: str) -> bool:
    """True for the official host or one of its institutional subdomains."""
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    root = _clean_domain(official_domain).lower()
    return bool(host and root and (host == root or host.endswith("." + root)))


def _direct_login_candidates(
    candidates: list[dict[str, Any]], official_domain: str,
) -> list[DiscoveredPortal]:
    """Preserve explicit university login endpoints before verification.

    This does not bypass validation: the URL still needs a live same-host HTTPS
    endpoint, credentials UI and student/academic evidence below.
    """
    found: list[DiscoveredPortal] = []
    seen: set[str] = set()
    for candidate in candidates:
        url = str(candidate.get("url") or "").strip()
        text = str(candidate.get("text") or "")
        if not url or url in seen or not _is_university_host(url, official_domain):
            continue
        parts = urlsplit(url)
        if not _DIRECT_LOGIN_HINT_RE.search(
                f"{parts.netloc}{parts.path}?{parts.query} {text}"):
            continue
        seen.add(url)
        found.append(DiscoveredPortal(
            category="General Student Login",
            exact_url=url,
            portal_system_name=text[:120] or "University login",
        ))
    return found


def _merge_portals(*groups: list[DiscoveredPortal]) -> list[DiscoveredPortal]:
    merged: list[DiscoveredPortal] = []
    seen: set[str] = set()
    for group in groups:
        for portal in group:
            key = portal.exact_url.rstrip("/").lower()
            if key and key not in seen:
                seen.add(key)
                merged.append(portal)
    return merged


def _balanced_render_indexes(
    eligible: list[tuple[Any, Any]],
    static_checks: list[tuple[bool, str, str]],
    *, limit: int = FAST_RENDER_LIMIT,
) -> list[int]:
    """Choose a few strong static failures for bounded Chromium recovery.

    Fast mode first checks every candidate over HTTP. JavaScript-only LMS/SSO
    pages would otherwise be lost, including a second system beside an already
    verified static portal. Render only portal-looking URLs, in model/ranker
    order, and cap the work per row.
    """
    if limit <= 0:
        return []
    # Once a static portal is already verified, spend only one render on a
    # possible second application (for example LMS beside the student ERP).
    # When static verification found nothing, use the full bounded allowance.
    budget = 1 if any(check[0] for check in static_checks) else limit
    selected: list[int] = []
    for index, ((portal, _endpoint_check), check) in enumerate(
            zip(eligible, static_checks)):
        if check[0]:
            continue
        if "public signup signal:" in check[1].casefold():
            continue
        if not _DIRECT_LOGIN_HINT_RE.search(str(portal.exact_url)):
            continue
        selected.append(index)
        if len(selected) >= budget:
            break
    return selected


def _merge_candidate_sources(
    crawl_candidates: list[dict[str, Any]],
    search_candidates: list[dict[str, Any]],
    *, fast_mode: bool,
) -> list[dict[str, Any]]:
    """Keep a reserved slice for web-search hits in fast mode.

    Crawl pages can contain dozens of links and previously consumed the whole
    fast candidate budget before search hits were considered. Search receives
    a bounded reserved share, with remaining slots filled in crawl/search order.
    """
    if not fast_mode:
        cap = None
    else:
        cap = FAST_CANDIDATE_CAP
    crawl_quota = (max(0, cap - min(FAST_SEARCH_CANDIDATE_RESERVE,
                                  len(search_candidates)))
                   if cap is not None else len(crawl_candidates))
    search_quota = (min(FAST_SEARCH_CANDIDATE_RESERVE, len(search_candidates))
                    if cap is not None else len(search_candidates))
    ordered = (crawl_candidates[:crawl_quota] + search_candidates[:search_quota]
               + crawl_candidates[crawl_quota:] + search_candidates[search_quota:])
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in ordered:
        key = str(candidate.get("url") or "").rstrip("/").casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(candidate)
        if cap is not None and len(merged) >= cap:
            break
    return merged


def _portal_application_key(url: str) -> str:
    """Treat one hostname as one deployed portal application.

    A single LMS commonly advertises `/login`, `/saml/login`, `/xlogin`, and
    language-specific OAuth routes.  They are authentication mechanisms for
    the same application, not separate portals, and should occupy one sheet
    row.  Third-party multi-tenant hosts are processed per university lookup,
    so this consolidation cannot merge different institutions.
    """
    return (urlsplit(url).hostname or "").lower()


def _portal_entry_rank(url: str) -> tuple[int, int]:
    """Prefer the simplest reusable entry URL for one portal application."""
    parsed = urlsplit(url)
    path = (parsed.path or "/").lower().rstrip("/")
    score = 0
    if re.search(r"/(?:account/)?login(?:\.[a-z0-9]+)?$", path):
        score += 80
    if path.endswith("/portal/login"):
        score += 30
    if any(part in path for part in ("/saml/", "/oauth/", "/cas/", "/xlogin")):
        score -= 25
    if parsed.query:
        score -= 15
    return score, -len(url)


async def find_portals(
    domain: str,
    *,
    name: str = "",
    country: str = "",
    portals_only: bool = False,
    page_timeout_ms: int = 30_000,
    use_search_fallback: bool = True,
    fast_mode: bool = False,
    stable_fast: bool = False,
    _targeted_endpoint_rescue: bool = False,
) -> dict[str, Any]:
    """Discover portals for one university domain.

    Args:
        domain: bare domain or any URL on it.
        name: institution name. Improves model accuracy; the domain is used
            when omitted, which is usually good enough.
        country: used to pick the residential-proxy exit when the domain
            carries no ccTLD (a .com/.org university still needs a local exit).
        portals_only: skip all compliance work — no portal-level crawl, no
            graph matching. Roughly halves the runtime.
        use_search_fallback: include hosted web search as an independent
            discovery source alongside the crawl.
        fast_mode: bounded first pass using static HTTP discovery and short
            verification budgets instead of the full-depth browser crawl.
        stable_fast: in fast mode, permit a small, bounded set of Chromium
            recoveries for JavaScript-only student login pages.

    Returns a dict with `domain`, `portals` (each with `tnc_url` unless
    `portals_only`), and a `stats` block explaining what happened.
    """
    supplied_domain = domain
    crawl_target = _crawl_target(supplied_domain)
    domain = _clean_domain(supplied_domain)
    if not domain:
        return {"domain": "", "portals": [], "error": "no domain given"}
    if fast_mode:
        # Research sheets often contain a departmental hostname which is dead
        # while the institution's registrable root is the public site. Use the
        # root in the bounded pass; deep mode retains the exact supplied host.
        domain = registrable_root(domain)
        crawl_target = _crawl_target(domain)
        page_timeout_ms = min(page_timeout_ms, 10_000)

    cache_key = (domain.lower(), country.lower(), portals_only, stable_fast)
    if fast_mode and cache_key in _FAST_RESULT_CACHE:
        cached = copy.deepcopy(_FAST_RESULT_CACHE[cache_key])
        cached["name"] = name or cached.get("name") or domain
        cached.setdefault("stats", {})["fast_cache_hit"] = True
        return cached

    row = UniversityRow(row=0, org_id="lookup", name=name or domain,
                        domain=domain, country=country)
    lkm = LocalKnowledgeMatrixFilter()
    cache = MemoryCache()
    matcher = GraphComplianceMatcher(
        saas_roots={e["root"] for e in (lkm.kb.get("saas_infra_whitelist") or [])
                    if e.get("root")},
        learned_keywords=lkm.kb.get("learned_legal_keywords") or [])
    stats: dict[str, Any] = {"crawled_links": 0, "candidates": 0,
                             "used_search": False, "search_reason": "",
                             "dead_portals": 0,
                             "rejected_non_web_urls": 0,
                             "rejected_non_login_pages": 0,
                             "rejected_non_student_portals": 0,
                             "rejected_external_redirects": 0,
                             "review_candidates": []}
    stats["discovery_mode"] = (
        "deep" if not fast_mode else "stable-fast" if stable_fast else "fast")

    async def alternate_search() -> dict[str, Any]:
        """Run one distinct search after the initial candidate path failed."""
        rescued = await find_portals(
            domain, name=name, country=country, portals_only=portals_only,
            page_timeout_ms=page_timeout_ms, use_search_fallback=use_search_fallback,
            fast_mode=fast_mode, stable_fast=stable_fast,
            _targeted_endpoint_rescue=True,
        )
        rescued_stats = rescued.setdefault("stats", {})
        prior = stats.get("review_candidates") or []
        current = rescued_stats.get("review_candidates") or []
        seen_review = {str(item.get("url") or "").rstrip("/").casefold()
                       for item in current}
        rescued_stats["review_candidates"] = current + [
            item for item in prior
            if str(item.get("url") or "").rstrip("/").casefold() not in seen_review
        ][:max(0, 8 - len(current))]
        rescued_stats["initial_candidates_rejected"] = len(prior)
        return rescued

    # 1. run discovery sources in parallel -------------------------------
    if _targeted_endpoint_rescue:
        stats["search_reason"] = "alternate student-system query after initial verification failed"
        hits = await execute_search_fallback(
            row.name, domain,
            query=build_student_system_followup_query(row.name, domain, country),
            max_results=8, country=country,
            timeout_seconds=FAST_SEARCH_TIMEOUT_S if fast_mode else 90,
            search_context_size="medium",
        )
        stats["used_search"] = True
        official_evidence_pages = [
            str(hit.get("url") or "") for hit in hits
            if _is_university_host(str(hit.get("url") or ""), domain)
        ]
        if official_evidence_pages:
            evidence_links = await extract_links_from_evidence_pages(
                official_evidence_pages, country_hint=country,
                page_timeout_ms=10_000 if fast_mode else 20_000,
                limit=2 if fast_mode else 4,
            )
            hits = list(hits) + evidence_links
        candidates = lkm.filter_and_rank_links(hits, country=country) if hits else []
        if not candidates and hits:
            candidates = hits
    else:
        if fast_mode:
            async def _crawl() -> list[dict[str, str]]:
                # Both fast profiles use bounded static HTTP first.
                return await extract_static_university_links(
                    crawl_target, timeout_seconds=FAST_STATIC_TIMEOUT_S,
                    country_hint=country)
        else:
            async def _crawl() -> list[dict[str, str]]:
                async with _get_browser_sem():
                    return await extract_targeted_university_links(
                        crawl_target, page_timeout_ms=page_timeout_ms,
                        country_hint=country, max_depth_pages=6,
                        retry_failures=True)

        crawl_task = asyncio.create_task(_crawl())
        search_task = (asyncio.create_task(execute_search_fallback(
            row.name, domain,
            query=build_login_endpoint_query(row.name, domain, country),
            max_results=8, country=country,
            timeout_seconds=FAST_SEARCH_TIMEOUT_S if fast_mode else 90,
            search_context_size="medium",
        )) if use_search_fallback else None)
        if search_task is not None:
            links, hits = await asyncio.gather(crawl_task, search_task)
            stats["used_search"] = True
            stats["search_reason"] = "parallel independent discovery"
            official_evidence_pages = [
                str(hit.get("url") or "") for hit in hits
                if _is_university_host(str(hit.get("url") or ""), domain)
            ]
            if official_evidence_pages:
                evidence_links = await extract_links_from_evidence_pages(
                    official_evidence_pages, country_hint=country,
                    page_timeout_ms=10_000 if fast_mode else 20_000,
                    limit=2 if fast_mode else 4,
                )
                hits = list(hits) + evidence_links
        else:
            links, hits = await crawl_task, []
        stats["crawled_links"] = len(links or [])
        crawl_candidates = lkm.filter_and_rank_links(
            links, country=country) if links else []
        search_candidates = lkm.filter_and_rank_links(
            hits, country=country) if hits else []
        candidates = _merge_candidate_sources(
            crawl_candidates, search_candidates, fast_mode=fast_mode)

    stats["candidates"] = len(candidates)
    if not candidates:
        if use_search_fallback and not _targeted_endpoint_rescue:
            logger.info("lookup: %s — no initial candidates; running alternate student-system search",
                        domain)
            return await alternate_search()
        return {"domain": domain, "name": row.name, "portals": [],
                "stats": stats, "error": "no candidates found"}

    # 3. extract ---------------------------------------------------------
    result: IntegratedDiscoveryOutput = await asyncio.to_thread(
        execute_model_cascade, "lookup", row.name, domain, candidates, country=country)
    # A model may be appropriately conservative about unfamiliar languages,
    # but it must not erase a direct, university-owned login endpoint already
    # observed in the crawl/search candidates.  The endpoint still passes the
    # same network, form and student-audience checks below.
    deterministic = _direct_login_candidates(candidates, domain)
    result.discovered_portals = _merge_portals(
        list(result.discovered_portals), deterministic,
    )

    if not result.discovered_portals:
        if use_search_fallback and not _targeted_endpoint_rescue:
            logger.info("lookup: %s — classifier returned no portals; "
                        "running alternate student-system search", domain)
            return await alternate_search()
        return {"domain": domain, "name": row.name, "portals": [],
                "stats": stats, "error": "no portals identified"}

    # 4. verify ----------------------------------------------------------
    # Never send document URLs or literal IPs to the network guard.  Apart from
    # being useless as a student portal, those are often model/search noise and
    # IP literals can point at infrastructure that this workflow must not probe.
    allowed_portals = []
    for portal in result.discovered_portals:
        allowed, reason = portal_url_allowed(portal.exact_url)
        if allowed:
            allowed_portals.append(portal)
        else:
            stats["rejected_non_web_urls"] += 1
            logger.info("lookup: %s — dropped %s (%s)",
                        domain, portal.exact_url, reason)
    if not allowed_portals and use_search_fallback and not _targeted_endpoint_rescue:
        logger.info("lookup: %s — all model candidates failed URL policy; "
                    "running alternate student-system search", domain)
        return await alternate_search()
    if not allowed_portals:
        return {"domain": domain, "name": result.university_name, "portals": [],
                "stats": stats, "error": "no web portal candidates"}

    checks = await asyncio.gather(*(
        verify_portal_endpoint_final(p.exact_url,
                                     FAST_ENDPOINT_TIMEOUT_S if fast_mode
                                     else GUARDRAIL_TIMEOUT_S,
                                     country_hint=country,
                                     retry_timeout_seconds=(None if fast_mode
                                                            else GUARDRAIL_RETRY_S))
        for p in allowed_portals))
    stats["endpoint_probe_failures"] = sum(1 for c in checks if not c[0])

    # --- transport + rendered evidence -----------------------------------
    # A failed HEAD/GET is no longer a final verdict. Some real portals return
    # an anomalous 403/404 to aiohttp but render a student login in Chromium.
    # Likewise, an official university entry point may legitimately redirect
    # to a tenant-bound IdP. The hybrid verifier inspects that rendered DOM and
    # returns the stable published URL rather than a SAML/session transaction.
    live: list[Any] = []
    insecure: list[str] = []
    eligible: list[tuple[Any, Any]] = []
    for p, c in zip(allowed_portals, checks):
        if transport_ok(p.exact_url):
            eligible.append((p, c))
        else:
            insecure.append(p.exact_url)
    if insecure:
        logger.info("lookup: %s — %d portal(s) dropped, final URL not https: %s",
                    domain, len(insecure), ", ".join(insecure[:3]))
    stats["dropped_insecure_http"] = len(insecure)
    stats["require_https"] = REQUIRE_HTTPS

    # Accept a real credential form OR an actionable rendered Login/SSO control.
    # URL vocabulary is not an acceptance/rejection rule here.
    if fast_mode:
        # Both fast profiles use a bounded rendered retry for candidates whose
        # static login check was inconclusive; stable-fast gets a larger budget.
        auth_checks = list(await asyncio.gather(*(
            verify_student_login_surface(
                p.exact_url, timeout_seconds=FAST_LOGIN_TIMEOUT_S,
                country_hint=country,
                shared_platform_roots=matcher.saas_roots)
            for p, _ in eligible)))
        # Plain fast now gets a very small rendered retry budget too. Stable-fast
        # keeps the same bounded cap, while deep mode retains full hybrid checks.
        render_indexes = _balanced_render_indexes(
            eligible, auth_checks,
            limit=STABLE_FAST_RENDER_LIMIT if stable_fast else FAST_RENDER_LIMIT,
        )
        if render_indexes:
            rendered = await asyncio.gather(*(
                verify_student_login_surface_rendered(
                    eligible[index][0].exact_url,
                    FAST_RENDER_TIMEOUT_S,
                    country_hint=country,
                    official_domain=domain,
                )
                for index in render_indexes
            ))
            for index, check in zip(render_indexes, rendered):
                if check[0]:
                    auth_checks[index] = check
            stats["fast_rendered_candidates"] = len(render_indexes)
            stats["fast_rendered_accepted"] = sum(check[0] for check in rendered)
    else:
        auth_checks = list(await asyncio.gather(*(
            verify_student_login_surface_hybrid(
                p.exact_url, country_hint=country, official_domain=domain,
                shared_platform_roots=matcher.saas_roots)
            for p, _ in eligible)))
    verified_keys: set[str] = set()
    verified_apps: dict[str, tuple[Any, Any]] = {}
    for (portal, check), (accepted, note, stable_url) in zip(eligible, auth_checks):
        if accepted:
            portal.exact_url = canonical_portal_url(stable_url)
            output_allowed, output_reason = portal_url_allowed(portal.exact_url)
            if not output_allowed:
                stats["rejected_non_login_pages"] += 1
                logger.info("lookup: %s — dropped final %s (%s)",
                            domain, portal.exact_url, output_reason)
                continue
            key = portal_dedupe_key(portal.exact_url)
            if key in verified_keys:
                stats["duplicate_verified_portals"] = (
                    stats.get("duplicate_verified_portals", 0) + 1)
                continue
            verified_keys.add(key)
            app_key = _portal_application_key(portal.exact_url)
            previous = verified_apps.get(app_key)
            if previous is None:
                verified_apps[app_key] = (portal, check)
            elif _portal_entry_rank(portal.exact_url) > _portal_entry_rank(
                    previous[0].exact_url):
                verified_apps[app_key] = (portal, check)
                stats["duplicate_verified_portals"] = (
                    stats.get("duplicate_verified_portals", 0) + 1)
            else:
                stats["duplicate_verified_portals"] = (
                    stats.get("duplicate_verified_portals", 0) + 1)
        else:
            stats["rejected_non_login_pages"] += 1
            if ("non-student audience only" in note
                    or "no student or academic audience evidence" in note):
                stats["rejected_non_student_portals"] += 1
            if (_DIRECT_LOGIN_HINT_RE.search(str(portal.exact_url))
                    or re.search(r"timeout|timed out|proxy|403|captcha|cloudflare|"
                                 r"no password|no sign-in|no actionable|public signup signal",
                                 note, re.I)):
                review_candidates = stats.setdefault("review_candidates", [])
                review_key = portal.exact_url.rstrip("/").casefold()
                if (all(str(item.get("url") or "").rstrip("/").casefold()
                        != review_key for item in review_candidates)
                        and len(review_candidates) < 8):
                    review_candidates.append({"url": portal.exact_url,
                                              "reason": note[:500]})
            logger.info("lookup: %s — dropped %s (not a verified login page: %s)",
                        domain, portal.exact_url, note)
    live = list(verified_apps.values())
    stats["dead_portals"] = len(allowed_portals) - len(live)

    # Only now do we know that every homepage/model candidate was unsuitable:
    # dead, external-IdP-only, not a login form, or not student-facing.  Make
    # one independent, subdomain-aware search attempt rather than calling a
    # generic web search for every successful university.
    if (not live and use_search_fallback and not _targeted_endpoint_rescue):
        logger.info("lookup: %s — all candidates failed verification; "
                    "running alternate student-system search", domain)
        return await alternate_search()

    async def expand_single_portal(output: dict[str, Any]) -> dict[str, Any]:
        """Deep mode gets one alternate query when it found only one portal."""
        if fast_mode or _targeted_endpoint_rescue or not use_search_fallback:
            return output
        if len(output.get("portals") or []) != 1:
            return output
        extra = await alternate_search()
        portals = output.setdefault("portals", [])
        seen = {str(item.get("url") or "").rstrip("/").casefold()
                for item in portals}
        added = 0
        for portal in extra.get("portals") or []:
            key = str(portal.get("url") or "").rstrip("/").casefold()
            if key and key not in seen:
                seen.add(key)
                portals.append(portal)
                added += 1
        output.setdefault("stats", {})["single_portal_followup_search"] = {
            "added_portals": added,
            "candidate_count": (extra.get("stats") or {}).get("candidates", 0),
        }
        review = output["stats"].setdefault("review_candidates", [])
        review_seen = {str(item.get("url") or "").rstrip("/").casefold()
                       for item in review}
        for item in (extra.get("stats") or {}).get("review_candidates") or []:
            key = str(item.get("url") or "").rstrip("/").casefold()
            if key and key not in review_seen and len(review) < 8:
                review.append(item)
                review_seen.add(key)
        return output

    if portals_only:
        output = {
            "domain": domain, "name": result.university_name,
            "insecure_dropped": insecure,
            "portals": [{"url": p.exact_url, "category": p.category,
                         "system": p.portal_system_name, "http_status": c[1]}
                        for p, c in live],
            "stats": stats,
        }
        output = await expand_single_portal(output)
        if fast_mode and output["portals"]:
            _FAST_RESULT_CACHE[cache_key] = copy.deepcopy(output)
        return output

    # 5. portal-level legal harvest + graph match ------------------------
    legal = list(result.harvested_legal_links or [])
    stats["legal_from_homepage"] = len(legal)
    sem = asyncio.Semaphore(4)
    portal_legal = await harvest_portal_legal_links(row, live, lkm, cache, sem)
    seen = {(getattr(c, "url", "") or "") for c in legal}
    legal += [c for c in portal_legal if c["url"] not in seen]
    stats["legal_from_portals"] = len(portal_legal)

    distance = DISTANCE_SEARCH_FALLBACK if stats["used_search"] else DISTANCE_NATIVE_CRAWL
    mapping = matcher.resolve_optimal_compliance_mappings(
        [p for p, _ in live], legal, distance, official_domain=domain)

    portals = []
    for p, c in live:
        m = mapping.get(p.exact_url) or {}
        tnc = m.get("tnc_url")
        if not tnc:
            cached = cache.legal_for_portal(p.exact_url)
            if cached:
                tnc = cached.get("tnc_url") or cached.get("privacy_policy_url")
                m = {"confidence": None, "domain_relation": "memory-cache"}
        portals.append({
            "url": p.exact_url, "category": p.category,
            "system": p.portal_system_name, "http_status": c[1],
            "tnc_url": tnc,
            "match_confidence": m.get("confidence"),
            "match_basis": m.get("domain_relation"),
        })
    output = {"domain": domain, "name": result.university_name,
              "portals": portals, "insecure_dropped": insecure, "stats": stats}
    return await expand_single_portal(output)


# --------------------------------------------------------------------------- #
def _render(res: dict[str, Any]) -> None:
    name = res.get("name") or res.get("domain")
    print(f"\n  {name}   ({res.get('domain')})")
    print("  " + "─" * 66)
    if res.get("error") and not res.get("portals"):
        print(f"  no result — {res['error']}")
    for p in res.get("portals", []):
        print(f"\n  [{p['category']}]  {p['system']}")
        print(f"    portal : {p['url']}")
        if "tnc_url" in p:
            if p["tnc_url"]:
                conf = p.get("match_confidence")
                basis = p.get("match_basis") or ""
                tail = f"   (confidence {conf}, {basis})" if conf is not None else f"   ({basis})"
                print(f"    terms  : {p['tnc_url']}{tail}")
            else:
                print("    terms  : none found")
    s = res.get("stats", {})
    if s:
        bits = [f"{s.get('crawled_links',0)} links crawled",
                f"{s.get('candidates',0)} candidates"]
        if s.get("used_search"):
            bits.append("web search used")
        if s.get("dead_portals"):
            bits.append(f"{s['dead_portals']} dead endpoint(s) dropped")
        if s.get("legal_from_portals") is not None:
            bits.append(f"legal links: {s.get('legal_from_homepage',0)} homepage "
                        f"+ {s['legal_from_portals']} portal-level")
        print("\n  " + " · ".join(bits))
    print()


def main() -> None:
    ap = argparse.ArgumentParser(
        prog="agent.lookup",
        description="Find the student portals (and their terms) for one university domain.")
    ap.add_argument("domain", help="e.g. buet.ac.bd — or any URL on that domain")
    ap.add_argument("--name", default="", help="institution name; improves accuracy")
    ap.add_argument("--country", default="", help="used to pick the proxy exit")
    ap.add_argument("--portals-only", action="store_true",
                    help="skip all compliance work — portals only, ~2x faster")
    ap.add_argument("--no-search", action="store_true",
                    help="do not fall back to web search")
    ap.add_argument("--page-timeout-ms", type=int, default=30_000)
    ap.add_argument("--fast", action="store_true",
                    help="bounded first pass; retry unresolved rows without --fast")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of text")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO if a.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("aiohttp", "openai", "urllib3", "crawl4ai", "httpx", "instructor"):
        logging.getLogger(noisy).setLevel(logging.ERROR)

    res = asyncio.run(find_portals(
        a.domain, name=a.name, country=a.country,
        portals_only=a.portals_only, page_timeout_ms=a.page_timeout_ms,
        use_search_fallback=not a.no_search, fast_mode=a.fast))

    if a.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        _render(res)
    sys.exit(0 if res.get("portals") else 1)


if __name__ == "__main__":
    main()
