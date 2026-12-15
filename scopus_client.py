"""Запросы к Scopus Search API без Streamlit: общие для app.py и notifier.py."""

from __future__ import annotations

import time

import requests

from gasu import (
    _field_int,
    entry_belongs_to_gasu,
    format_affiliations,
    more_scopus_pages,
    parse_authors,
    query_targets_gasu,
)
from subjects import extract_issns

try:
    from gasu import parse_author_count
except ImportError:  # старый gasu.py в кэше Cloud
    def parse_author_count(_entry):
        return None

API_URL = "https://api.elsevier.com/content/search/scopus"
SEARCH_FIELDS = (
    "dc:identifier,eid,dc:title,dc:creator,prism:coverDate,prism:publicationName,"
    "prism:doi,prism:volume,prism:issueIdentifier,prism:pageRange,"
    "prism:issn,prism:eIssn,author,affiliation,citedby-count"
)


def scopus_id_from_entry(entry: dict) -> str:
    return (entry.get("dc:identifier") or "").replace("SCOPUS_ID:", "").strip()


def eid_from_entry(entry: dict) -> str:
    """EID статьи. Без институциональной подписки Scopus отдаёт урезанный набор
    полей, где eid может не быть, но он однозначно строится из Scopus ID."""
    eid = (entry.get("eid") or "").strip()
    if eid:
        return eid
    scopus_id = scopus_id_from_entry(entry)
    return f"2-s2.0-{scopus_id}" if scopus_id.isdigit() else ""


def scopus_get(headers: dict, params: dict) -> requests.Response:
    last_error = None
    response = None
    for attempt in range(3):
        try:
            response = requests.get(API_URL, headers=headers, params=params, timeout=60)
            last_error = None
            break
        except requests.RequestException as exc:
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    if last_error or response is None:
        raise RuntimeError(f"Scopus API timeout: {last_error}") from last_error
    return response


def fetch_scopus_data(query: str, api_key: str, max_results: int | None) -> list[dict]:
    headers = {"X-ELS-APIKey": api_key, "Accept": "application/json"}
    records = []
    start = 0
    page_size = 25
    total = None
    mode = "complete"
    while True:
        params = {"query": query, "count": page_size, "start": start}
        if mode == "complete":
            params["view"] = "COMPLETE"
        elif mode == "fields":
            params["field"] = SEARCH_FIELDS
        response = scopus_get(headers, params)
        if mode == "complete" and response.status_code in {400, 401, 403}:
            mode = "fields"
            params.pop("view", None)
            params["field"] = SEARCH_FIELDS
            response = scopus_get(headers, params)
        if mode == "fields" and response.status_code in {400, 401, 403}:
            mode = "standard"
            params.pop("field", None)
            response = scopus_get(headers, params)
        if response.status_code != 200:
            raise RuntimeError(response.text)
        payload = response.json()
        search_results = payload.get("search-results") or {}
        if total is None:
            total = int(search_results.get("opensearch:totalResults", 0))
        entries = search_results.get("entry") or []
        if entries and isinstance(entries, dict):
            entries = [entries]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("error"):
                continue
            if query_targets_gasu(query) and not entry_belongs_to_gasu(entry):
                continue
            cover_date = (entry.get("prism:coverDate") or "").strip()
            records.append(
                {
                    "title": (entry.get("dc:title") or "").strip(),
                    "journal": (entry.get("prism:publicationName") or "").strip(),
                    "year": cover_date[:4],
                    "cover_date": cover_date,
                    "volume": (entry.get("prism:volume") or "").strip(),
                    "issue": (entry.get("prism:issueIdentifier") or "").strip(),
                    "pages": (entry.get("prism:pageRange") or "").strip(),
                    "doi": (entry.get("prism:doi") or "").strip(),
                    "scopus_id": scopus_id_from_entry(entry),
                    "eid": eid_from_entry(entry),
                    "authors": parse_authors(entry),
                    "author_count": parse_author_count(entry),
                    "affiliation": format_affiliations(entry),
                    "issns": extract_issns(entry),
                    "cited_by_count": _field_int(entry.get("citedby-count")),
                }
            )
            if max_results and len(records) >= max_results:
                break
        start += page_size
        if max_results and len(records) >= max_results:
            break
        if not more_scopus_pages(
            page_len=len(entries),
            page_size=page_size,
            next_start=start,
            reported_total=total,
        ):
            break
    records.sort(key=lambda item: item.get("cover_date") or "", reverse=True)
    return records
