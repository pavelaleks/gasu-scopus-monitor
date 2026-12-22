"""Статьи автора из OpenAlex по ORCID — чтобы видеть публикации в журналах Белого списка вне Scopus.

OpenAlex бесплатный и без ключа; в нём почти все статьи с DOI (данные Crossref),
включая российские журналы. Статьи без DOI и без ORCID автора туда часто не попадают.
"""

from __future__ import annotations

import hashlib
import re
import time

import requests

API_URL = "https://api.openalex.org/works"
USER_AGENT = "gasu-scopus-monitor"
SKIP_TYPES = {"paratext", "erratum", "retraction", "peer-review", "dataset", "other", "grant"}
SELECT = (
    "id,doi,title,display_name,publication_year,publication_date,type,primary_location,"
    "authorships,biblio,cited_by_count"
)


def normalize_doi(value: str) -> str:
    text = (value or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi.org/", "doi:"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text.strip().rstrip(".,;")


def nonscopus_eid(doi: str = "", openalex_id: str = "") -> str:
    """Ключ статьи вне Scopus. По DOI — одинаковый у OpenAlex и у /add (бот считает так же).

    Короткий и без двоеточий: он попадает в callback_data кнопок Telegram (до 64 байт).
    """
    doi = normalize_doi(doi)
    if doi:
        return "wl-" + hashlib.sha1(doi.encode("utf-8")).hexdigest()[:16]
    work = (openalex_id or "").rsplit("/", 1)[-1]
    return f"wl-oa-{work}" if work else ""


def _author(authorship: dict) -> dict:
    author = authorship.get("author") or {}
    name = " ".join((author.get("display_name") or authorship.get("raw_author_name") or "").split())
    parts = name.split(" ")
    surname = parts[-1] if parts else ""
    given = " ".join(parts[:-1])
    orcid = (author.get("orcid") or "").rsplit("/", 1)[-1]
    return {"surname": surname, "given": given, "initials": "", "orcid": orcid, "authid": ""}


def work_to_record(work: dict) -> dict:
    location = work.get("primary_location") or {}
    source = location.get("source") or {}
    issns = [i.replace("-", "").upper() for i in (source.get("issn") or []) if i]
    if not issns and source.get("issn_l"):
        issns = [source["issn_l"].replace("-", "").upper()]
    biblio = work.get("biblio") or {}
    first, last = biblio.get("first_page") or "", biblio.get("last_page") or ""
    pages = f"{first}-{last}" if first and last and first != last else first
    doi = normalize_doi(work.get("doi") or "")
    return {
        "eid": nonscopus_eid(doi, work.get("id") or ""),
        "scopus_id": "",
        "openalex_id": (work.get("id") or "").rsplit("/", 1)[-1],
        "source": "openalex",
        "doi": doi,
        "title": " ".join((work.get("title") or work.get("display_name") or "").split()),
        "journal": source.get("display_name") or "",
        "year": str(work.get("publication_year") or ""),
        "cover_date": work.get("publication_date") or "",
        "volume": biblio.get("volume") or "",
        "issue": biblio.get("issue") or "",
        "pages": pages,
        "authors": [_author(a) for a in work.get("authorships") or []],
        "author_count": len(work.get("authorships") or []),
        "affiliation": "",
        "issns": issns,
        "cited_by_count": work.get("cited_by_count"),
        "type": work.get("type") or "",
    }


def _get(params: dict) -> dict:
    last_error = None
    for attempt in range(3):
        try:
            response = requests.get(API_URL, params=params, headers={"User-Agent": USER_AGENT}, timeout=60)
            if response.status_code == 429:
                time.sleep(2 * (attempt + 1))
                continue
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"OpenAlex недоступен: {last_error}")


# Признаки, что статья действительно ваша, а не однофамильца, которого OpenAlex склеил с вашим ORCID.
OWN_AFFILIATION_HINTS = ("gorno-altai", "gorno altai", "горно-алт", "горноалт")


def _own_authorship(work: dict, orcid: str) -> dict | None:
    orcid = orcid.upper()
    for authorship in work.get("authorships") or []:
        author_orcid = ((authorship.get("author") or {}).get("orcid") or "").rsplit("/", 1)[-1].upper()
        if author_orcid == orcid:
            return authorship
    return None


def orcid_evidence(work: dict, orcid: str) -> str:
    """Почему OpenAlex считает статью вашей: «raw_orcid» (ORCID указан в самой статье),
    «affiliation» (у автора ваша организация) или «» (только склейка профилей OpenAlex — не верим)."""
    authorship = _own_authorship(work, orcid)
    if authorship is None:
        return ""
    raw = (authorship.get("raw_orcid") or "").rsplit("/", 1)[-1].upper()
    if raw == orcid.upper():
        return "raw_orcid"
    texts = [*(authorship.get("raw_affiliation_strings") or []),
             *((inst or {}).get("display_name") or "" for inst in authorship.get("institutions") or [])]
    if any(hint in (text or "").casefold() for text in texts for hint in OWN_AFFILIATION_HINTS):
        return "affiliation"
    return ""


def name_letters(raw_name: str) -> set[str]:
    """Первые буквы частей имени: «Pavel N. Alekseev» → {P, N, A}."""
    return {part[0].upper() for part in re.split(r"[\s.\-]+", raw_name or "") if part}


def fetch_orcid_dois(orcid: str) -> set[str]:
    """DOI статей из вашей записи ORCID (pub.orcid.org) — их вы подтвердили сами."""
    orcid = (orcid or "").strip().rsplit("/", 1)[-1]
    response = requests.get(
        f"https://pub.orcid.org/v3.0/{orcid}/works",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
        timeout=60,
    )
    response.raise_for_status()
    dois = set()
    for group in response.json().get("group") or []:
        for ext in ((group.get("external-ids") or {}).get("external-id") or []):
            if (ext.get("external-id-type") or "").lower() == "doi":
                doi = normalize_doi(ext.get("external-id-value") or "")
                if doi:
                    dois.add(doi)
    return dois


def fetch_works_by_orcid(
    orcid: str,
    span: tuple[int, int] | None = None,
    limit: int = 2000,
    trusted_dois: set[str] | None = None,
) -> list[dict]:
    """Статьи из профиля OpenAlex с вашим ORCID — только подтверждённые.

    OpenAlex сам склеивает авторов и иногда приписывает вам статьи однофамильцев.
    Берём статью, если её DOI есть в вашей записи ORCID, или ORCID указан в самой статье,
    или у автора в статье ваша организация.
    """
    orcid = (orcid or "").strip().rsplit("/", 1)[-1]
    if not orcid:
        return []
    filters = [f"author.orcid:https://orcid.org/{orcid}"]
    if span:
        filters.append(f"publication_year:{span[0]}-{span[1]}")
    strong: list[dict] = []
    weak: list[tuple[dict, str]] = []  # (запись, имя автора в статье)
    cursor = "*"
    while cursor and len(strong) + len(weak) < limit:
        payload = _get({"filter": ",".join(filters), "per-page": 200, "cursor": cursor, "select": SELECT})
        for work in payload.get("results") or []:
            if (work.get("type") or "") in SKIP_TYPES:
                continue
            record = work_to_record(work)
            evidence = orcid_evidence(work, orcid)
            if evidence:
                record["evidence"] = evidence
                record["_raw_name"] = (_own_authorship(work, orcid) or {}).get("raw_author_name") or ""
                strong.append(record)
            elif trusted_dois and record.get("doi") in trusted_dois:
                record["evidence"] = "orcid_record"
                weak.append((record, (_own_authorship(work, orcid) or {}).get("raw_author_name") or ""))
        cursor = (payload.get("meta") or {}).get("next_cursor")
        if not payload.get("results"):
            break
    # Запись ORCID тоже бывает засорена чужими статьями (автоимпорт). Статью только из записи ORCID
    # берём, если в имени автора нет инициалов, которых нет в ваших подтверждённых статьях:
    # «Pavel N. Alekseev» не пройдёт, если вы везде «Pavel V. Alekseev».
    known = set().union(*(name_letters(rec.pop("_raw_name")) for rec in strong)) if strong else set()
    records = list(strong)
    for record, raw_name in weak:
        if known and not name_letters(raw_name) <= known:
            continue
        records.append(record)
    return records


def whitelist_only(records: list[dict], scopus_records: list[dict]) -> list[dict]:
    """Статьи из журналов Белого списка (уровень на год публикации есть), которых нет среди Scopus-статей."""
    scopus_dois = {normalize_doi(r.get("doi") or "") for r in scopus_records} - {""}
    scopus_titles = {" ".join((r.get("title") or "").casefold().split()) for r in scopus_records} - {""}
    keep, seen = [], set()
    for rec in records:
        if not rec.get("wl_level") or not rec.get("eid") or rec["eid"] in seen:
            continue
        if rec.get("doi") and rec["doi"] in scopus_dois:
            continue
        if " ".join((rec.get("title") or "").casefold().split()) in scopus_titles:
            continue
        seen.add(rec["eid"])
        keep.append(rec)
    return keep


# ---------------------------------------------------------------- Crossref
# DOI появляется в Crossref в день выхода статьи (OpenAlex подтягивает его с задержкой),
# поэтому выход статьи проверяем здесь.

CROSSREF_URL = "https://api.crossref.org/works"


def _date_parts(message: dict) -> list[int]:
    for key in ("issued", "published-print", "published-online", "published"):  # как в боте
        parts = ((message.get(key) or {}).get("date-parts") or [[]])[0] or []
        if parts and parts[0]:
            return [int(p) for p in parts if p]
    return []


def crossref_to_record(message: dict) -> dict:
    """Запись Crossref (works/{doi}) → запись в том же формате, что work_to_record."""
    doi = normalize_doi(message.get("DOI") or "")
    parts = _date_parts(message)
    cover_date = "-".join(f"{p:02d}" if i else str(p) for i, p in enumerate(parts)) if len(parts) == 3 else ""
    authors = []
    for author in message.get("author") or []:
        surname = " ".join((author.get("family") or author.get("name") or "").split())
        given = " ".join((author.get("given") or "").split())
        orcid = (author.get("ORCID") or "").rsplit("/", 1)[-1]
        if surname:
            authors.append({"surname": surname, "given": given, "initials": "", "orcid": orcid, "authid": ""})
    issns = sorted({i.replace("-", "").upper() for i in message.get("ISSN") or [] if i})
    return {
        "eid": nonscopus_eid(doi),
        "scopus_id": "",
        "openalex_id": "",
        "source": "crossref",
        "doi": doi,
        "title": " ".join(((message.get("title") or [""])[0] or "").split()),
        "journal": (message.get("container-title") or [""])[0] or "",
        "year": str(parts[0]) if parts else "",
        "cover_date": cover_date,
        "volume": message.get("volume") or "",
        "issue": message.get("issue") or "",
        "pages": message.get("page") or "",
        "authors": authors,
        "author_count": len(authors),
        "affiliation": "",
        "issns": issns,
        "cited_by_count": message.get("is-referenced-by-count"),
        "type": message.get("type") or "",
    }


def fetch_crossref_work(doi: str) -> dict | None:
    """Статья по DOI, если она уже вышла (DOI зарегистрирован в Crossref); иначе None."""
    doi = normalize_doi(doi)
    if not doi:
        return None
    response = requests.get(f"{CROSSREF_URL}/{doi}", headers={"User-Agent": USER_AGENT}, timeout=60)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return crossref_to_record(response.json().get("message") or {})


def fetch_crossref_by_orcid(orcid: str, span: tuple[int, int] | None = None, limit: int = 1000) -> list[dict]:
    """Статьи, в которых издатель указал ORCID автора. Новые появляются раньше, чем в OpenAlex."""
    orcid = (orcid or "").strip().rsplit("/", 1)[-1]
    if not orcid:
        return []
    filters = [f"orcid:{orcid}", "type:journal-article"]
    if span:
        filters += [f"from-pub-date:{span[0]}", f"until-pub-date:{span[1]}"]
    records: list[dict] = []
    cursor = "*"
    while cursor and len(records) < limit:
        response = requests.get(
            CROSSREF_URL,
            params={"filter": ",".join(filters), "rows": 200, "cursor": cursor},
            headers={"User-Agent": USER_AGENT},
            timeout=60,
        )
        response.raise_for_status()
        message = response.json().get("message") or {}
        items = message.get("items") or []
        records += [crossref_to_record(item) for item in items]
        cursor = message.get("next-cursor") if items else None
    return records


def merge_by_doi(*groups: list[dict]) -> list[dict]:
    """Объединяет списки статей; одна статья (по DOI или ключу) — один раз, первая версия важнее."""
    seen, merged = set(), []
    for group in groups:
        for rec in group:
            key = rec.get("doi") or rec.get("eid")
            if key and key not in seen:
                seen.add(key)
                merged.append(rec)
    return merged
