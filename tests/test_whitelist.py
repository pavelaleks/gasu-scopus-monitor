import gzip
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import openalex
import whitelist
from whitelist import Journal, WhitelistIndex

HEADER = '"title"\t"issns"\t"level_2023"\t"level_2025"\t"level_2026"\t"scopus"\t"state"\t"date_accepted"\t"date_discontinued"'


def row(*cells):
    return "\t".join(f'"{c}"' for c in cells)


class LevelTests(unittest.TestCase):
    def setUp(self):
        self.imag = Journal("IMAGOLOGIYA", ("24099554",), {2023: 3, 2025: 4})
        self.late = Journal("YAZYKI", ("23126337",), {2025: 2, 2026: 1}, accepted="2025-09-09")
        self.gone = Journal("OLD", ("11111111",), {2023: 2}, state="discontinued", discontinued="2024-07-11")

    def test_level_on_publication_year(self):
        self.assertEqual(self.imag.level_for_year(2021), 3)  # до 2023 — уровень 2023 года
        self.assertEqual(self.imag.level_for_year(2024), 3)
        self.assertEqual(self.imag.level_for_year(2025), 4)
        self.assertEqual(self.imag.level_for_year(2026), 4)  # пустая колонка 2026 — без изменений
        self.assertEqual(self.imag.current_level(), 4)

    def test_journal_added_later(self):
        self.assertIsNone(self.late.level_for_year(2024))
        self.assertEqual(self.late.level_for_year(2025), 2)
        self.assertEqual(self.late.level_for_year(2026), 1)

    def test_discontinued_journal(self):
        self.assertEqual(self.gone.level_for_year(2023, "2023-05-01"), 2)
        self.assertIsNone(self.gone.level_for_year(2024, "2024-08-01"))
        self.assertIsNone(self.gone.current_level())

    def test_attach_and_cells(self):
        index = WhitelistIndex([self.imag, self.late])
        recs = [
            {"issns": ["24099554"], "year": "2021", "scimago_quartile": "Q1"},
            {"issns": ["2312-6337"], "year": "2024"},
            {"issns": [], "journal": "Imagologiya", "year": "2025"},
            {"issns": ["99999999"], "year": "2025", "scimago_quartile": "Q2"},
        ]
        whitelist.attach_whitelist(recs, index)
        self.assertEqual([r["wl_level"] for r in recs], [3, None, 4, None])
        self.assertEqual(whitelist.format_level_cell(recs[0]), "3 (сейчас 4)")
        self.assertEqual(whitelist.format_level_cell(recs[1]), "нет (сейчас 1)")
        self.assertEqual(whitelist.format_level_cell(recs[3]), "Нет")
        self.assertEqual(whitelist.badges(recs[0]), "Scopus Q1 · БС 3 (сейчас 4)")
        self.assertEqual(whitelist.badges(recs[3]), "Scopus Q2 · нет в БС")
        self.assertEqual(whitelist.both_lists_count(recs), 2)
        both = Journal("LATIN NAME|РУССКОЕ НАЗВАНИЕ", ("22222222",), {2023: 1})
        self.assertEqual(both.display_title, "РУССКОЕ НАЗВАНИЕ")
        self.assertIs(WhitelistIndex([both]).find(title="Latin name"), both)
        rows = {r["Уровень"]: r["Публикаций"] for r in whitelist.level_share_rows(recs)}
        self.assertEqual(rows, {"Ур. 1": 0, "Ур. 2": 0, "Ур. 3": 1, "Ур. 4": 1, "Нет": 2})


class CsvTests(unittest.TestCase):
    def test_csv_roundtrip(self):
        text = "\ufeff" + "\r\n".join([
            HEADER,
            row("JOURNAL A", "2409-9554|1234-567X", "3", "4", "", "Yes", "", "20.10.2022", ""),
            row("JOURNAL B", "2312-6337", "", "2", "1", "No", "", "09.09.2025", ""),
            row("NO LEVEL", "0000-0000", "", "", "", "No", "", "", ""),
        ]) + "\r\n"
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "journalrank_17.12.2026.csv"
            src.write_text(text, encoding="utf-8")
            journals = whitelist.journals_from_csv(src)
            self.assertEqual([j.title for j in journals], ["JOURNAL A", "JOURNAL B"])
            self.assertEqual(journals[0].issns, ("24099554", "1234567X"))
            self.assertTrue(journals[0].in_scopus)
            self.assertEqual(journals[1].accepted, "2025-09-09")
            out = whitelist.save_journals(journals, whitelist.version_from_filename(src.name), Path(tmp) / "w.json.gz")
            index = whitelist.load_index(out)
            self.assertEqual(index.version, "2026-12-17")
            self.assertEqual(index.find(["1234567X"]).levels, {2023: 3, 2025: 4})
            with gzip.open(out, "rt", encoding="utf-8") as handle:
                self.assertIn("journals", json.load(handle))

    def test_bundled_reference_loads(self):
        index = whitelist.load_index()
        self.assertGreater(len(index.journals), 30000)
        self.assertEqual(index.find(["19986645"]).display_title, "ВЕСТНИК ТОМСКОГО ГОСУДАРСТВЕННОГО УНИВЕРСИТЕТА. ФИЛОЛОГИЯ")


class OpenAlexTests(unittest.TestCase):
    WORK = {
        "id": "https://openalex.org/W123",
        "doi": "https://doi.org/10.17223/19986645/88/5",
        "title": "Образ  Алтая",
        "publication_year": 2025,
        "publication_date": "2025-04-01",
        "type": "article",
        "primary_location": {"source": {"display_name": "Vestnik TGU. Filologiya", "issn_l": "1998-6645",
                                        "issn": ["1998-6645", "2310-5046"]}},
        "authorships": [{"author": {"display_name": "Pavel Alekseev", "orcid": "https://orcid.org/0000-0003-3680-1785"}}],
        "biblio": {"volume": "88", "issue": None, "first_page": "60", "last_page": "75"},
        "cited_by_count": 2,
    }

    def test_work_to_record(self):
        rec = openalex.work_to_record(self.WORK)
        self.assertEqual(rec["eid"], openalex.nonscopus_eid("10.17223/19986645/88/5"))
        self.assertTrue(rec["eid"].startswith("wl-") and len(rec["eid"]) == 19)
        self.assertEqual(rec["issns"], ["19986645", "23105046"])
        self.assertEqual(rec["title"], "Образ Алтая")
        self.assertEqual(rec["pages"], "60-75")
        self.assertEqual(rec["authors"][0]["surname"], "Alekseev")
        self.assertEqual(rec["source"], "openalex")

    def test_whitelist_only_skips_scopus_duplicates(self):
        wl = openalex.work_to_record(self.WORK)
        wl["wl_level"] = 2
        dup = dict(wl, eid="wl-x", doi="10.1/dup", title="Dup")
        dup["wl_level"] = 2
        outside = dict(wl, eid="wl-y", doi="10.1/out", wl_level=None)
        kept = openalex.whitelist_only([wl, dup, outside], [{"doi": "10.1/DUP", "title": "other"}])
        self.assertEqual([r["eid"] for r in kept], [wl["eid"]])


if __name__ == "__main__":
    unittest.main()


class NotifierWhitelistTests(unittest.TestCase):
    def test_paper_message_marks_both_lists(self):
        import notifier

        rec = {"eid": "2-s2.0-1", "scopus_id": "1", "title": "T", "journal": "J", "year": "2025",
               "scimago_quartile": "Q1", "scimago_matched": True, "wl_level": 4, "wl_level_now": 4, "wl_title": "J"}
        text = notifier.paper_message(rec, "H")
        self.assertIn("Квартиль SCImago: Q1", text)
        self.assertIn("Белый список: уровень 4", text)
        self.assertIn("и в Scopus, и в Белом списке", text)
        rec.update(wl_level=None, wl_level_now=None, wl_title="")
        self.assertIn("журнала нет в списке", notifier.paper_message(rec, "H"))

    def test_sync_whitelist_only_when_version_changes(self):
        import notifier

        class Db:
            def __init__(self, has_version):
                self.has_version, self.inserted, self.deleted = has_version, [], []

            def count(self, table, filters):
                return 1 if self.has_version else 0

            def insert(self, table, rows, upsert_on=None):
                self.inserted += rows

            def delete(self, table, filters):
                self.deleted.append(filters)

        index = WhitelistIndex([Journal("A|Б", ("24099554", "1234567X"), {2023: 3, 2025: 4})], "2026-12-17")
        with unittest.mock.patch.object(whitelist, "get_index", return_value=index):
            same = Db(True)
            self.assertEqual(notifier.sync_whitelist(same), 0)
            self.assertEqual(same.inserted, [])
            fresh = Db(False)
            self.assertEqual(notifier.sync_whitelist(fresh), 1)
        row = fresh.inserted[0]
        self.assertEqual((row["key"], row["title"], row["level_now"], row["levels"]), ("24099554", "Б", 4, {"2023": 3, "2025": 4}))
        self.assertEqual(fresh.deleted, [{"version": "neq.2026-12-17"}])


class CrossrefTests(unittest.TestCase):
    def test_crossref_to_record_matches_openalex_key(self):
        from openalex import crossref_to_record, merge_by_doi, nonscopus_eid

        record = crossref_to_record({
            "DOI": "10.17223/ABC.1", "title": ["  A  paper "], "container-title": ["Вестник"],
            "ISSN": ["1998-6645"], "published-online": {"date-parts": [[2026, 3, 5]]},
            "author": [{"family": "Alekseev", "given": "Pavel", "ORCID": "https://orcid.org/0000-0003-3680-1785"}],
            "volume": "90", "page": "5-10",
        })
        self.assertEqual(record["eid"], nonscopus_eid("10.17223/abc.1"))
        self.assertEqual((record["title"], record["year"], record["cover_date"]), ("A paper", "2026", "2026-03-05"))
        self.assertEqual(record["issns"], ["19986645"])
        self.assertEqual(record["authors"][0]["orcid"], "0000-0003-3680-1785")
        merged = merge_by_doi([dict(record, source="openalex")], [record])
        self.assertEqual([r["source"] for r in merged], ["openalex"])


class OpenAlexAuthorsTests(unittest.TestCase):
    def test_latin_and_cyrillic_names_only(self):
        from scopus_client import parse_openalex_authors

        latin = {"authorships": [{"author": {"display_name": "Pavel V. Alekseev", "orcid": "https://orcid.org/0000-0003-3680-1785"}},
                                 {"author": {"display_name": "Анна Иванова"}}]}
        authors = parse_openalex_authors(latin)
        self.assertEqual([(a["surname"], a["given"]) for a in authors], [("Alekseev", "Pavel V."), ("Иванова", "Анна")])
        self.assertEqual(authors[0]["orcid"], "0000-0003-3680-1785")
        persian = {"authorships": [{"author": {"display_name": "مرضیه یحیی پور"}}, {"author": {"display_name": "Pavel Alekseev"}}]}
        self.assertEqual(parse_openalex_authors(persian), [])


class OpenAlexNamesakeTests(unittest.TestCase):
    ORCID = "0000-0003-3680-1785"

    def _work(self, doi, raw_orcid=None, affiliation="", inst="", name="Pavel V. Alekseev"):
        return {
            "id": f"https://openalex.org/W{abs(hash(doi))}", "doi": f"https://doi.org/{doi}", "title": doi,
            "publication_year": 2012, "type": "article",
            "primary_location": {"source": {"display_name": "J", "issn": ["1063-7788"]}},
            "authorships": [{
                "author": {"display_name": "P. Alekseev", "orcid": f"https://orcid.org/{self.ORCID}"},
                "raw_orcid": raw_orcid, "raw_author_name": name,
                "raw_affiliation_strings": [affiliation] if affiliation else [],
                "institutions": [{"display_name": inst}] if inst else [],
            }],
        }

    def test_namesake_works_are_dropped(self):
        from unittest.mock import patch

        import openalex

        works = [
            self._work("10.1134/namesake", inst="Kurchatov Institute"),
            self._work("10.17223/own/1", raw_orcid=self.ORCID),
            self._work("10.17223/own/2", affiliation="Gorno-Altaisk State University, Russia"),
            self._work("10.17223/own/3", inst="Some Other Place"),
            self._work("10.1155/orcid-record-namesake", inst="Kurchatov Institute", name="Pavel N. Alekseev"),
        ]
        with patch.object(openalex, "_get", return_value={"results": works, "meta": {}}):
            records = openalex.fetch_works_by_orcid(
                self.ORCID, trusted_dois={"10.17223/own/3", "10.1155/orcid-record-namesake"})
        self.assertEqual({r["doi"]: r["evidence"] for r in records},
                         {"10.17223/own/1": "raw_orcid", "10.17223/own/2": "affiliation", "10.17223/own/3": "orcid_record"})
