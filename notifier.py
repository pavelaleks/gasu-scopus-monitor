"""Ежедневная проверка Scopus: новые статьи → Supabase и сообщение в Telegram.

Запускается из GitHub Actions (.github/workflows/scopus_notify.yml).
Что проверяет:
  * ваши статьи (Scopus Author ID и ORCID);
  * статьи ГАГУ за текущий и прошлый год;
  * список ожидания: сданные статьи, которые вы добавили боту командой /add.

Первый запуск только заполняет базу и присылает сводку, без сотни сообщений
о старых статьях.

Переменные окружения:
  SCOPUS_API_KEY, SUPABASE_URL, SUPABASE_SERVICE_KEY,
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (можно несколько через запятую),
  MY_SCOPUS_ID, MY_ORCID,
  GASU_NOTIFY = digest (одна сводка, по умолчанию) | each | off,
  GASU_YEARS_BACK = 1 (текущий год и столько лет назад),
  REPORT_ALWAYS = 1 — прислать итог, даже если нового нет (ручной /check).
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

import requests

from gasu import build_query, normalize_orcid, quoted, record_has_gasu
from report import author_display_name
from scopus_client import fetch_scopus_data

TELEGRAM_API = "https://api.telegram.org"
MAX_TELEGRAM_TEXT = 4000
MAX_AUTHORS_SHOWN = 8
MAX_DIGEST_ITEMS = 25
MAX_WATCH_SEARCHES = 40

BONUS_LABELS = {
    "none": "не подавал",
    "submitted": "📝 подано на премию",
    "paid": "💰 премия получена",
    "rejected": "✖️ отказ",
}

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


def normalize_title(value: str) -> str:
    text = (value or "").casefold().replace("ё", "е")
    return " ".join("".join(ch if ch.isalnum() else " " for ch in text).split())


def titles_match(wanted: str, found: str) -> bool:
    left, right = normalize_title(wanted), normalize_title(found)
    if not left or not right:
        return False
    if left == right:
        return True
    shorter, longer = sorted((left, right), key=len)
    return len(shorter) >= 25 and shorter in longer


def watch_item_query(item: dict) -> str:
    doi = normalize_doi(item.get("doi") or "")
    if doi:
        return f"DOI({quoted(doi)})"
    title = " ".join((item.get("title") or item.get("query") or "").replace('"', " ").split())
    if len(title) < 10:
        return ""
    return f"TITLE({quoted(title)})"


def watch_item_matches(item: dict, record: dict) -> bool:
    doi = normalize_doi(item.get("doi") or "")
    if doi:
        return doi == normalize_doi(record.get("doi") or "")
    return titles_match(item.get("title") or item.get("query") or "", record.get("title") or "")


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
    }


@dataclass
class Plan:
    new_rows: list[dict] = field(default_factory=list)
    update_rows: list[dict] = field(default_factory=list)
    notify_mine: list[dict] = field(default_factory=list)
    notify_gasu: list[dict] = field(default_factory=list)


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
        # Статья уже была как «ГАГУ», а теперь нашлась и в вашем профиле.
        if is_mine and not old.get("is_mine") and not bootstrap:
            plan.notify_mine.append(rec)
    return plan


# ---------------------------------------------------------------- тексты Telegram


def esc(value) -> str:
    return html.escape(str(value or ""), quote=False)


def scopus_link(record: dict) -> str:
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
    lines.append(f"Квартиль SCImago: {esc(quartile_text(record))}")
    authors = format_authors(record)
    if authors:
        lines.append(f"Авторы: {esc(authors)}")
    links = [f'<a href="{esc(scopus_link(record))}">Scopus</a>']
    if record.get("doi"):
        links.append(f'<a href="https://doi.org/{esc(record["doi"])}">DOI</a>')
    lines.append(" · ".join(links))
    return "\n".join(lines)[:MAX_TELEGRAM_TEXT]


def bonus_keyboard(eid: str, status: str = "none") -> dict:
    """Кнопки статуса премии. Тот же формат callback_data понимает бот в Supabase."""
    buttons = []
    if status == "none":
        buttons.append({"text": "📝 Подал на премию", "callback_data": f"b:submitted:{eid}"})
    if status in {"none", "submitted"}:
        buttons.append({"text": "💰 Премия получена", "callback_data": f"b:paid:{eid}"})
    if status != "none":
        buttons.append({"text": "↩️ Сбросить", "callback_data": f"b:none:{eid}"})
    return {"inline_keyboard": [buttons]}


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


def check_report(
    *,
    mine_total: int,
    gasu_total: int,
    new_mine: int,
    new_gasu: int,
    watch_matched: int,
    watch_open: int,
    nothing_new: bool,
) -> str:
    """Итог ручной проверки (/check): чтобы после команды не было тишины."""
    head = "✅ <b>Проверка завершена: новых статей нет</b>" if nothing_new else "✅ <b>Проверка завершена</b>"
    lines = [head, ""]
    if not nothing_new:
        lines.append(f"Новых ваших: {new_mine}, ГАГУ: {new_gasu}, из списка ожидания: {watch_matched}")
    lines.append(f"Ваших статей в Scopus: {mine_total}")
    lines.append(f"Статей ГАГУ за текущий и прошлый год: {gasu_total}")
    if watch_open:
        lines.append(f"Ждут индексации: {watch_open} (/pending)")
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
            response = requests.post(
                f"{self.base}/{table}",
                headers=headers,
                params=params,
                data=json.dumps(rows[start : start + 200], ensure_ascii=False),
                timeout=60,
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

    def existing_papers(self, eids: list[str]) -> dict[str, dict]:
        found: dict[str, dict] = {}
        for start in range(0, len(eids), 80):
            chunk = eids[start : start + 80]
            rows = self.select(
                "scopus_papers",
                {
                    "select": "eid,is_mine,is_gasu,bonus_status",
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
        )


def attach_quartiles(records: list[dict]) -> None:
    try:
        from scimago import attach_scimago

        attach_scimago(records)
    except Exception as exc:  # квартиль — приятное дополнение, не повод падать
        print(f"SCImago lookup failed: {exc}", file=sys.stderr)


def search_watchlist(open_items: list[dict], known: list[dict], scopus_key: str) -> list[tuple[dict, dict]]:
    """Ищет сданные статьи: сначала среди уже скачанных, потом прямым запросом DOI/TITLE.

    Прямой запрос нужен: Scopus часто заводит новой статье отдельный профиль автора,
    и тогда AU-ID её не находит.
    """
    matches: list[tuple[dict, dict]] = []
    searches = 0
    for item in open_items:
        record = next((rec for rec in known if watch_item_matches(item, rec)), None)
        if record is None and searches < MAX_WATCH_SEARCHES:
            query = watch_item_query(item)
            if query:
                searches += 1
                try:
                    found = fetch_scopus_data(query, scopus_key, 10)
                except Exception as exc:
                    print(f"Watchlist search failed for #{item.get('id')}: {exc}", file=sys.stderr)
                    found = []
                record = next((rec for rec in found if watch_item_matches(item, rec)), None)
        if record is not None and record.get("eid"):
            matches.append((item, record))
    return matches


def run(cfg: Config, *, today: date | None = None) -> dict:
    today = today or date.today()
    now_iso = datetime.now(timezone.utc).isoformat()
    db = Supabase(cfg.supabase_url, cfg.supabase_key)
    tg = Telegram(cfg.telegram_token, cfg.telegram_chats)

    bootstrap = not db.select("scopus_runs", {"select": "id", "ok": "eq.true", "limit": "1"})
    run_row = db.insert("scopus_runs", [{"bootstrap": bootstrap}], returning=True)[0]

    try:
        query = mine_query(cfg.my_scopus_id, cfg.my_orcid)
        mine = fetch_scopus_data(query, cfg.scopus_key, None) if query else []
        gasu = fetch_scopus_data(gasu_query(today, cfg.gasu_years_back), cfg.scopus_key, None)
        print(f"Scopus: mine={len(mine)} gasu={len(gasu)} bootstrap={bootstrap}")

        open_items = db.select(
            "scopus_watchlist",
            {"select": "id,query,doi,title,note,added_at", "matched_at": "is.null", "order": "id"},
        )
        watch = search_watchlist(open_items, [*mine, *gasu], cfg.scopus_key)
        watched_records = [rec for _, rec in watch]
        mine_all = [*mine, *watched_records]  # сданные вами статьи — ваши

        missing = [rec for rec in [*mine_all, *gasu] if not rec.get("eid")]
        if missing:
            raise RuntimeError(f"У {len(missing)} статей из Scopus нет EID и Scopus ID — нечего сохранить")

        attach_quartiles([*mine_all, *gasu])
        eids = sorted({rec["eid"] for rec in [*mine_all, *gasu] if rec.get("eid")})
        existing = db.existing_papers(eids)
        plan = plan_changes(mine_all, gasu, existing, bootstrap=bootstrap, now_iso=now_iso)

        db.insert("scopus_papers", plan.new_rows)
        db.insert("scopus_papers", plan.update_rows, upsert_on="eid")

        watched_eids = set()
        for item, record in watch:
            watched_eids.add(record["eid"])
            db.update(
                "scopus_watchlist",
                {"id": f"eq.{item['id']}"},
                {"matched_eid": record["eid"], "matched_at": now_iso},
            )
            added = (item.get("added_at") or "")[:10]
            waited = ""
            if added:
                days = (today - date.fromisoformat(added)).days
                waited = f"\nЖдали {days} дн. (добавлена {added[8:10]}.{added[5:7]}.{added[:4]})"
            tg.send(
                paper_message(record, "✅ <b>Проиндексирована!</b> Статья из вашего списка ожидания" + waited),
                bonus_keyboard(record["eid"], existing.get(record["eid"], {}).get("bonus_status", "none")),
            )

        for record in plan.notify_mine:
            if record["eid"] in watched_eids:
                continue
            tg.send(paper_message(record, "🎉 <b>Новая ваша статья в Scopus</b>"), bonus_keyboard(record["eid"]))

        if plan.notify_gasu and cfg.gasu_notify == "each":
            for record in plan.notify_gasu:
                tg.send(paper_message(record, "🏛 Новая статья ГАГУ в Scopus"))
        elif plan.notify_gasu and cfg.gasu_notify != "off":
            tg.send(gasu_digest(plan.notify_gasu))

        if bootstrap:
            years = f"{today.year - cfg.gasu_years_back}–{today.year}"
            tg.send(
                "🔔 <b>Мониторинг Scopus подключён</b>\n\n"
                f"Ваших статей в Scopus: {len({r['eid'] for r in mine_all})}\n"
                f"Статей ГАГУ за {years}: {len(gasu)}\n\n"
                "Буду проверять Scopus каждый день и писать только о новых статьях.\n"
                "Команды: /bonus — статьи без поданной премии, /add DOI — добавить сданную статью, /help."
            )

        nothing_new = not (plan.notify_mine or plan.notify_gasu or watch)
        if cfg.report_always and not bootstrap:
            tg.send(check_report(
                mine_total=len({r["eid"] for r in mine_all}),
                gasu_total=len(gasu),
                new_mine=len(plan.notify_mine),
                new_gasu=len(plan.notify_gasu),
                watch_matched=len(watch),
                watch_open=len(open_items) - len(watch),
                nothing_new=nothing_new,
            ))

        summary = {
            "ok": True,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "mine_total": len({r["eid"] for r in mine_all}),
            "gasu_total": len(gasu),
            "new_mine": len(plan.notify_mine),
            "new_gasu": len(plan.notify_gasu),
            "watch_matched": len(watch),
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


def main() -> None:
    cfg = Config.from_env()
    try:
        run(cfg)
    except Exception:
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
