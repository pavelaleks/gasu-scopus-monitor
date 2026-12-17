"""Оформление списков (ГОСТ 7.0.5, APA 7th) и выгрузка в Word/Excel.

Без Streamlit: используется и в app.py, и в notifier.py (бот: /list, /gasu).
"""

from __future__ import annotations

from io import BytesIO

import pandas as pd
from docx import Document

from gasu import profile_display_name, record_sort_key
from report import build_report, top_authors
from scimago import format_quartile_cell, quartile_share_rows
from subjects import area_share_rows

try:
    from whitelist import format_level_cell, in_scopus
except ImportError:  # справочник Белого списка не обязателен для выгрузок
    format_level_cell = None

    def in_scopus(record: dict) -> bool:
        return True


def whitelist_cell(record: dict) -> str:
    if format_level_cell is None or "wl_level" not in record:
        return ""
    return format_level_cell(record)


def indexing_cell(record: dict) -> str:
    """«Scopus + БС», «Scopus», «БС» — где учтена статья."""
    if "wl_level" not in record:
        return "Scopus" if in_scopus(record) else ""
    places = []
    if in_scopus(record):
        places.append("Scopus")
    if record.get("wl_level"):
        places.append("БС")
    return " + ".join(places) or "—"


def normalize_initials(text: str) -> str:
    cleaned = (text or "").replace(".", "").replace("-", " ").strip()
    if not cleaned:
        return ""
    parts = [p for p in cleaned.split() if p]
    return "".join(f"{p[0].upper()}." for p in parts)


def initials_from_given(given: str) -> str:
    return normalize_initials(given)


def format_authors_gost(authors: list[dict]) -> str:
    formatted = []
    for author in authors:
        surname = author.get("surname", "").strip()
        given = author.get("given", "").strip()
        initials = initials_from_given(given) or normalize_initials(author.get("initials", ""))
        if surname and initials:
            formatted.append(f"{surname} {initials}")
        elif surname:
            formatted.append(surname)
    return ", ".join(formatted)


def format_authors_apa(authors: list[dict]) -> str:
    formatted = []
    for author in authors:
        surname = author.get("surname", "").strip()
        given = author.get("given", "").strip()
        initials = initials_from_given(given) or normalize_initials(author.get("initials", ""))
        if surname and initials:
            formatted.append(f"{surname}, {initials}")
        elif surname:
            formatted.append(surname)
    if not formatted:
        return ""
    if len(formatted) == 1:
        return formatted[0]
    return ", ".join(formatted[:-1]) + f", & {formatted[-1]}"


def format_gost(record: dict) -> str:
    parts = []
    authors = format_authors_gost(record["authors"])
    if authors:
        parts.append(authors)
    if record["title"]:
        parts.append(record["title"])
    main = " ".join(parts).strip()
    journal_part = f"// {record['journal']}" if record["journal"] else ""
    year_part = f"{record['year']}" if record["year"] else ""
    volume_part = f"Т. {record['volume']}" if record["volume"] else ""
    issue_part = f"№ {record['issue']}" if record["issue"] else ""
    pages_part = f"С. {record['pages']}" if record["pages"] else ""
    tail = ". ".join([p for p in [journal_part, year_part, volume_part, issue_part, pages_part] if p])
    if tail:
        return f"{main} {tail}."
    return f"{main}."


def format_apa(record: dict) -> str:
    authors = format_authors_apa(record["authors"])
    year_part = f"({record['year']})." if record["year"] else "(n.d.)."
    title_part = f"{record['title']}." if record["title"] else ""
    journal_part = record["journal"] or ""
    volume_issue = ""
    if record["volume"] and record["issue"]:
        volume_issue = f"{record['volume']}({record['issue']})"
    elif record["volume"]:
        volume_issue = record["volume"]
    pages_part = record["pages"]
    doi = record["doi"]
    doi_part = f"https://doi.org/{doi}" if doi else ""
    tail = ", ".join([p for p in [journal_part, volume_issue, pages_part] if p])
    if tail:
        tail = f"{tail}."
    parts = [p for p in [authors, year_part, title_part, tail, doi_part] if p]
    return " ".join(parts).strip()


def records_to_dataframe(records: list[dict]) -> pd.DataFrame:
    rows = []
    for rec in records:
        rows.append(
            {
                "Авторы": format_authors_gost(rec["authors"]),
                "Год": rec["year"],
                "Название": rec["title"],
                "Квартиль": format_quartile_cell(rec) if in_scopus(rec) else "",
                "Белый список": whitelist_cell(rec),
                "Индексация": indexing_cell(rec),
                "Журнал": rec["journal"],
                "Область знаний": rec.get("subject_areas") or "",
                "Организации": rec.get("affiliation", ""),
                "DOI": rec["doi"],
            }
        )
    df = pd.DataFrame(rows)
    if len(df):
        df.index = range(1, len(df) + 1)
    return df


def sort_records_for_bibliography(records: list[dict], date_filter: dict | None = None) -> list[dict]:
    return sorted(records, key=record_sort_key)


def build_docx(records: list[dict], fmt: str, title: str = "Список публикаций") -> BytesIO:
    doc = Document()
    doc.add_heading(title, level=1)
    for idx, rec in enumerate(records, start=1):
        text = format_gost(rec) if fmt == "ГОСТ 7.0.5" else format_apa(rec)
        doc.add_paragraph(f"{idx}. {text}")
    buf = BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf


def build_xlsx(
    records: list[dict],
    report_records: list[dict] | None = None,
    *,
    university: bool = False,
    grant_rows: list[dict] | None = None,
    profile: dict | None = None,
    extra_columns: dict[str, list] | None = None,
) -> BytesIO:
    df = records_to_dataframe(records)
    df["ГОСТ 7.0.5"] = [format_gost(r) for r in records]
    df["APA 7th"] = [format_apa(r) for r in records]
    for name, values in (extra_columns or {}).items():
        df[name] = list(values)
    source = report_records if report_records is not None else records
    report = build_report(source)
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="xlsxwriter") as writer:
        df.to_excel(writer, index=False, sheet_name="Scopus")
        if profile:
            pd.DataFrame(
                [
                    {
                        "Автор": profile_display_name(profile),
                        "Author ID": profile.get("authid") or "",
                        "ORCID": profile.get("orcid") or "",
                        "Аффилиация": profile.get("profile_affil") or "",
                        "h-индекс": profile.get("h_index") if profile.get("h_index") is not None else "",
                        "Документы": profile.get("documents") if profile.get("documents") is not None else "",
                        "Цитирования": (
                            profile.get("citations")
                            if profile.get("citations") is not None
                            else profile.get("cited_by")
                            if profile.get("cited_by") is not None
                            else ""
                        ),
                        "Цитирующих документов": profile.get("cited_by") if profile.get("cited_by") is not None else "",
                    }
                ]
            ).to_excel(writer, index=False, sheet_name="Профиль")
        if report.year_rows:
            pd.DataFrame(report.year_rows).to_excel(writer, index=False, sheet_name="Динамика")
        if university:
            authors = top_authors(source, 20)
            if authors:
                pd.DataFrame(authors).to_excel(writer, index=False, sheet_name="Авторы")
        if grant_rows:
            pd.DataFrame(grant_rows).to_excel(writer, index=False, sheet_name="РНФ")
        if report.top_journals:
            pd.DataFrame(report.top_journals, columns=["Источник", "Публикаций"]).to_excel(
                writer, index=False, sheet_name="Источники"
            )
        area_rows = area_share_rows(source)
        if area_rows:
            pd.DataFrame(area_rows).to_excel(writer, index=False, sheet_name="Области знаний")
        q_rows = quartile_share_rows(source)
        if q_rows:
            pd.DataFrame(q_rows).to_excel(writer, index=False, sheet_name="Квартили")
    buf.seek(0)
    return buf
