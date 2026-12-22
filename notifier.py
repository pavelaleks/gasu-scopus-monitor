"""Ежедневная проверка Scopus: новые статьи → Supabase и сообщение в Telegram.

Запускается из GitHub Actions (.github/workflows/scopus_notify.yml).
Что проверяет:
  * ваши статьи (Scopus Author ID и ORCID);
  * статьи ГАГУ за текущий и прошлый год;
  * ваши вышедшие статьи в журналах Белого списка (Crossref и OpenAlex по ORCID).

Первый запуск только заполняет базу и присылает сводку, без сотни сообщений
о старых статьях.

Переменные окружения:
  SCOPUS_API_KEY, SUPABASE_URL, SUPABASE_SERVICE_KEY,
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (можно несколько через запятую),
  MY_SCOPUS_ID, MY_ORCID,
  GASU_NOTIFY = digest (одна сводка, по умолчанию) | each | off,
  GASU_YEARS_BACK = 1 (текущий год и столько лет назад),
  REPORT_ALWAYS = 1 — прислать итог, даже если нового нет (ручной /check),
  TASK = check (по умолчанию) | list | gasu | author,
  TASK_ARGS — период: «», «2025», «2021-2026»; для list ещё фильтр: «scopus 2025», «wl 2025».

Задачи бота:
  list — ваши статьи за период: Word по ГОСТ, Word по APA, Excel (все, только Scopus или только БС);
  gasu — сводка по статьям ГАГУ за период: текст и Excel.
Ежедневная проверка ещё и сообщает о новых цитированиях ваших статей.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

import requests

from gasu import GASU_FOUNDED_YEAR, build_query, normalize_orcid, quoted, record_has_gasu
from report import author_display_name
from scopus_client import enrich_record_authors, fetch_scopus_data

TELEGRAM_API = "https://api.telegram.org"
MAX_TELEGRAM_TEXT = 4000
MAX_AUTHORS_SHOWN = 8
MAX_DIGEST_ITEMS = 25

_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>]+", re.IGNORECASE)


# ---------------------------------------------------------------- запросы Scopus


def mine_query(scopus_id: str, orcid: str) -> str:
    parts = []
    ident = "".join(ch for ch in str(scopus_id or "") if ch.isdigit())
    if ident:
        parts.append(f"AU-ID({ident})")
    oid = normalize_orcid(orcid)
    if oid:
        parts.append(f"ORCID({quoted(oid)})")
    return " OR ".join(parts)


def gasu_query(today: date, years_back: int) -> str:
    date_filter = {
        "mode": "range",
        "year_start": today.year - max(0, years_back),
        "year_end": today.year + 1,  # статьи «в печати» с датой следующего года
    }
    return build_query("Мониторинг ГАГУ", "", "", date_filter, False)


def normalize_doi(value: str) -> str:
    text = (value or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi.org/", "doi:"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text.strip().rstrip(".,;")


def extract_doi(text: str) -> str:
    match = _DOI_RE.search(text or "")
    return normalize_doi(match.group(0)) if match else ""


# ---------------------------------------------------------------- записи и план


def _int_or_none(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def format_authors(record: dict, limit: int = MAX_AUTHORS_SHOWN) -> str:
    names = [author_display_name(a) for a in record.get("authors") or []]
    names = [name for name in names if name]
    total = max(len(names), record.get("author_count") or 0)
    shown = ", ".join(names[:limit])
    if total > limit:
        shown += f" и ещё {total - limit}"
    return shown


def record_to_row(record: dict, *, is_mine: bool, is_gasu: bool) -> dict:
    cover = (record.get("cover_date") or "").strip()
    quartile = record.get("scimago_quartile") or ""
    return {
        "eid": record["eid"],
        "scopus_id": record.get("scopus_id") or None,
        "doi": record.get("doi") or None,
        "title": record.get("title") or "",
        "journal": record.get("journal") or None,
        "cover_date": cover if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cover) else None,
        "year": _int_or_none(record.get("year")),
        "volume": record.get("volume") or None,
        "issue": record.get("issue") or None,
        "pages": record.get("pages") or None,
        "authors": format_authors(record, limit=50) or None,
        "author_count": _int_or_none(record.get("author_count")),
        "affiliation": record.get("affiliation") or None,
        "issns": list(record.get("issns") or []) or None,
        "quartile": quartile if quartile in {"Q1", "Q2", "Q3", "Q4"} else None,
        "sjr": _float_or_none(record.get("scimago_sjr")),
        "cited_by": _int_or_none(record.get("cited_by_count")),
        "is_mine": is_mine,
        "is_gasu": is_gasu,
        "wl_level": record.get("wl_level"),
        "wl_level_now": record.get("wl_level_now"),
        "wl_title": record.get("wl_title") or None,
        "source": record.get("source") or "scopus",
    }


def row_to_record(row: dict) -> dict:
    """Строка scopus_papers → запись как из Scopus (для статей вне Scopus в /list)."""
    authors = []
    for part in (row.get("authors") or "").split(", "):
        bits = part.strip().rsplit(" ", 1)
        if bits and bits[0] and not bits[0].startswith("и ещё"):
            authors.append({"surname": bits[0], "given": "", "initials": bits[1] if len(bits) > 1 else ""})
    return {
        "eid": row.get("eid"),
        "scopus_id": row.get("scopus_id") or "",
        "source": row.get("source") or "scopus",
        "doi": row.get("doi") or "",
        "title": row.get("title") or "",
        "journal": row.get("journal") or "",
        "year": str(row.get("year") or ""),
        "cover_date": row.get("cover_date") or "",
        "volume": row.get("volume") or "",
        "issue": row.get("issue") or "",
        "pages": row.get("pages") or "",
        "authors": authors,
        "affiliation": row.get("affiliation") or "",
        "issns": row.get("issns") or [],
        "cited_by_count": row.get("cited_by"),
    }


@dataclass
class Plan:
    new_rows: list[dict] = field(default_factory=list)
    update_rows: list[dict] = field(default_factory=list)
    notify_mine: list[dict] = field(default_factory=list)
    notify_gasu: list[dict] = field(default_factory=list)
    citations: list[tuple[dict, int, int]] = field(default_factory=list)  # статья, было, стало


def plan_changes(
    mine: list[dict],
    gasu: list[dict],
    existing: dict[str, dict],
    *,
    bootstrap: bool,
    now_iso: str,
) -> Plan:
    """Что вставить, что обновить и о чём написать.

    existing: строки из базы по eid (нужны is_mine, is_gasu, notified_at).
    """
    mine_eids = {rec["eid"] for rec in mine if rec.get("eid")}
    gasu_eids = {rec["eid"] for rec in gasu if rec.get("eid")}
    by_eid: dict[str, dict] = {}
    for rec in [*mine, *gasu]:
        if rec.get("eid"):
            by_eid.setdefault(rec["eid"], rec)

    plan = Plan()
    for eid, rec in by_eid.items():
        old = existing.get(eid)
        is_mine = eid in mine_eids or bool(old and old.get("is_mine"))
        is_gasu = eid in gasu_eids or record_has_gasu(rec) or bool(old and old.get("is_gasu"))
        row = record_to_row(rec, is_mine=is_mine, is_gasu=is_gasu)
        if old is None:
            if not bootstrap:
                row["first_seen_at"] = now_iso
                row["notified_at"] = now_iso
                (plan.notify_mine if is_mine else plan.notify_gasu).append(rec)
            plan.new_rows.append(row)
            continue
        plan.update_rows.append(row)
        old_cited, new_cited = old.get("cited_by"), row.get("cited_by")
        if (
            is_mine
            and not bootstrap
            and isinstance(old_cited, int)
            and isinstance(new_cited, int)
            and new_cited > old_cited
        ):
            plan.citations.append((rec, old_cited, new_cited))
        # Статья уже была как «ГАГУ», а теперь нашлась и в вашем профиле.
        if is_mine and not old.get("is_mine") and not bootstrap:
            plan.notify_mine.append(rec)
    return plan


# ---------------------------------------------------------------- тексты Telegram


def esc(value) -> str:
    return html.escape(str(value or ""), quote=False)


def scopus_link(record: dict) -> str:
    if (record.get("source") or "scopus") != "scopus":  # статья вне Scopus — ссылка на DOI
        if record.get("doi"):
            return f"https://doi.org/{record['doi']}"
        return f"https://openalex.org/{record.get('openalex_id') or ''}"
    scopus_id = (record.get("scopus_id") or "").strip()
    if scopus_id:
        return f"https://www.scopus.com/pages/publications/{scopus_id}"
    return f"https://www.scopus.com/record/display.uri?eid={record.get('eid', '')}&origin=resultslist"


def quartile_text(record: dict) -> str:
    quartile = record.get("scimago_quartile") or ""
    if quartile not in {"Q1", "Q2", "Q3", "Q4"}:
        return "квартиль не найден"
    year = record.get("scimago_year")
    suffix = "" if record.get("scimago_matched") or not year else f" (SJR {year})"
    return f"{quartile}{suffix}"


def whitelist_text(record: dict) -> str:
    level, now = record.get("wl_level"), record.get("wl_level_now")
    if level:
        return f"уровень {level}" + (f" (сейчас {now})" if now and now != level else "")
    if record.get("wl_title"):
        if record.get("wl_state") == "discontinued":
            return "журнал исключён из списка"
        return f"на год публикации журнала в списке не было (сейчас уровень {now})" if now else "уровня нет"
    return "журнала нет в списке"


def whitelist_line(records: list[dict]) -> str:
    """«Белый список: ур. 1 — 2, ур. 2 — 5, нет — 3 · и Scopus, и БС: 7»."""
    if not any("wl_level" in rec for rec in records):
        return ""
    from whitelist import both_lists_count, level_share_rows

    parts = [f"{row['Уровень'].lower()} — {row['Публикаций']}" for row in level_share_rows(records) if row["Публикаций"]]
    return "<b>Белый список (на год публикации):</b> " + ", ".join(parts) + \
        f"\nВ Scopus и в Белом списке одновременно: {both_lists_count(records)}"


def paper_message(record: dict, header: str) -> str:
    lines = [header, "", f"<b>{esc(record.get('title'))}</b>"]
    where = ", ".join(
        part
        for part in (
            esc(record.get("journal")),
            esc(record.get("year")),
            f"т. {esc(record['volume'])}" if record.get("volume") else "",
            f"№ {esc(record['issue'])}" if record.get("issue") else "",
        )
        if part
    )
    if where:
        lines.append(where)
    scopus = (record.get("source") or "scopus") == "scopus"
    if scopus:
        lines.append(f"Квартиль SCImago: {esc(quartile_text(record))}")
    if "wl_level" in record:
        lines.append(f"Белый список: {esc(whitelist_text(record))}")
        if scopus and record.get("wl_level"):
            lines.append("✅ Учтена и в Scopus, и в Белом списке")
    authors = format_authors(record)
    if authors:
        lines.append(f"Авторы: {esc(authors)}")
    links = [f'<a href="{esc(scopus_link(record))}">Scopus</a>'] if scopus else []
    if record.get("doi"):
        links.append(f'<a href="https://doi.org/{esc(record["doi"])}">DOI</a>')
    lines.append(" · ".join(links))
    return "\n".join(lines)[:MAX_TELEGRAM_TEXT]


def gasu_digest(records: list[dict]) -> str:
    lines = [f"🏛 Новые статьи ГАГУ в Scopus: {len(records)}", ""]
    for index, rec in enumerate(records[:MAX_DIGEST_ITEMS], start=1):
        authors = format_authors(rec, limit=3)
        quartile = rec.get("scimago_quartile")
        q = f" · {quartile}" if quartile in {"Q1", "Q2", "Q3", "Q4"} else ""
        lines.append(
            f'{index}. <a href="{esc(scopus_link(rec))}">{esc(rec.get("title"))}</a>'
            f" — {esc(rec.get('journal'))}{q}"
            + (f"\n    {esc(authors)}" if authors else "")
        )
    if len(records) > MAX_DIGEST_ITEMS:
        lines.append(f"…и ещё {len(records) - MAX_DIGEST_ITEMS}")
    text = "\n".join(lines)
    if len(text) > MAX_TELEGRAM_TEXT:
        text = text[: MAX_TELEGRAM_TEXT - 1].rsplit("\n", 1)[0] + "\n…"
    return text


def citations_message(items: list[tuple[dict, int, int]]) -> str:
    total_new = sum(new - old for _, old, new in items)
    lines = [f"📈 <b>Новые цитирования ваших статей: +{total_new}</b>", ""]
    for rec, old, new in sorted(items, key=lambda item: item[1] - item[2]):
        lines.append(
            f'• <a href="{esc(scopus_link(rec))}">{esc(rec.get("title"))}</a> '
            f"({esc(rec.get('year'))}): {old} → <b>{new}</b> (+{new - old})"
        )
    text = "\n".join(lines)
    if len(text) > MAX_TELEGRAM_TEXT:
        text = text[: MAX_TELEGRAM_TEXT - 1].rsplit("\n", 1)[0] + "\n…"
    return text


_PERIOD_RE = re.compile(r"^\s*(\d{4})\s*(?:[-–—]|\.\.)\s*(\d{4})\s*$")


def parse_period(text: str, today: date) -> tuple[int, int] | None:
    """«» → None (все годы); «2025» → (2025, 2025); «2021-2026» → (2021, 2026)."""
    text = (text or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}", text):
        year = int(text)
        span = (year, year)
    else:
        match = _PERIOD_RE.match(text)
        if not match:
            raise ValueError(f"Не понял период «{text}». Пример: 2025 или 2021-2026")
        span = tuple(sorted((int(match.group(1)), int(match.group(2)))))
    if span[0] < GASU_FOUNDED_YEAR or span[1] > today.year + 1:
        raise ValueError(f"Период должен быть в пределах {GASU_FOUNDED_YEAR}–{today.year + 1}")
    return span


def period_label(span: tuple[int, int] | None) -> str:
    if span is None:
        return "за все годы"
    if span[0] == span[1]:
        return f"за {span[0]} год"
    return f"за {span[0]}–{span[1]} годы"


def period_suffix(span: tuple[int, int] | None) -> str:
    if span is None:
        return "vse_gody"
    return str(span[0]) if span[0] == span[1] else f"{span[0]}-{span[1]}"


def with_period(query: str, span: tuple[int, int] | None) -> str:
    if span is None:
        return query
    return f"({query}) AND PUBYEAR > {span[0] - 1} AND PUBYEAR < {span[1] + 1}"


def gasu_summary(records: list[dict], span: tuple[int, int] | None) -> str:
    from report import author_stats, build_report, ru_publications
    from scimago import quartile_share_rows

    report = build_report(records)
    lines = [f"🏛 <b>Статьи ГАГУ в Scopus {period_label(span)}: {ru_publications(len(records))}</b>", ""]
    if len(report.year_rows) > 1:
        lines.append("<b>По годам:</b> " + ", ".join(f"{year} — {count}" for year, count in sorted(report.counts.items())))
        lines.append("")
    quartiles = [row for row in quartile_share_rows(records) if row["Публикаций"]]
    if quartiles:
        lines.append("<b>Квартили SCImago:</b> " + ", ".join(
            f"{row['Квартиль']} — {row['Публикаций']} ({row['Доля']})" for row in quartiles
        ))
        lines.append("")
    wl = whitelist_line(records)
    if wl:
        lines.append(wl)
        lines.append("")
    authors = author_stats(records, only_gasu=True, limit=10)
    if authors:
        lines.append("<b>Самые активные авторы:</b>")
        for index, row in enumerate(authors, start=1):
            q12 = row["Q1"] + row["Q2"]
            lines.append(f"{index}. {esc(row['Автор'])} — {row['Публикаций']}" + (f" (Q1–Q2: {q12})" if q12 else ""))
        lines.append("")
    if report.top_journals:
        lines.append("<b>Чаще всего публикуются в:</b>")
        for name, count in report.top_journals[:5]:
            lines.append(f"• {esc(name)} — {count}")
    text = "\n".join(lines).rstrip()
    if len(text) > MAX_TELEGRAM_TEXT:
        text = text[: MAX_TELEGRAM_TEXT - 1].rsplit("\n", 1)[0] + "\n…"
    return text


def check_report(
    *,
    mine_total: int,
    gasu_total: int,
    new_mine: int,
    new_gasu: int,
    nothing_new: bool,
    new_citations: int = 0,
    new_whitelist: int = 0,
    whitelist_total: int = 0,
) -> str:
    """Итог ручной проверки (/check): чтобы после команды не было тишины."""
    head = "✅ <b>Проверка завершена: новых статей нет</b>" if nothing_new else "✅ <b>Проверка завершена</b>"
    lines = [head, ""]
    if not nothing_new:
        lines.append(
            f"Новых ваших в Scopus: {new_mine}, вышедших в Белом списке (вне Scopus): {new_whitelist}, "
            f"ГАГУ: {new_gasu}, новых цитирований: {new_citations}"
        )
    lines.append(f"Ваших статей в Scopus: {mine_total}")
    if whitelist_total:
        lines.append(f"Ваших статей вне Scopus в журналах Белого списка: {whitelist_total}")
    lines.append(f"Статей ГАГУ за текущий и прошлый год: {gasu_total}")
    return "\n".join(lines)


# ---------------------------------------------------------------- клиенты


class Supabase:
    def __init__(self, url: str, key: str):
        self.base = url.rstrip("/") + "/rest/v1"
        self.headers = {"apikey": key, "Content-Type": "application/json"}
        # Старые ключи service_role — JWT; новые sb_secret_… шлются только в apikey.
        if key.startswith("eyJ"):
            self.headers["Authorization"] = f"Bearer {key}"

    def _check(self, response: requests.Response) -> requests.Response:
        if response.status_code >= 300:
            raise RuntimeError(f"Supabase {response.status_code}: {response.text[:500]}")
        return response

    @staticmethod
    def _retry(call, attempts: int = 4):
        """Повтор при сбоях сети и шлюза (Cloudflare отвечает HTML-страницей ошибки)."""
        for attempt in range(attempts):
            try:
                response = call()
            except requests.RequestException:
                if attempt == attempts - 1:
                    raise
            else:
                transient = response.status_code >= 500 or (
                    response.status_code >= 400 and response.text.lstrip().startswith("<")
                )
                if not transient or attempt == attempts - 1:
                    return response
            time.sleep(2 * (attempt + 1))

    def count(self, table: str, filters: dict) -> int:
        response = self._retry(lambda: requests.head(
            f"{self.base}/{table}",
            headers={**self.headers, "Prefer": "count=exact"},
            params={**filters, "select": "*"},
            timeout=60,
        ))
        self._check(response)
        return int((response.headers.get("Content-Range") or "*/0").rsplit("/", 1)[-1] or 0)

    def select(self, table: str, params: dict) -> list[dict]:
        response = requests.get(f"{self.base}/{table}", headers=self.headers, params=params, timeout=60)
        return self._check(response).json()

    def insert(self, table: str, rows: list[dict], *, upsert_on: str | None = None, returning: bool = False):
        if not rows:
            return []
        prefer = ["return=representation" if returning else "return=minimal"]
        params = {}
        if upsert_on:
            prefer.append("resolution=merge-duplicates")
            params["on_conflict"] = upsert_on
        headers = {**self.headers, "Prefer": ",".join(prefer)}
        result = []
        for start in range(0, len(rows), 200):
            body = json.dumps(rows[start : start + 200], ensure_ascii=False)
            response = self._retry(
                lambda: requests.post(f"{self.base}/{table}", headers=headers, params=params, data=body, timeout=60)
            )
            self._check(response)
            if returning:
                result.extend(response.json())
        return result

    def update(self, table: str, filters: dict, values: dict) -> None:
        response = requests.patch(
            f"{self.base}/{table}",
            headers={**self.headers, "Prefer": "return=minimal"},
            params=filters,
            data=json.dumps(values, ensure_ascii=False),
            timeout=60,
        )
        self._check(response)

    def delete(self, table: str, filters: dict) -> None:
        response = requests.delete(
            f"{self.base}/{table}",
            headers={**self.headers, "Prefer": "return=minimal"},
            params=filters,
            timeout=60,
        )
        self._check(response)

    def existing_papers(self, eids: list[str]) -> dict[str, dict]:
        found: dict[str, dict] = {}
        for start in range(0, len(eids), 80):
            chunk = eids[start : start + 80]
            rows = self.select(
                "scopus_papers",
                {
                    "select": "eid,doi,source,is_mine,is_gasu,cited_by",
                    "eid": "in.(" + ",".join(f'"{eid}"' for eid in chunk) + ")",
                },
            )
            found.update({row["eid"]: row for row in rows})
        return found


class Telegram:
    def __init__(self, token: str, chat_ids: str):
        self.token = token
        self.chat_ids = [part.strip() for part in (chat_ids or "").split(",") if part.strip()]

    def send(self, text: str, reply_markup: dict | None = None) -> None:
        for chat_id in self.chat_ids:
            payload = {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if reply_markup:
                payload["reply_markup"] = reply_markup
            response = requests.post(f"{TELEGRAM_API}/bot{self.token}/sendMessage", json=payload, timeout=30)
            if response.status_code != 200:
                print(f"Telegram error {response.status_code}: {response.text[:300]}", file=sys.stderr)

    def send_document(self, filename: str, data: bytes, caption: str = "") -> None:
        for chat_id in self.chat_ids:
            response = requests.post(
                f"{TELEGRAM_API}/bot{self.token}/sendDocument",
                data={"chat_id": chat_id, "caption": caption[:1000], "parse_mode": "HTML"},
                files={"document": (filename, data)},
                timeout=60,
            )
            if response.status_code != 200:
                print(f"Telegram error {response.status_code}: {response.text[:300]}", file=sys.stderr)


# ---------------------------------------------------------------- запуск


@dataclass
class Config:
    scopus_key: str
    supabase_url: str
    supabase_key: str
    telegram_token: str
    telegram_chats: str
    my_scopus_id: str
    my_orcid: str
    gasu_notify: str = "digest"
    gasu_years_back: int = 1
    report_always: bool = False
    task: str = "check"
    task_args: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        missing = [
            name
            for name in ("SCOPUS_API_KEY", "SUPABASE_URL", "SUPABASE_SERVICE_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
            if not os.getenv(name, "").strip()
        ]
        if missing:
            raise SystemExit("Не заданы переменные: " + ", ".join(missing))
        return cls(
            scopus_key=os.environ["SCOPUS_API_KEY"].strip(),
            supabase_url=os.environ["SUPABASE_URL"].strip(),
            supabase_key=os.environ["SUPABASE_SERVICE_KEY"].strip(),
            telegram_token=os.environ["TELEGRAM_BOT_TOKEN"].strip(),
            telegram_chats=os.environ["TELEGRAM_CHAT_ID"].strip(),
            my_scopus_id=os.getenv("MY_SCOPUS_ID", "").strip(),
            my_orcid=os.getenv("MY_ORCID", "").strip(),
            gasu_notify=(os.getenv("GASU_NOTIFY") or "digest").strip().lower(),
            gasu_years_back=int(os.getenv("GASU_YEARS_BACK") or 1),
            report_always=(os.getenv("REPORT_ALWAYS") or "").strip().lower() in {"1", "true", "yes"},
            task=(os.getenv("TASK") or "check").strip().lower(),
            task_args=(os.getenv("TASK_ARGS") or "").strip(),
        )


def attach_quartiles(records: list[dict]) -> None:
    """Квартиль SCImago и уровень Белого списка."""
    try:
        from scimago import attach_scimago

        attach_scimago(records)
    except Exception as exc:  # квартиль — приятное дополнение, не повод падать
        print(f"SCImago lookup failed: {exc}", file=sys.stderr)
    try:
        from whitelist import attach_whitelist

        attach_whitelist(records)
    except Exception as exc:
        print(f"Whitelist lookup failed: {exc}", file=sys.stderr)


def sync_whitelist(db) -> int:
    """Копия справочника Белого списка в Supabase (для /doi в боте). Только если версия сменилась."""
    from whitelist import get_index, normalize_issn

    index = get_index()
    if not index.version:
        return 0
    rows: dict[str, dict] = {}
    for journal in index.journals:
        issns = [normalize_issn(i) for i in journal.issns if normalize_issn(i)]
        if not issns or issns[0] in rows:
            continue
        rows[issns[0]] = {
            "key": issns[0],
            "title": journal.display_title,
            "issns": issns,
            "levels": {str(year): level for year, level in journal.levels.items()},
            "level_now": journal.current_level(),
            "state": journal.state or None,
            "accepted": journal.accepted or None,
            "discontinued": journal.discontinued or None,
            "in_scopus": journal.in_scopus,
            "version": index.version,
        }
    # Копия полная, только если загружены все журналы этой версии (загрузку мог прервать сбой сети).
    if db.count("scopus_whitelist", {"version": f"eq.{index.version}"}) == len(rows):
        return 0
    db.insert("scopus_whitelist", list(rows.values()), upsert_on="key")
    db.delete("scopus_whitelist", {"version": f"neq.{index.version}"})
    print(f"Whitelist synced: {len(rows)} journals, version {index.version}")
    return len(rows)


def fetch_whitelist_mine(cfg: "Config", scopus_records: list[dict], span=None) -> tuple[list[dict], bool]:
    """Ваши вышедшие статьи в журналах Белого списка, которых нет в Scopus.

    Crossref по ORCID видит статью в день выхода (если издатель передал ORCID),
    OpenAlex полнее, но с задержкой. Второй флаг — удалось ли спросить OpenAlex.
    """
    if not cfg.my_orcid:
        return [], False
    from openalex import fetch_crossref_by_orcid, fetch_orcid_dois, fetch_works_by_orcid, merge_by_doi, whitelist_only

    try:
        trusted = fetch_orcid_dois(cfg.my_orcid)
    except Exception as exc:
        print(f"ORCID record unavailable: {exc}", file=sys.stderr)
        trusted = set()
    openalex_ok = True
    try:
        works = fetch_works_by_orcid(cfg.my_orcid, span, trusted_dois=trusted)
        print(f"OpenAlex: {len(works)} confirmed works, ORCID record DOIs: {len(trusted)}")
    except Exception as exc:
        print(f"OpenAlex failed: {exc}", file=sys.stderr)
        works, openalex_ok = [], False
    try:
        crossref = fetch_crossref_by_orcid(cfg.my_orcid, span)
    except Exception as exc:
        print(f"Crossref failed: {exc}", file=sys.stderr)
        crossref = []
    records = merge_by_doi(works, crossref)
    attach_quartiles(records)
    return whitelist_only(records, scopus_records), openalex_ok


def whitelist_intro(scopus_mine: list[dict], wl_mine: list[dict]) -> str:
    """Один раз, при подключении Белого списка: где сейчас ваши статьи."""
    unique = list({rec["eid"]: rec for rec in scopus_mine if rec.get("eid")}.values())
    lines = ["📗 <b>Подключён Белый список журналов</b>", ""]
    lines.append(f"Ваших статей в Scopus: {len(unique)}")
    line = whitelist_line(unique)
    if line:
        lines.append(line)
    lines.append(f"Ваших статей вне Scopus в журналах Белого списка: {len(wl_mine)}")
    lines += ["", "Теперь у каждой статьи два показателя: квартиль Scopus и уровень Белого списка "
                  "(1 — высший, 4 — низший) на год публикации. Новые статьи в журналах Белого списка "
                  "буду присылать, даже если их нет в Scopus. /mine — весь список."]
    return "\n".join(lines)


def run(cfg: Config, *, today: date | None = None) -> dict:
    today = today or date.today()
    now_iso = datetime.now(timezone.utc).isoformat()
    db = Supabase(cfg.supabase_url, cfg.supabase_key)
    tg = Telegram(cfg.telegram_token, cfg.telegram_chats)

    bootstrap = not db.select("scopus_runs", {"select": "id", "ok": "eq.true", "limit": "1"})
    run_row = db.insert("scopus_runs", [{"bootstrap": bootstrap}], returning=True)[0]

    try:
        try:
            sync_whitelist(db)
        except Exception as exc:
            print(f"Whitelist sync failed: {exc}", file=sys.stderr)

        query = mine_query(cfg.my_scopus_id, cfg.my_orcid)
        mine = fetch_scopus_data(query, cfg.scopus_key, None) if query else []
        gasu = fetch_scopus_data(gasu_query(today, cfg.gasu_years_back), cfg.scopus_key, None)
        print(f"Scopus: mine={len(mine)} gasu={len(gasu)} bootstrap={bootstrap}")

        missing = [rec for rec in [*mine, *gasu] if not rec.get("eid")]
        if missing:
            raise RuntimeError(f"У {len(missing)} статей из Scopus нет EID и Scopus ID — нечего сохранить")

        attach_quartiles([*mine, *gasu])

        # Вышедшие статьи в журналах Белого списка, которых нет в Scopus (Crossref и OpenAlex по ORCID).
        wl_mine, openalex_ok = fetch_whitelist_mine(cfg, [*mine, *gasu])
        wl_bootstrap = bootstrap or (openalex_ok and not db.select(
            "scopus_runs", {"select": "id", "ok": "eq.true", "openalex": "eq.true", "limit": "1"}
        ))
        # Статья вне Scopus, которая теперь появилась в Scopus: убираем дубль.
        scopus_by_doi = {normalize_doi(r.get("doi") or ""): r for r in mine if r.get("doi")}
        replaced = []
        for row in db.select("scopus_papers", {"select": "eid,doi", "source": "neq.scopus"}):
            match = scopus_by_doi.get(normalize_doi(row.get("doi") or ""))
            if match is not None:
                replaced.append((row, match))
        wl_mine = [rec for rec in wl_mine if rec["eid"] not in {row["eid"] for row, _ in replaced}]
        replaced_eids = {match["eid"] for _, match in replaced}
        complete_my_authors([*mine, *wl_mine], cfg)

        eids = sorted({rec["eid"] for rec in [*mine, *gasu, *wl_mine] if rec.get("eid")})
        existing = db.existing_papers(eids)
        plan = plan_changes(mine, gasu, existing, bootstrap=bootstrap, now_iso=now_iso)
        wl_plan = plan_changes(wl_mine, [], existing, bootstrap=wl_bootstrap, now_iso=now_iso)

        db.insert("scopus_papers", [*plan.new_rows, *wl_plan.new_rows])
        db.insert("scopus_papers", [*plan.update_rows, *wl_plan.update_rows], upsert_on="eid")
        for row, _ in replaced:
            db.delete("scopus_papers", {"eid": f"eq.{row['eid']}"})

        for record in plan.notify_mine:
            header = ("🔎 <b>Ваша статья из Белого списка появилась в Scopus</b>"
                      if record["eid"] in replaced_eids else "🎉 <b>Новая ваша статья в Scopus</b>")
            tg.send(paper_message(record, header))

        # Вышедшие статьи в журналах Белого списка: свежие — по одной, найденные задним числом — списком.
        recent, older = [], []
        for record in wl_plan.notify_mine:
            year = _int_or_none(record.get("year"))
            (recent if year is None or year >= today.year - 1 else older).append(record)
        for record in recent:
            tg.send(paper_message(record, "📗 <b>Вышла ваша статья в журнале Белого списка</b> (в Scopus её пока нет)"))
        if older:
            lines = [f"📗 Нашёл ещё {len(older)} ваших прошлых статей в журналах Белого списка вне Scopus "
                     "(добавил в /wl):", ""]
            lines += [f"• {esc(r.get('title'))} — {esc(r.get('journal'))}, {esc(r.get('year'))}, "
                      f"уровень {r.get('wl_level')}" for r in older[:20]]
            tg.send("\n".join(lines)[:MAX_TELEGRAM_TEXT])

        citations = [*plan.citations, *wl_plan.citations]
        if citations:
            tg.send(citations_message(citations))

        if wl_bootstrap and openalex_ok and not bootstrap:
            tg.send(whitelist_intro(mine, wl_mine))

        if plan.notify_gasu and cfg.gasu_notify == "each":
            for record in plan.notify_gasu:
                tg.send(paper_message(record, "🏛 Новая статья ГАГУ в Scopus"))
        elif plan.notify_gasu and cfg.gasu_notify != "off":
            tg.send(gasu_digest(plan.notify_gasu))

        if bootstrap:
            years = f"{today.year - cfg.gasu_years_back}–{today.year}"
            tg.send(
                "🔔 <b>Мониторинг Scopus и Белого списка подключён</b>\n\n"
                f"Ваших статей в Scopus: {len({r['eid'] for r in mine})}\n"
                f"Статей ГАГУ за {years}: {len(gasu)}\n\n"
                "Буду проверять каждый день и писать только о новых статьях. Команды: /help."
            )

        nothing_new = not (plan.notify_mine or plan.notify_gasu or citations or wl_plan.notify_mine)
        if cfg.report_always and not bootstrap:
            tg.send(check_report(
                mine_total=len({r["eid"] for r in mine}),
                gasu_total=len(gasu),
                new_mine=len(plan.notify_mine),
                new_gasu=len(plan.notify_gasu),
                new_citations=sum(new - old for _, old, new in citations),
                new_whitelist=len(wl_plan.notify_mine),
                whitelist_total=len(wl_mine),
                nothing_new=nothing_new,
            ))

        summary = {
            "ok": True,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "mine_total": len({r["eid"] for r in mine}),
            "gasu_total": len(gasu),
            "new_mine": len(plan.notify_mine),
            "new_gasu": len(plan.notify_gasu),
            "new_citations": sum(new - old for _, old, new in citations),
            "new_whitelist": len(wl_plan.notify_mine),
            "openalex": openalex_ok,
        }
        db.update("scopus_runs", {"id": f"eq.{run_row['id']}"}, summary)
        print(json.dumps(summary, ensure_ascii=False))
        return summary
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        db.update(
            "scopus_runs",
            {"id": f"eq.{run_row['id']}"},
            {"ok": False, "finished_at": datetime.now(timezone.utc).isoformat(), "error": error[:2000]},
        )
        tg.send(f"⚠️ Проверка Scopus не удалась:\n<code>{esc(error[:800])}</code>")
        raise


def _surname_key(author: dict) -> str:
    return (author.get("surname") or "").strip().casefold()


def owner_author(records: list[dict], scopus_id: str, orcid: str) -> dict | None:
    """Как вы записаны в своих статьях: по Author ID или ORCID, иначе самая частая фамилия."""
    orcid = normalize_orcid(orcid) if orcid else ""
    counts: dict[str, int] = {}
    best: dict[str, dict] = {}
    for rec in records:
        seen = set()
        for author in rec.get("authors") or []:
            if (scopus_id and author.get("authid") == scopus_id) or (orcid and author.get("orcid") == orcid):
                return author
            key = _surname_key(author)
            if key and key not in seen:
                seen.add(key)
                counts[key] = counts.get(key, 0) + 1
                # Полнее всего — запись с инициалами или именем.
                prior = best.get(key)
                if prior is None or len(author_display_name(author)) > len(author_display_name(prior)):
                    best[key] = author
    if not counts:
        return None
    key, hits = max(counts.items(), key=lambda kv: kv[1])
    # Фамилия должна встречаться хотя бы в половине статей, иначе это не владелец.
    return best[key] if hits * 2 >= len(records) and hits >= 2 else None


def ensure_owner_in_authors(records: list[dict], scopus_id: str, orcid: str) -> int:
    """Ваши статьи без вас в списке авторов (источник отдал не всех): добавляет вас в конец."""
    owner = owner_author(records, scopus_id, orcid)
    if owner is None:
        return 0
    key = _surname_key(owner)
    added = 0
    for rec in records:
        authors = rec.get("authors") or []
        if any(_surname_key(a) == key for a in authors):
            continue
        rec["authors"] = [*authors, {k: owner.get(k, "") for k in ("surname", "given", "initials", "orcid", "authid")}]
        if isinstance(rec.get("author_count"), int) and rec["author_count"] < len(rec["authors"]):
            rec["author_count"] = len(rec["authors"])
        added += 1
    return added


def complete_my_authors(records: list[dict], cfg: "Config") -> None:
    """Полные списки авторов ваших статей (Scopus в поиске отдаёт только первого)."""
    try:
        enrich_record_authors(records, cfg.scopus_key)
    except Exception as exc:
        print(f"Author enrichment failed: {exc}", file=sys.stderr)
    ensure_owner_in_authors(records, cfg.my_scopus_id, cfg.my_orcid)


def prepare_records(records: list[dict], scopus_key: str) -> None:
    """Полные списки авторов, квартили и области знаний — как в приложении."""
    try:
        enrich_record_authors(records, scopus_key)
    except Exception as exc:
        print(f"Author enrichment failed: {exc}", file=sys.stderr)
    attach_quartiles(records)
    try:
        from subjects import attach_subject_areas

        attach_subject_areas(records, scopus_key)
    except Exception as exc:
        print(f"Subject areas failed: {exc}", file=sys.stderr)


def year_in_span(year, span: tuple[int, int] | None) -> bool:
    if span is None:
        return True
    value = _int_or_none(year)
    return value is not None and span[0] <= value <= span[1]


def newest_first(records: list[dict]) -> list[dict]:
    """Ваш список публикаций: сначала новые (по дате выхода, если её нет — по году), затем по названию."""
    def key(rec: dict) -> tuple[str, str]:
        when = str(rec.get("cover_date") or "")[:10] or f"{_int_or_none(rec.get('year')) or 0:04d}"
        return when, (rec.get("title") or "").casefold()

    by_title = sorted(records, key=lambda rec: (rec.get("title") or "").casefold())
    return sorted(by_title, key=lambda rec: key(rec)[0], reverse=True)


LIST_KINDS = {
    "scopus": "scopus", "скопус": "scopus",
    "wl": "wl", "бс": "wl", "белый": "wl",
}


def parse_list_args(text: str) -> tuple[str, str]:
    """«wl 2025» → ("wl", "2025"); «2021-2026» → ("", "2021-2026")."""
    words = (text or "").split()
    if words and words[0].lower() in LIST_KINDS:
        return LIST_KINDS[words[0].lower()], " ".join(words[1:])
    return "", " ".join(words)


def run_list(cfg: Config, *, today: date | None = None) -> int:
    """/list [scopus|wl] [период]: ваши статьи — Word по ГОСТ, Word по APA и Excel."""
    from exports import build_docx, build_xlsx

    today = today or date.today()
    tg = Telegram(cfg.telegram_token, cfg.telegram_chats)
    kind, period = parse_list_args(cfg.task_args)
    try:
        span = parse_period(period, today)
    except ValueError as exc:
        tg.send(f"⚠️ {esc(exc)}")
        return 0
    query = mine_query(cfg.my_scopus_id, cfg.my_orcid)
    records = fetch_scopus_data(with_period(query, span), cfg.scopus_key, None) if query else []
    prepare_records(records, cfg.scopus_key)

    if kind != "scopus":
        # Статьи вне Scopus в журналах Белого списка: из Crossref/OpenAlex и уже сохранённые в базе.
        extra, _ = fetch_whitelist_mine(cfg, records, span)
        try:
            db = Supabase(cfg.supabase_url, cfg.supabase_key)
            rows = db.select("scopus_papers", {"select": "*", "is_mine": "eq.true", "source": "neq.scopus"})
            saved = [row_to_record(row) for row in rows if year_in_span(row.get("year"), span)]
            attach_quartiles(saved)
            known = {rec["eid"] for rec in extra}
            extra += [rec for rec in saved if rec["eid"] not in known]
        except Exception as exc:
            print(f"Saved papers unavailable: {exc}", file=sys.stderr)
        from openalex import whitelist_only

        records = [*records, *whitelist_only(extra, records)]
        if kind == "wl":
            records = [r for r in records if r.get("wl_level")]
    ensure_owner_in_authors(records, cfg.my_scopus_id, cfg.my_orcid)
    records = newest_first(records)

    what = {"scopus": "в Scopus", "wl": "в журналах Белого списка", "": "в Scopus и в Белом списке"}[kind]
    if not records:
        tg.send(f"Нет ваших статей {what} {period_label(span)}.")
        return 0

    suffix = "_".join(filter(None, [{"scopus": "Scopus", "wl": "BS"}.get(kind, ""), period_suffix(span)]))
    title = f"Список публикаций {what} {period_label(span)}"
    in_scopus_count = sum(1 for r in records if (r.get("source") or "scopus") == "scopus")
    lines = [f"📚 <b>Ваши статьи {what} {period_label(span)}: {len(records)}</b>"]
    if kind != "scopus":
        lines.append(f"В Scopus: {in_scopus_count}, только в Белом списке: {len(records) - in_scopus_count}")
    wl = whitelist_line(records)
    if wl:
        lines.append(wl)
    lines.append("Высылаю ГОСТ, APA и Excel.")
    tg.send("\n".join(lines))
    tg.send_document(f"spisok_GOST_{suffix}.docx", build_docx(records, "ГОСТ 7.0.5", title).getvalue(), "ГОСТ 7.0.5")
    tg.send_document(f"spisok_APA_{suffix}.docx", build_docx(records, "APA", title).getvalue(), "APA 7th")
    xlsx = build_xlsx(
        records,
        extra_columns={
            "Цитирований": [r.get("cited_by_count") if r.get("cited_by_count") is not None else "" for r in records],
            "Ссылка": [scopus_link(r) for r in records],
        },
    )
    tg.send_document(f"spisok_{suffix}.xlsx", xlsx.getvalue(), "Таблица: квартили, уровни Белого списка, DOI, цитирования")
    return len(records)


def run_gasu(cfg: Config, *, today: date | None = None) -> int:
    """/gasu [период]: сводка по статьям ГАГУ и Excel."""
    from exports import build_xlsx, sort_records_for_bibliography

    today = today or date.today()
    tg = Telegram(cfg.telegram_token, cfg.telegram_chats)
    try:
        span = parse_period(cfg.task_args, today) or (today.year, today.year)
    except ValueError as exc:
        tg.send(f"⚠️ {esc(exc)}")
        return 0
    date_filter = {"mode": "range", "year_start": span[0], "year_end": span[1]}
    records = fetch_scopus_data(build_query("Мониторинг ГАГУ", "", "", date_filter, False), cfg.scopus_key, None)
    if not records:
        tg.send(f"В Scopus нет статей ГАГУ {period_label(span)}.")
        return 0
    prepare_records(records, cfg.scopus_key)
    records = sort_records_for_bibliography(records)
    tg.send(gasu_summary(records, span))
    xlsx = build_xlsx(
        records,
        university=True,
        extra_columns={"Scopus": [scopus_link(r) for r in records]},
    )
    tg.send_document(f"GAGU_Scopus_{period_suffix(span)}.xlsx", xlsx.getvalue(), "Статьи, авторы, квартили, журналы")
    return len(records)


ORCID_RE = re.compile(r"\b(\d{4}-\d{4}-\d{4}-\d{3}[\dXx])\b")


def parse_author_args(text: str) -> tuple[str, str, str]:
    """«/author ORCID|Scopus ID [период]» → (orcid, authid, период)."""
    text = (text or "").strip()
    match = ORCID_RE.search(text)
    if match:
        rest = (text[: match.start()] + " " + text[match.end():]).replace("https://orcid.org/", " ")
        return match.group(1).upper(), "", " ".join(rest.split())
    parts = text.split(maxsplit=1)
    if parts and parts[0].isdigit() and len(parts[0]) >= 8:
        return "", parts[0], parts[1].strip() if len(parts) > 1 else ""
    raise ValueError("Пришлите ORCID или Scopus Author ID: /author 0000-0002-1825-0097 или /author 57190000000")


def fetch_author_profile(authid: str, orcid: str, scopus_key: str) -> dict:
    """Author Retrieval (ФИО, аффилиация, h-индекс). Ключ вне сети вуза часто не пускает — тогда {}."""
    from gasu import apply_author_profile, author_retrieval_urls, parse_author_retrieval

    profile: dict = {}
    headers = {"X-ELS-APIKey": scopus_key, "Accept": "application/json"}
    for url in author_retrieval_urls(authid, orcid):
        for view in ("ENHANCED", None):
            try:
                response = requests.get(url, headers=headers, params={"view": view} if view else {}, timeout=45)
                if response.status_code != 200:
                    continue
                apply_author_profile(profile, parse_author_retrieval(response.json()))
            except Exception as exc:
                print(f"Author retrieval failed: {exc}", file=sys.stderr)
            if profile.get("surname") and profile.get("h_index") is not None:
                return profile
    return profile


def author_summary(records: list[dict], profile: dict, span: tuple[int, int] | None) -> str:
    from gasu import h_index_from_citation_counts, profile_display_name
    from report import author_stats, build_report, ru_publications
    from scimago import quartile_share_rows
    from subjects import area_share_rows

    authid = profile.get("authid") or ""
    orcid = profile.get("orcid") or ""
    name = profile_display_name(profile, fallback=authid or orcid)
    lines = [f"👤 <b>{esc(name)}</b>"]
    if profile.get("profile_affil"):
        lines.append(esc(profile["profile_affil"]))
    ids = []
    if authid:
        ids.append(f'Scopus ID: <a href="https://www.scopus.com/authid/detail.uri?authorId={authid}">{authid}</a>')
    if orcid:
        ids.append(f'ORCID: <a href="https://orcid.org/{orcid}">{orcid}</a>')
    if ids:
        lines.append(" · ".join(ids))
    lines.append("")

    cites = [_int_or_none(rec.get("cited_by_count")) or 0 for rec in records]
    lines.append(f"<b>Публикаций в Scopus {period_label(span)}: {ru_publications(len(records))}</b>")
    lines.append(f"Цитирований: {sum(cites)} · h-индекс по этим статьям: {h_index_from_citation_counts(cites)}")
    if span is None and profile.get("h_index") is not None:
        lines.append(f"h-индекс в профиле Scopus: {profile['h_index']}")
    lines.append("")

    report = build_report(records)
    if len(report.year_rows) > 1:
        lines.append("<b>По годам:</b> " + ", ".join(f"{year} — {count}" for year, count in sorted(report.counts.items())))
    quartiles = [row for row in quartile_share_rows(records) if row["Публикаций"] and row["Квартиль"] in {"Q1", "Q2", "Q3", "Q4"}]
    if quartiles:
        lines.append("<b>Квартили SCImago:</b> " + ", ".join(
            f"{row['Квартиль']} — {row['Публикаций']}" for row in quartiles
        ))
    wl = whitelist_line(records)
    if wl:
        lines.append(wl)
    areas = [row for row in area_share_rows(records) if row["Область знаний"] != "Не указано"][:5]
    if areas:
        lines.append("<b>Области:</b> " + ", ".join(
            f"{esc(row['Область знаний'])} — {row['Публикаций']}" for row in areas
        ))
    lines.append("")

    if report.top_journals:
        lines.append("<b>Журналы:</b>")
        for journal, count in report.top_journals[:5]:
            lines.append(f"• {esc(journal)} — {count}")
        lines.append("")

    own = {authid} if authid else set()
    coauthors = [
        row for row in author_stats(records, limit=12)
        if not (row["Author ID"] and row["Author ID"] in own)
        and not (orcid and normalize_orcid(row["ORCID"]).upper() == orcid.upper())
    ]
    # Сам автор есть на каждой статье: если ID не совпал, убираем того, кто на всех.
    coauthors = [row for row in coauthors if row["Публикаций"] < len(records) or len(records) == 1][:6]
    if coauthors:
        lines.append("<b>Частые соавторы:</b> " + ", ".join(
            f"{esc(row['Автор'])} ({row['Публикаций']})" for row in coauthors
        ))
        lines.append("")

    recent = sorted(records, key=lambda r: str(r.get("cover_date") or r.get("year") or ""), reverse=True)[:7]
    lines.append("<b>Последние статьи:</b>")
    for rec in recent:
        quartile = rec.get("scimago_quartile")
        tail = f", {quartile}" if quartile in {"Q1", "Q2", "Q3", "Q4"} else ""
        if rec.get("wl_level"):
            tail += f", БС {rec['wl_level']}"
        lines.append(
            f'• <a href="{scopus_link(rec)}">{esc(rec.get("title"))}</a> — '
            f"{esc(rec.get('journal'))}, {esc(rec.get('year'))}{tail}"
        )
    text = "\n".join(lines).rstrip()
    if len(text) > MAX_TELEGRAM_TEXT:
        text = text[: MAX_TELEGRAM_TEXT - 1].rsplit("\n", 1)[0] + "\n…"
    return text


def run_author(cfg: Config, *, today: date | None = None) -> int:
    """/author ORCID|Scopus ID [период]: публикации другого человека — сводка, ГОСТ и Excel."""
    from exports import build_docx, build_xlsx, sort_records_for_bibliography
    from gasu import authid_on_every_paper, paper_authors_matching, seed_profile_from_authors

    today = today or date.today()
    tg = Telegram(cfg.telegram_token, cfg.telegram_chats)
    try:
        orcid, authid, period = parse_author_args(cfg.task_args)
        span = parse_period(period, today)
    except ValueError as exc:
        tg.send(f"⚠️ {esc(exc)}")
        return 0

    profile = fetch_author_profile(authid, orcid, cfg.scopus_key)
    authid = authid or profile.get("authid") or ""
    records = fetch_scopus_data(with_period(mine_query(authid, orcid), span), cfg.scopus_key, None)
    if orcid and not authid and records:
        # По ORCID находятся только статьи, где он указан; Author ID со всех статей добирает остальные.
        authid = authid_on_every_paper(records)
        if authid:
            records = fetch_scopus_data(with_period(mine_query(authid, orcid), span), cfg.scopus_key, None)
    who = orcid or authid
    if not records:
        tg.send(f"В Scopus не нашёл публикаций {esc(who)} {period_label(span)}.")
        return 0

    for author in paper_authors_matching(records, authid=authid, orcid=orcid):
        for key, value in seed_profile_from_authors([author]).items():
            profile.setdefault(key, value)
    profile["authid"] = profile.get("authid") or authid
    profile["orcid"] = profile.get("orcid") or orcid

    prepare_records(records, cfg.scopus_key)
    records = sort_records_for_bibliography(records)
    tg.send(author_summary(records, profile, span))

    from gasu import profile_display_name

    name = profile_display_name(profile, fallback=who)
    slug = "".join(ch if ch.isalnum() else "_" for ch in (profile.get("surname") or who))[:40] or "author"
    suffix = period_suffix(span)
    title = f"Публикации в Scopus: {name}"
    tg.send_document(f"{slug}_GOST_{suffix}.docx", build_docx(records, "ГОСТ 7.0.5", title).getvalue(), "ГОСТ 7.0.5")
    xlsx = build_xlsx(
        records,
        extra_columns={
            "Цитирований": [r.get("cited_by_count") if r.get("cited_by_count") is not None else "" for r in records],
            "Scopus": [scopus_link(r) for r in records],
        },
    )
    tg.send_document(f"{slug}_Scopus_{suffix}.xlsx", xlsx.getvalue(), "Таблица: квартили, журналы, соавторы, цитирования")
    return len(records)


TASKS = {"check": run, "list": run_list, "gasu": run_gasu, "author": run_author}


def main() -> None:
    cfg = Config.from_env()
    task = TASKS.get(cfg.task)
    if task is None:
        raise SystemExit(f"Неизвестная задача: {cfg.task}")
    try:
        task(cfg)
    except Exception as exc:
        traceback.print_exc()
        if cfg.task != "check":  # check сам сообщает об ошибке
            Telegram(cfg.telegram_token, cfg.telegram_chats).send(
                f"⚠️ Не получилось выполнить /{cfg.task}:\n<code>{esc(f'{type(exc).__name__}: {exc}'[:800])}</code>"
            )
        sys.exit(1)


if __name__ == "__main__":
    main()
