"""Собирает data/whitelist.json.gz из выгрузки Белого списка (journalrank).

    python scripts/build_whitelist.py journalrank_17.12.2026.csv
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from whitelist import journals_from_csv, save_journals, version_from_filename  # noqa: E402


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    source = Path(sys.argv[1])
    journals = journals_from_csv(source)
    version = version_from_filename(source.name)
    path = save_journals(journals, version)
    now = Counter(j.current_level() for j in journals)
    print(f"{path}: {len(journals)} журналов, выгрузка от {version}")
    print("Текущие уровни:", {k: now[k] for k in (1, 2, 3, 4, None)})
    print(f"Размер: {path.stat().st_size // 1024} КБ")


if __name__ == "__main__":
    main()
