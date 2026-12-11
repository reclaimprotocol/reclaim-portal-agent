"""Create a CSV of portal URLs whose student-only access needs human review.

Examples:
  python scripts/audit_signup_access.py --sheet-id SHEET_ID \
    --portal-tab 'Top500Sixth Portals' --output-csv signup-review.csv
  python scripts/audit_signup_access.py --input-csv portals.csv \
    --output-csv signup-review.csv

The script reads a sheet or CSV and only writes the requested local CSV. It
never edits a Google Sheet and the audit never submits a form or creates an
account. All portal URLs are emitted for manual review because a passive scan
cannot prove that access is exclusive to current students.
"""
from __future__ import annotations

import argparse
import csv
import logging
import re
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from agent.signup_audit import PortalInput, audit_portals  # noqa: E402

AUDIT_HEADERS = (
    "signup_access_status", "manual_review_required", "signup_evidence",
    "signup_checked_at", "signup_audit_note",
)
REPORT_FIELDS = {
    "orgid", "organizationid", "orgname", "organizationname", "universityname", "name",
    "country", "countryname", "website", "officialwebsite", "institutionwebsite",
    "portalurl", "loginurl", "url", "tncurl", "termsurl", "termsandconditionsurl",
    "signupevidence", "signupstatus", "verdict", "sourcetab", "sheetsourcetab",
    "sourcerow", "sheetsourcerow",
    "signupaccessstatus", "manualreviewrequired", "signupcheckedat", "signupauditnote",
}
logger = logging.getLogger("signup-audit")


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").casefold())


def _column(headers: list[str], aliases: set[str]) -> int | None:
    normalized = {_key(name): index for index, name in enumerate(headers)}
    for alias in aliases:
        if alias in normalized:
            return normalized[alias]
    return None


def _value(row: list[str], index: int | None) -> str:
    return str(row[index]).strip() if index is not None and index < len(row) else ""


def _safe_csv_cell(value: object) -> str:
    """Prevent spreadsheet formula execution when review CSVs are opened."""
    text = str(value or "")
    stripped = text.lstrip()
    if text[:1] in {"\t", "\r", "\n"} or (stripped and stripped[0] in "=+-@"):
        return "'" + text
    return text


def _load_rows(args: argparse.Namespace) -> tuple[list[str], list[list[str]]]:
    if args.input_csv:
        with args.input_csv.open("r", newline="", encoding="utf-8-sig") as handle:
            reader = csv.reader(handle)
            rows = list(reader)
        return (rows[0], rows[1:]) if rows else ([], [])

    from dotenv import load_dotenv
    load_dotenv(REPO / ".env", override=True)
    # Use a dedicated read-only OAuth scope; this command never writes a sheet.
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
    token_path = REPO / ".tokens" / "token-readonly.json"
    creds = Credentials.from_authorized_user_file(str(token_path), scopes) if token_path.exists() else None
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file(str(REPO / "credentials.json"), scopes)
        creds = flow.run_local_server(port=0)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    service = build("sheets", "v4", credentials=creds, cache_discovery=False)
    escaped_tab = args.portal_tab.replace("'", "''")
    values = service.spreadsheets().values().get(
        spreadsheetId=args.sheet_id,
        range=f"'{escaped_tab}'!A:Z",
        valueRenderOption="FORMATTED_VALUE",
    ).execute().get("values", [])
    return (values[0], values[1:]) if values else ([], [])


def _to_portals(headers: list[str], rows: list[list[str]]) -> list[tuple[PortalInput, list[str]]]:
    id_col = _column(headers, {"orgid", "organizationid"})
    name_col = _column(headers, {"orgname", "organizationname", "universityname", "name"})
    country_col = _column(headers, {"country", "countryname"})
    website_col = _column(headers, {"website", "officialwebsite", "institutionwebsite"})
    portal_col = _column(headers, {"portalurl", "loginurl", "url"})
    tnc_col = _column(headers, {"tncurl", "termsurl", "termsandconditionsurl"})
    source_tab_col = _column(headers, {"sourcetab", "sheetsourcetab"})
    source_row_col = _column(headers, {"sourcerow", "sheetsourcerow"})
    if portal_col is None:
        raise ValueError("Input needs a Portal URL, portal url, loginUrl, or url column")

    output: list[tuple[PortalInput, list[str]]] = []
    for row_number, row in enumerate(rows, start=2):
        portal_url = _value(row, portal_col)
        if not portal_url:
            continue
        portal = PortalInput(
            org_id=_value(row, id_col),
            org_name=_value(row, name_col),
            country=_value(row, country_col),
            website=_value(row, website_col),
            portal_url=portal_url,
            tnc_url=_value(row, tnc_col),
            source_tab=_value(row, source_tab_col),
            source_row=_value(row, source_row_col) or str(row_number),
        )
        source_values = list(row[:len(headers)])
        source_values.extend([""] * (len(headers) - len(source_values)))
        output.append((portal, source_values))
    return output


def _proxy_candidates(country: str, portal_url: str):
    from agent.proxy import requests_proxy_candidates
    return requests_proxy_candidates(country, portal_url)


def run(args: argparse.Namespace) -> int:
    if args.input_csv and args.input_csv.resolve() == args.output_csv.resolve():
        raise ValueError("Input CSV and output CSV must be different files")
    if args.output_csv.exists() and not args.overwrite:
        raise FileExistsError("Output CSV already exists; choose another path or pass --overwrite")
    if args.use_configured_proxies:
        from dotenv import load_dotenv
        load_dotenv(REPO / ".env", override=True)
    headers, source_rows = _load_rows(args)
    records = _to_portals(headers, source_rows)
    if args.limit:
        records = records[:args.limit]
    portals = [portal for portal, _ in records]
    logger.info("Auditing %d portal URL rows in read-only mode", len(portals))
    def progress(done: int, total: int) -> None:
        if done % 10 == 0 or done == total:
            logger.info("Progress %d/%d portal rows", done, total)

    results = audit_portals(portals,
                            _proxy_candidates if args.use_configured_proxies else None,
                            max_workers=args.concurrency,
                            progress_callback=progress)

    args.output_csv.parent.mkdir(parents=True, exist_ok=True)
    with args.output_csv.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        report_indices = [index for index, name in enumerate(headers) if _key(name) in REPORT_FIELDS]
        report_headers = [headers[index] for index in report_indices]
        writer.writerow([*report_headers, *AUDIT_HEADERS])
        for (portal, row_values), result in zip(records, results):
            writer.writerow([_safe_csv_cell(row_values[index]) for index in report_indices]
                            + [_safe_csv_cell(result[name]) for name in AUDIT_HEADERS])
    logger.info("Wrote %d manual-review rows to %s", len(results), args.output_csv)
    logger.info("Status counts: %s", dict(Counter(item["signup_access_status"] for item in results)))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input-csv", type=Path, help="CSV containing portal URLs")
    source.add_argument("--sheet-id", default="1S24-nC-ZhNPfFNE2WGVDmsj0NHJJU4x1W6i5dzY5iKU",
                        help="Google spreadsheet ID (read-only)")
    parser.add_argument("--portal-tab", default="Top500Sixth Portals",
                        help="source tab when reading Google Sheets")
    parser.add_argument("--output-csv", type=Path, required=True,
                        help="path for the local manual-review CSV")
    parser.add_argument("--overwrite", action="store_true",
                        help="replace an existing output CSV")
    parser.add_argument("--limit", type=int, default=0, help="optional cap; 0 audits all URLs")
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--use-configured-proxies", action="store_true",
                        help="route by country; proxy and portal IPs are validated and pinned")
    args = parser.parse_args()
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return run(args)
    except (OSError, ValueError, RuntimeError) as exc:
        logger.error("Signup audit could not complete (%s)", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
