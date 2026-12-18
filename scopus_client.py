"""Запросы к Scopus Search API без Streamlit: общие для app.py и notifier.py."""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from gasu import (
    _field_int,
    authors_look_truncated,
    crossref_work_url,
    entry_belongs_to_gasu,
    format_affiliations,
    merge_author_lists,
    more_scopus_pages,
    needs_author_enrichment,
    paper_abstract_urls,
    parse_authors,
    parse_crossref_authors,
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


def _abstract_get(url: str, headers: dict, params: dict | None) -> tuple[list[dict], int]:
    last_status = 0
    for attempt in range(3):
        try:
            response = requests.get(url, headers=headers, params=params or None, timeout=45)
        except requests.RequestException:
            time.sleep(1.5 * (attempt + 1))
            continue
        last_status = response.status_code
        if response.status_code == 429:
            time.sleep(2 * (attempt + 1))
            continue
        if response.status_code != 200:
            return [], last_status
        try:
            authors = parse_authors(response.json())
        except Exception:
            return [], last_status
        return authors, last_status
    return [], last_status


def fetch_paper_authors(record: dict, api_key: str) -> tuple[list[dict], int]:
    """Abstract Retrieval: полный список авторов, если ключ открывает этот API."""
    headers = {"X-ELS-APIKey": api_key, "Accept": "application/json"}
    last_status = 0
    for url in paper_abstract_urls(record):
        authors, last_status = _abstract_get(url, headers, None)
        if authors:
            return authors, last_status
        if last_status in {401, 403}:
            return [], last_status
        if last_status == 200:
            authors, full_status = _abstract_get(url, headers, {"view": "FULL"})
            if full_status:
                last_status = full_status
            if authors:
                return authors, last_status
    return [], last_status


def fetch_crossref_authors(doi: str) -> list[dict]:
    """Crossref по DOI: полный список авторов без ключа Elsevier."""
    url = crossref_work_url(doi)
    if not url:
        return []
    headers = {
        "Accept": "application/json",
        "User-Agent": (
            "gasu-scopus-monitor "
            "(https://github.com/pavelaleks/gasu-scopus-monitor; "
            "mailto:pavelaleks@users.noreply.github.com)"
        ),
    }
    try:
        response = requests.get(url, headers=headers, timeout=20)
    except requests.RequestException:
        return []
    if response.status_code != 200:
        return []
    try:
        return parse_crossref_authors(response.json())
    except Exception:
        return []


_NAME_SCRIPT_OK = re.compile(r"^[A-Za-zÀ-ɏЀ-ӿ .'’\-]+$")


def parse_openalex_authors(payload: dict) -> list[dict]:
    """Авторы из OpenAlex, только если все имена латиницей или кириллицей (для ГОСТ и APA)."""
    authors = []
    for item in (payload or {}).get("authorships") or []:
        author = item.get("author") or {}
        name = " ".join((author.get("display_name") or item.get("raw_author_name") or "").split())
        if not name or not _NAME_SCRIPT_OK.match(name):
            return []  # имя вязью или иероглифами — такой список в библиографию не годится
        parts = name.split(" ")
        authors.append({
            "surname": parts[-1],
            "given": " ".join(parts[:-1]),
            "initials": "",
            "orcid": (author.get("orcid") or "").rsplit("/", 1)[-1],
            "authid": "",
        })
    return authors


def fetch_openalex_authors(doi: str) -> list[dict]:
    """OpenAlex по DOI: когда статьи нет в Crossref (например, DOI зарегистрирован не там)."""
    ident = (doi or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "http://dx.doi.org/", "doi:"):
        ident = ident.removeprefix(prefix)
    if not ident.startswith("10."):
        return []
    try:
        response = requests.get(
            f"https://api.openalex.org/works/doi:{ident}",
            params={"select": "authorships"},
            headers={"User-Agent": "gasu-scopus-monitor"},
            timeout=20,
        )
    except requests.RequestException:
        return []
    if response.status_code != 200:
        return []
    try:
        return parse_openalex_authors(response.json())
    except Exception:
        return []


def enrich_record_authors(records: list[dict], api_key: str) -> int:
    """Полный список авторов: Abstract Retrieval, иначе Crossref по DOI, иначе OpenAlex."""
    updated = 0
    todo = [rec for rec in records if needs_author_enrichment(rec)]
    abstract_ok = bool(api_key) and bool(todo)
    if abstract_ok:
        sample, status = fetch_paper_authors(todo[0], api_key)
        if status in {401, 403} and not sample:
            abstract_ok = False
        elif sample:
            todo[0]["authors"] = sample
            updated += 1
            todo = todo[1:]
        if abstract_ok and todo:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(fetch_paper_authors, rec, api_key): rec for rec in todo}
                for fut in as_completed(futures):
                    rec = futures[fut]
                    try:
                        authors, _status = fut.result()
                    except Exception:
                        continue
                    if authors:
                        rec["authors"] = authors
                        updated += 1
    leftover = [
        rec
        for rec in records
        if authors_look_truncated(rec) and (rec.get("doi") or "").strip()
    ]
    if leftover:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {
                pool.submit(fetch_crossref_authors, rec.get("doi") or ""): rec for rec in leftover
            }
            for fut in as_completed(futures):
                rec = futures[fut]
                try:
                    extra = fut.result() or []
                except Exception:
                    extra = []
                if extra:
                    rec["authors"] = merge_author_lists(rec.get("authors") or [], extra)
                    updated += 1
    leftover = [rec for rec in leftover if authors_look_truncated(rec)]
    if leftover:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(fetch_openalex_authors, rec.get("doi") or ""): rec for rec in leftover}
            for fut in as_completed(futures):
                rec = futures[fut]
                try:
                    extra = fut.result() or []
                except Exception:
                    extra = []
                if len(extra) > len(rec.get("authors") or []):
                    rec["authors"] = merge_author_lists(rec.get("authors") or [], extra)
                    updated += 1
    return updated
