"""Белый список журналов (ЕГПНИ, journalrank.rcsi.science): уровень журнала 1–4 по ISSN.

Уровень 1 — высший, 4 — низший. Список пересматривают: в выгрузке есть колонки
level_2023, level_2025, level_2026… Пустая колонка значит «уровень не менялся».

Уровень статьи считается на год публикации: берётся последний пересмотр не позже
этого года (для статей до 2023 года — уровень 2023 года). Если журнал исключён из
списка, статьи после даты исключения уровня не получают.

Справочник data/whitelist.json.gz собирается из выгрузки командой
    python scripts/build_whitelist.py journalrank_ДД.ММ.ГГГГ.csv
"""

from __future__ import annotations

import csv
import gzip
import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

DATA_DIR = Path(__file__).with_name("data")
WHITELIST_PATH = DATA_DIR / "whitelist.json.gz"
FIRST_YEAR = 2023  # первый утверждённый перечень
LEVELS = (1, 2, 3, 4)
NO_LEVEL = "Нет"

_LEVEL_COL = re.compile(r"^level_(\d{4})$")
_ISSN_CHARS = re.compile(r"[^0-9X]")


def normalize_issn(value) -> str:
    text = _ISSN_CHARS.sub("", str(value or "").upper())
    return text if len(text) == 8 else ""


def _ru_date(value: str) -> str:
    """«09.09.2025» → «2025-09-09»."""
    parts = (value or "").strip().split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{parts[2]}-{parts[1].zfill(2)}-{parts[0].zfill(2)}"
    return ""


def _norm_title(value: str) -> str:
    return " ".join(re.sub(r"[^0-9a-zа-яё]+", " ", (value or "").lower()).split())


@dataclass(frozen=True)
class Journal:
    title: str
    issns: tuple[str, ...]
    levels: dict  # {год пересмотра: уровень}
    state: str = ""  # "", "warning", "discontinued"
    accepted: str = ""  # ГГГГ-ММ-ДД
    discontinued: str = ""  # ГГГГ-ММ-ДД
    in_scopus: bool = False

    @property
    def titles(self) -> list[str]:
        """В выгрузке бывает несколько названий через «|» (латиница и кириллица)."""
        return [t.strip() for t in self.title.split("|") if t.strip()]

    @property
    def display_title(self) -> str:
        variants = self.titles
        return next((t for t in variants if re.search(r"[а-яё]", t, re.I)), variants[0] if variants else "")

    def level_for_year(self, year: int | None, pub_date: str = "") -> int | None:
        """Уровень для статьи этого года; None — журнала тогда не было в списке."""
        if self.discontinued:
            when = pub_date or (f"{year}-12-31" if year else "")
            if not when or when >= self.discontinued:
                return None
        target = max(int(year or 0), FIRST_YEAR) if year else None
        revisions = sorted(self.levels.items(), reverse=True)
        for rev_year, level in revisions:
            if target is None or rev_year <= target:
                return level
        return None

    def current_level(self) -> int | None:
        if self.discontinued:
            return None
        return self.level_for_year(None)


def journals_from_csv(path: str | Path) -> list[Journal]:
    """Выгрузка journalrank (TSV в кавычках, UTF-8 с BOM) → список журналов."""
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        level_cols = {
            name: int(match.group(1))
            for name in reader.fieldnames or []
            if (match := _LEVEL_COL.match(name.strip()))
        }
        journals = []
        for row in reader:
            levels = {}
            for col, rev_year in level_cols.items():
                value = (row.get(col) or "").strip()
                if value.isdigit() and int(value) in LEVELS:
                    levels[rev_year] = int(value)
            issns = tuple(dict.fromkeys(i for i in map(normalize_issn, (row.get("issns") or "").split("|")) if i))
            if not levels or not issns:
                continue
            journals.append(
                Journal(
                    title=(row.get("title") or "").strip(),
                    issns=issns,
                    levels=levels,
                    state=(row.get("state") or "").strip(),
                    accepted=_ru_date(row.get("date_accepted") or ""),
                    discontinued=_ru_date(row.get("date_discontinued") or ""),
                    in_scopus=(row.get("scopus") or "").strip().lower() == "yes",
                )
            )
    return journals


def save_journals(journals: list[Journal], version: str, path: Path = WHITELIST_PATH) -> Path:
    payload = {
        "version": version,
        "journals": [
            [j.title, list(j.issns), {str(y): l for y, l in j.levels.items()}, j.state, j.accepted, j.discontinued,
             int(j.in_scopus)]
            for j in journals
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
    return path


class WhitelistIndex:
    def __init__(self, journals: list[Journal], version: str = ""):
        self.version = version
        self.journals = journals
        self.by_issn: dict[str, Journal] = {}
        self.by_title: dict[str, Journal] = {}
        for journal in journals:
            for issn in journal.issns:
                self.by_issn.setdefault(issn, journal)
            for variant in journal.titles:
                key = _norm_title(variant)
                if key:
                    self.by_title.setdefault(key, journal)

    def find(self, issns=(), title: str = "") -> Journal | None:
        for issn in issns or ():
            journal = self.by_issn.get(normalize_issn(issn))
            if journal is not None:
                return journal
        key = _norm_title(title)
        return self.by_title.get(key) if key else None


def load_index(path: Path = WHITELIST_PATH) -> WhitelistIndex:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        payload = json.load(handle)
    journals = [
        Journal(
            title=title,
            issns=tuple(issns),
            levels={int(y): int(l) for y, l in levels.items()},
            state=state,
            accepted=accepted,
            discontinued=discontinued,
            in_scopus=bool(in_scopus),
        )
        for title, issns, levels, state, accepted, discontinued, in_scopus in payload["journals"]
    ]
    return WhitelistIndex(journals, payload.get("version", ""))


_INDEX: WhitelistIndex | None = None


def get_index() -> WhitelistIndex:
    global _INDEX
    if _INDEX is None:
        _INDEX = load_index()
    return _INDEX


def _record_year(record: dict) -> int | None:
    text = str(record.get("year") or "").strip()
    return int(text) if text.isdigit() else None


def attach_whitelist(records: list[dict], index: WhitelistIndex | None = None) -> None:
    """Добавляет к статьям: wl_level (на год публикации), wl_level_now (текущий), wl_title, wl_state.

    Сверка по ISSN статьи; если ISSN нет — по точному названию журнала.
    """
    lookup = index or get_index()
    for rec in records:
        journal = lookup.find(rec.get("issns") or [], rec.get("journal") or "")
        if journal is None:
            rec.update(wl_level=None, wl_level_now=None, wl_title="", wl_state="", wl_in_scopus=None)
            continue
        pub_date = str(rec.get("cover_date") or "")[:10]
        rec.update(
            wl_level=journal.level_for_year(_record_year(rec), pub_date),
            wl_level_now=journal.current_level(),
            wl_title=journal.display_title,
            wl_state="discontinued" if journal.discontinued else journal.state,
            wl_in_scopus=journal.in_scopus,
        )


def in_scopus(record: dict) -> bool:
    return (record.get("source") or "scopus") == "scopus"


def format_level_cell(record: dict) -> str:
    """Ячейка таблицы: «2», «2 (сейчас 1)», «исключён», «Нет»."""
    level, now = record.get("wl_level"), record.get("wl_level_now")
    if level is None:
        if record.get("wl_title") and record.get("wl_state") == "discontinued":
            return "исключён"
        if record.get("wl_title") and now:
            return f"нет (сейчас {now})"
        return NO_LEVEL
    if now and now != level:
        return f"{level} (сейчас {now})"
    return str(level)


def badges(record: dict) -> str:
    """Короткая подпись для Telegram: «Scopus Q1 · БС 2»."""
    parts = []
    if in_scopus(record):
        quartile = record.get("scimago_quartile") or record.get("quartile")
        parts.append(f"Scopus {quartile}" if quartile in {"Q1", "Q2", "Q3", "Q4"} else "Scopus")
    level = record.get("wl_level")
    if level:
        now = record.get("wl_level_now")
        parts.append(f"БС {level}" + (f" (сейчас {now})" if now and now != level else ""))
    elif record.get("wl_title"):
        parts.append("БС: " + ("исключён" if record.get("wl_state") == "discontinued" else "не на год публикации"))
    else:
        parts.append("нет в БС")
    return " · ".join(parts)


def level_share_rows(records: list[dict]) -> list[dict]:
    from collections import Counter

    counts = Counter(rec.get("wl_level") if rec.get("wl_level") in LEVELS else NO_LEVEL for rec in records)
    total = len(records)
    rows = []
    for label in (*LEVELS, NO_LEVEL):
        current = counts.get(label, 0)
        if label == NO_LEVEL and not current:
            continue
        share = round(current / total * 100, 1) if total else 0.0
        rows.append({"Уровень": label if label == NO_LEVEL else f"Ур. {label}", "Публикаций": current,
                     "Доля": f"{share:g}%"})
    return rows


def both_lists_count(records: list[dict]) -> int:
    return sum(1 for rec in records if in_scopus(rec) and rec.get("wl_level"))


def version_from_filename(name: str) -> str:
    match = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", name or "")
    return f"{match.group(3)}-{match.group(2)}-{match.group(1)}" if match else date.today().isoformat()
