import unittest
from datetime import date
from unittest.mock import patch

import notifier


def rec(eid, title="Some paper title", doi="", affiliation="", **extra):
    base = {
        "eid": eid,
        "title": title,
        "doi": doi,
        "journal": "Journal",
        "year": "2026",
        "cover_date": "2026-03-01",
        "authors": [{"surname": "Alekseev", "initials": "P."}],
        "affiliation": affiliation,
        "scopus_id": eid.split(".")[-1],
    }
    base.update(extra)
    return base


class QueryTests(unittest.TestCase):
    def test_mine_query_uses_author_id_and_orcid(self):
        query = notifier.mine_query("58102647800", "https://orcid.org/0000-0003-3680-1785")
        self.assertEqual(query, 'AU-ID(58102647800) OR ORCID("0000-0003-3680-1785")')

    def test_gasu_query_covers_previous_year_and_in_press(self):
        query = notifier.gasu_query(date(2026, 12, 15), 1)
        self.assertIn("PUBYEAR > 2024", query)
        self.assertIn("PUBYEAR < 2028", query)
        self.assertIn("AFFILORG(", query)

    def test_doi_normalization(self):
        self.assertEqual(notifier.normalize_doi("https://doi.org/10.1234/ABC."), "10.1234/abc")
        self.assertEqual(notifier.extract_doi("see doi:10.5555/xyz-1 please"), "10.5555/xyz-1")
        self.assertEqual(notifier.extract_doi("no doi here"), "")

    def test_watch_queries(self):
        self.assertEqual(notifier.watch_item_query({"doi": "10.1/x"}), 'DOI("10.1/x")')
        self.assertEqual(
            notifier.watch_item_query({"title": 'Flora of "Altai" mountains'}),
            'TITLE("Flora of Altai mountains")',
        )
        self.assertEqual(notifier.watch_item_query({"title": "short"}), "")


class WatchMatchTests(unittest.TestCase):
    def test_doi_match_is_exact(self):
        item = {"doi": "10.1/ABC"}
        self.assertTrue(notifier.watch_item_matches(item, rec("e1", doi="10.1/abc")))
        self.assertFalse(notifier.watch_item_matches(item, rec("e1", doi="10.1/abcd")))

    def test_title_match_ignores_case_and_punctuation(self):
        item = {"title": "Ethnic identity of the Altai people: a survey"}
        self.assertTrue(notifier.watch_item_matches(item, rec("e1", title="Ethnic Identity of the Altai People — A Survey")))
        self.assertFalse(notifier.watch_item_matches(item, rec("e1", title="Ethnic identity")))

    def test_search_watchlist_prefers_known_records(self):
        item = {"id": 1, "doi": "10.1/abc"}
        known = [rec("e1", doi="10.1/abc")]
        with patch.object(notifier, "fetch_scopus_data") as fetch:
            matches = notifier.search_watchlist([item], known, "key")
        fetch.assert_not_called()
        self.assertEqual(matches[0][1]["eid"], "e1")

    def test_search_watchlist_queries_scopus_for_unknown(self):
        item = {"id": 2, "doi": "10.1/zzz"}
        with patch.object(notifier, "fetch_scopus_data", return_value=[rec("e9", doi="10.1/zzz")]) as fetch:
            matches = notifier.search_watchlist([item], [], "key")
        fetch.assert_called_once_with('DOI("10.1/zzz")', "key", 10)
        self.assertEqual(matches[0][1]["eid"], "e9")


class PlanTests(unittest.TestCase):
    NOW = "2026-12-15T02:17:00+00:00"

    def test_bootstrap_stores_everything_without_notifications(self):
        plan = notifier.plan_changes([rec("m1")], [rec("g1")], {}, bootstrap=True, now_iso=self.NOW)
        self.assertEqual({row["eid"] for row in plan.new_rows}, {"m1", "g1"})
        self.assertFalse(plan.notify_mine or plan.notify_gasu)
        self.assertNotIn("first_seen_at", plan.new_rows[0])

    def test_new_papers_are_split_into_mine_and_gasu(self):
        plan = notifier.plan_changes(
            [rec("m1"), rec("old")],
            [rec("m1"), rec("g1")],
            {"old": {"eid": "old", "is_mine": True, "is_gasu": False}},
            bootstrap=False,
            now_iso=self.NOW,
        )
        self.assertEqual([r["eid"] for r in plan.notify_mine], ["m1"])
        self.assertEqual([r["eid"] for r in plan.notify_gasu], ["g1"])
        new = {row["eid"]: row for row in plan.new_rows}
        self.assertTrue(new["m1"]["is_mine"])
        self.assertTrue(new["m1"]["is_gasu"])
        self.assertEqual(new["m1"]["first_seen_at"], self.NOW)
        self.assertEqual([row["eid"] for row in plan.update_rows], ["old"])

    def test_existing_mine_flag_survives_gasu_only_fetch(self):
        plan = notifier.plan_changes(
            [], [rec("p1")], {"p1": {"is_mine": True, "is_gasu": True}}, bootstrap=False, now_iso=self.NOW
        )
        self.assertTrue(plan.update_rows[0]["is_mine"])
        self.assertFalse(plan.notify_mine or plan.notify_gasu)

    def test_gasu_paper_later_found_in_my_profile_is_announced(self):
        plan = notifier.plan_changes(
            [rec("p1")], [], {"p1": {"is_mine": False, "is_gasu": True}}, bootstrap=False, now_iso=self.NOW
        )
        self.assertEqual([r["eid"] for r in plan.notify_mine], ["p1"])

    def test_row_cleans_values(self):
        row = notifier.record_to_row(
            rec("e1", cover_date="2026", scimago_quartile="Нет", scimago_sjr="", cited_by_count=None),
            is_mine=True,
            is_gasu=False,
        )
        self.assertIsNone(row["cover_date"])
        self.assertIsNone(row["quartile"])
        self.assertIsNone(row["sjr"])
        self.assertEqual(row["year"], 2026)
        self.assertEqual(row["authors"], "Alekseev P.")


class MessageTests(unittest.TestCase):
    def test_paper_message_escapes_html(self):
        text = notifier.paper_message(
            rec("2-s2.0-1", title="A <b> & C", doi="10.1/x", scimago_quartile="Q2", scimago_year=2024, scimago_matched=True),
            "Header",
        )
        self.assertIn("A &lt;b&gt; &amp; C", text)
        self.assertIn("Квартиль SCImago: Q2", text)
        self.assertIn('href="https://doi.org/10.1/x"', text)

    def test_bonus_keyboard_follows_status(self):
        labels = lambda status: [b["text"] for b in notifier.bonus_keyboard("e", status)["inline_keyboard"][0]]
        self.assertEqual(len(labels("none")), 2)
        self.assertEqual(len(labels("submitted")), 2)
        self.assertEqual(len(labels("paid")), 1)
        data = notifier.bonus_keyboard("2-s2.0-85212345678")["inline_keyboard"][0][0]["callback_data"]
        self.assertLessEqual(len(data.encode()), 64)

    def test_digest_is_limited(self):
        records = [rec(f"e{i}", title=f"Paper {i}") for i in range(40)]
        text = notifier.gasu_digest(records)
        self.assertIn("Новые статьи ГАГУ в Scopus: 40", text)
        self.assertIn("…и ещё 15", text)
        self.assertLessEqual(len(text), notifier.MAX_TELEGRAM_TEXT)


class SupabaseClientTests(unittest.TestCase):
    def test_new_secret_keys_are_sent_only_as_apikey(self):
        self.assertNotIn("Authorization", notifier.Supabase("https://x.supabase.co", "sb_secret_abc").headers)
        self.assertIn("Authorization", notifier.Supabase("https://x.supabase.co", "eyJabc").headers)


if __name__ == "__main__":
    unittest.main()


class FakeDb:
    def __init__(self):
        self.tables = {"scopus_papers": {}, "scopus_watchlist": [], "scopus_runs": []}

    def select(self, table, params):
        if table == "scopus_runs":
            runs = [r for r in self.tables["scopus_runs"] if r.get("ok")]
            if "openalex" in params:
                runs = [r for r in runs if r.get("openalex")]
            return runs[:1]
        if table == "scopus_watchlist":
            return [w for w in self.tables["scopus_watchlist"] if not w.get("matched_at")]
        if table == "scopus_papers":
            rows = list(self.tables["scopus_papers"].values())
            if params.get("source") == "neq.scopus":
                rows = [r for r in rows if r.get("source", "scopus") != "scopus"]
            if params.get("is_mine") == "eq.true":
                rows = [r for r in rows if r.get("is_mine")]
            return [dict(r) for r in rows]
        raise AssertionError(table)

    def delete(self, table, filters):
        eid = filters["eid"].removeprefix("eq.")
        self.tables[table].pop(eid, None)

    def insert(self, table, rows, *, upsert_on=None, returning=False):
        if table == "scopus_runs":
            row = {"id": len(self.tables["scopus_runs"]) + 1, **rows[0]}
            self.tables["scopus_runs"].append(row)
            return [row]
        if table == "scopus_watchlist":
            for row in rows:
                self.tables[table].append({"id": 100 + len(self.tables[table]), **row})
            return []
        for row in rows:
            if upsert_on is None:
                assert row["eid"] not in self.tables["scopus_papers"], row["eid"]
            self.tables[table].setdefault(row["eid"], {}).update(row)
        return []

    def update(self, table, filters, values):
        if "eid" in filters:
            self.tables[table][filters["eid"].removeprefix("eq.")].update(values)
            return
        ident = int(filters["id"].removeprefix("eq."))
        items = self.tables[table]
        next(item for item in items if item["id"] == ident).update(values)

    def existing_papers(self, eids):
        return {e: self.tables["scopus_papers"][e] for e in eids if e in self.tables["scopus_papers"]}


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def send(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))


class RunTests(unittest.TestCase):
    def setUp(self):
        self.db, self.tg = FakeDb(), FakeTelegram()
        self.cfg = notifier.Config("k", "https://x.supabase.co", "sb_secret_x", "t", "1", "58102647800", "")
        self.scopus = {"mine": [rec("m1")], "gasu": [rec("g1")]}

    def _fetch(self, query, key, limit):
        if query.startswith("AU-ID"):
            return list(self.scopus["mine"])
        if query.startswith("DOI"):
            return list(self.scopus.get("doi", []))
        return list(self.scopus["gasu"])

    def _run(self):
        with patch.object(notifier, "Supabase", return_value=self.db), patch.object(
            notifier, "Telegram", return_value=self.tg
        ), patch.object(notifier, "fetch_scopus_data", side_effect=self._fetch), patch.object(
            notifier, "attach_quartiles"
        ), patch.object(notifier, "sync_whitelist"), patch.object(
            notifier, "fetch_whitelist_mine", side_effect=lambda cfg, recs, span=None: (list(self.scopus.get("wl", [])), True)
        ):
            return notifier.run(self.cfg, today=date(2026, 12, 15))

    def test_first_run_then_new_papers_then_watchlist(self):
        self._run()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("подключён", self.tg.sent[0][0])
        self.assertIsNone(self.db.tables["scopus_papers"]["m1"].get("first_seen_at"))

        self.tg.sent.clear()
        self.scopus["mine"].append(rec("m2", title="Fresh paper"))
        self.scopus["gasu"].append(rec("g2", title="Colleague paper"))
        summary = self._run()
        self.assertEqual((summary["new_mine"], summary["new_gasu"]), (1, 1))
        texts = [t for t, _ in self.tg.sent]
        self.assertTrue(any("Новая ваша статья" in t and "Fresh paper" in t for t in texts))
        self.assertTrue(any("Новые статьи ГАГУ" in t and "Colleague paper" in t for t in texts))
        self.assertIsNotNone(self.db.tables["scopus_papers"]["m2"]["first_seen_at"])

        self.tg.sent.clear()
        self.db.tables["scopus_watchlist"].append(
            {"id": 7, "query": "10.9/new", "doi": "10.9/new", "title": None, "added_at": "2026-10-01T00:00:00+00:00"}
        )
        self.scopus["doi"] = [rec("w1", title="Submitted paper", doi="10.9/new")]
        summary = self._run()
        self.assertEqual(summary["watch_matched"], 1)
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("Проиндексирована", self.tg.sent[0][0])
        self.assertIn("Ждали 75 дн.", self.tg.sent[0][0])
        self.assertTrue(self.db.tables["scopus_papers"]["w1"]["is_mine"])
        self.assertEqual(self.db.tables["scopus_watchlist"][0]["matched_eid"], "w1")

        self.tg.sent.clear()
        self._run()
        self.assertEqual(self.tg.sent, [])


    def test_profile_wait_reports_when_scopus_links_paper(self):
        self._run()
        # Статья уже в Scopus (как статья ГАГУ), но к профилю не привязана.
        self.scopus["gasu"] = [rec("g1", doi="10.22059/jor.1")]
        self.db.tables["scopus_watchlist"].append({
            "id": 8, "query": "10.22059/jor.1", "doi": "10.22059/jor.1", "title": None,
            "kind": "profile", "added_at": "2026-12-01T00:00:00+00:00",
        })
        self.tg.sent.clear()
        self._run()
        self.assertEqual(self.tg.sent, [])
        self.assertFalse(self.db.tables["scopus_papers"]["g1"]["is_mine"])

        self.scopus["mine"].append(rec("g1", doi="10.22059/jor.1"))
        summary = self._run()
        self.assertEqual(summary["watch_matched"], 1)
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("привязал статью к вашему профилю", self.tg.sent[0][0])
        self.assertIn("Ждали 14 дн.", self.tg.sent[0][0])
        self.assertTrue(self.db.tables["scopus_papers"]["g1"]["is_mine"])

    def test_indexed_but_unlinked_paper_gets_profile_wait(self):
        self._run()
        self.db.tables["scopus_watchlist"].append(
            {"id": 7, "query": "10.9/new", "doi": "10.9/new", "title": None, "added_at": "2026-12-01T00:00:00+00:00"}
        )
        self.scopus["doi"] = [rec("w1", title="Submitted paper", doi="10.9/new")]
        self.tg.sent.clear()
        self._run()
        self.assertIn("пока не привязана", self.tg.sent[0][0])
        waiting = [w for w in self.db.tables["scopus_watchlist"] if not w.get("matched_at")]
        self.assertEqual([(w["kind"], w["doi"]) for w in waiting], [("profile", "10.9/new")])


    def test_whitelist_paper_outside_scopus_then_indexed(self):
        self._run()
        self.tg.sent.clear()
        self.scopus["wl"] = [rec("wl-abc", title="Russian paper", doi="10.5/x", source="openalex",
                                 wl_level=2, wl_level_now=2, wl_title="ЖУРНАЛ")]
        summary = self._run()
        self.assertEqual(summary["new_whitelist"], 1)
        self.assertIn("журнале Белого списка", self.tg.sent[0][0])
        self.assertIn("Белый список: уровень 2", self.tg.sent[0][0])
        self.assertNotIn(">Scopus<", self.tg.sent[0][0])
        row = self.db.tables["scopus_papers"]["wl-abc"]
        self.assertEqual((row["source"], row["wl_level"], row["is_mine"]), ("openalex", 2, True))

        # Через месяц статью проиндексировал Scopus: дубль уходит, статус премии переносится.
        row["bonus_status"] = "paid"
        self.scopus["wl"] = []
        self.scopus["mine"].append(rec("m9", title="Russian paper", doi="10.5/X"))
        self.tg.sent.clear()
        self._run()
        self.assertNotIn("wl-abc", self.db.tables["scopus_papers"])
        self.assertEqual(self.db.tables["scopus_papers"]["m9"]["bonus_status"], "paid")
        self.assertTrue(any("Новая ваша статья в Scopus" in t for t, _ in self.tg.sent))

    def test_whitelist_intro_once_without_spam(self):
        self.scopus["wl"] = []
        self._run()  # первый запуск: OpenAlex «ответил», это общий bootstrap
        self.db.tables["scopus_runs"][0]["openalex"] = False  # как будто Белого списка ещё не было
        self.scopus["wl"] = [rec("wl-old", title="Old paper", doi="10.5/old", source="openalex", wl_level=3)]
        self.tg.sent.clear()
        self._run()
        texts = [t for t, _ in self.tg.sent]
        self.assertEqual(len(texts), 1)
        self.assertIn("Подключён Белый список", texts[0])
        self.assertIn("вне Scopus в журналах Белого списка: 1", texts[0])
        self.tg.sent.clear()
        self._run()
        self.assertEqual(self.tg.sent, [])


class ScopusClientTests(unittest.TestCase):
    def test_eid_is_built_from_scopus_id_when_missing(self):
        import scopus_client

        self.assertEqual(scopus_client.eid_from_entry({"dc:identifier": "SCOPUS_ID:85212345678"}), "2-s2.0-85212345678")
        self.assertEqual(scopus_client.eid_from_entry({"eid": "2-s2.0-1", "dc:identifier": "SCOPUS_ID:9"}), "2-s2.0-1")
        self.assertEqual(scopus_client.eid_from_entry({}), "")

    def test_fetch_keeps_eid_in_restricted_field_mode(self):
        import scopus_client

        class Resp:
            def __init__(self, code, payload=None):
                self.status_code, self._payload, self.text = code, payload, ""

            def json(self):
                return self._payload

        page = {"search-results": {"opensearch:totalResults": "1", "entry": [
            {"dc:identifier": "SCOPUS_ID:85000000001", "dc:title": "T", "prism:coverDate": "2026-01-01"}
        ]}}
        calls = []

        def fake_get(headers, params):
            calls.append(dict(params))
            return Resp(403) if params.get("view") == "COMPLETE" else Resp(200, page)

        with patch.object(scopus_client, "scopus_get", side_effect=fake_get):
            records = scopus_client.fetch_scopus_data("AU-ID(1)", "key", None)
        self.assertEqual(records[0]["eid"], "2-s2.0-85000000001")
        self.assertIn("eid", calls[-1]["field"])


class ReportTests(RunTests):
    def test_manual_check_reports_even_without_news(self):
        self._run()  # bootstrap
        self.tg.sent.clear()
        self.cfg.report_always = True
        self._run()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("новых статей нет", self.tg.sent[0][0])
        self.assertIn("Ваших статей в Scopus: 1", self.tg.sent[0][0])

    def test_daily_check_stays_silent_without_news(self):
        self._run()
        self.tg.sent.clear()
        self._run()
        self.assertEqual(self.tg.sent, [])


class PeriodTests(unittest.TestCase):
    TODAY = date(2026, 12, 15)

    def test_parse_period(self):
        self.assertIsNone(notifier.parse_period("", self.TODAY))
        self.assertEqual(notifier.parse_period("2025", self.TODAY), (2025, 2025))
        self.assertEqual(notifier.parse_period("2026 – 2021", self.TODAY), (2021, 2026))
        for bad in ("abc", "1980", "2025-2030"):
            with self.assertRaises(ValueError):
                notifier.parse_period(bad, self.TODAY)

    def test_with_period_and_labels(self):
        self.assertEqual(
            notifier.with_period("AU-ID(1) OR ORCID(x)", (2021, 2026)),
            "(AU-ID(1) OR ORCID(x)) AND PUBYEAR > 2020 AND PUBYEAR < 2027",
        )
        self.assertEqual(notifier.period_label((2025, 2025)), "за 2025 год")
        self.assertEqual(notifier.period_suffix(None), "vse_gody")


class CitationTests(unittest.TestCase):
    NOW = "2026-12-15T02:17:00+00:00"

    def test_growth_of_my_citations_is_reported(self):
        plan = notifier.plan_changes(
            [rec("m1", cited_by_count=5), rec("m2", cited_by_count=2)],
            [rec("g1", cited_by_count=9)],
            {
                "m1": {"is_mine": True, "cited_by": 3},
                "m2": {"is_mine": True, "cited_by": 2},
                "g1": {"is_mine": False, "is_gasu": True, "cited_by": 1},
            },
            bootstrap=False,
            now_iso=self.NOW,
        )
        self.assertEqual([(r["eid"], old, new) for r, old, new in plan.citations], [("m1", 3, 5)])
        text = notifier.citations_message(plan.citations)
        self.assertIn("+2", text)
        self.assertIn("3 → <b>5</b>", text)

    def test_first_known_count_is_not_news(self):
        plan = notifier.plan_changes(
            [rec("m1", cited_by_count=5)], [], {"m1": {"is_mine": True, "cited_by": None}}, bootstrap=False, now_iso=self.NOW
        )
        self.assertEqual(plan.citations, [])


class FakeTelegramDocs(FakeTelegram):
    def __init__(self):
        super().__init__()
        self.docs = []

    def send_document(self, filename, data, caption=""):
        self.docs.append((filename, data, caption))


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.tg = FakeTelegramDocs()
        self.cfg = notifier.Config("k", "https://x.supabase.co", "sb_secret_x", "t", "1", "58102647800", "")
        self.queries = []

    def _fetch(self, query, key, limit):
        self.queries.append(query)
        return [
            rec("2-s2.0-2", title="Second", affiliation="Gorno-Altaisk State University",
                authors=[{"surname": "Alekseev", "given": "Pavel"}, {"surname": "Ivanova", "given": "Anna"}],
                volume="5", issue="2", pages="10-20", doi="10.1/b", cited_by_count=3),
            rec("2-s2.0-1", title="First", year="2025", cover_date="2025-05-01", doi="10.1/a",
                affiliation="Gorno-Altaisk State University", volume="", issue="", pages=""),
        ]

    def _patches(self):
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(patch.object(notifier, "Telegram", return_value=self.tg))
        stack.enter_context(patch.object(notifier, "fetch_scopus_data", side_effect=self._fetch))
        stack.enter_context(patch.object(notifier, "prepare_records"))
        db = stack.enter_context(patch.object(notifier, "Supabase"))
        db.return_value.existing_papers.return_value = {"2-s2.0-2": {"eid": "2-s2.0-2", "bonus_status": "paid"}}
        return stack

    def test_list_sends_gost_apa_and_excel(self):
        self.cfg.task_args = "2025-2026"
        with self._patches():
            count = notifier.run_list(self.cfg, today=date(2026, 12, 15))
        self.assertEqual(count, 2)
        self.assertIn("PUBYEAR > 2024 AND PUBYEAR < 2027", self.queries[0])
        names = [name for name, _, _ in self.tg.docs]
        self.assertEqual(names, ["spisok_GOST_2025-2026.docx", "spisok_APA_2025-2026.docx", "spisok_Scopus_2025-2026.xlsx"])

        from io import BytesIO

        import pandas as pd
        from docx import Document

        gost = "\n".join(p.text for p in Document(BytesIO(self.tg.docs[0][1])).paragraphs)
        self.assertIn("Alekseev P., Ivanova A. Second // Journal. 2026. Т. 5. № 2. С. 10-20.", gost)
        sheet = pd.read_excel(BytesIO(self.tg.docs[2][1]), sheet_name="Scopus")
        self.assertIn("💰 премия получена", list(sheet["Премия"]))

    def test_list_rejects_bad_period(self):
        self.cfg.task_args = "когда-нибудь"
        with self._patches():
            notifier.run_list(self.cfg, today=date(2026, 12, 15))
        self.assertIn("Не понял период", self.tg.sent[0][0])
        self.assertEqual(self.tg.docs, [])

    def test_gasu_sends_summary_and_excel(self):
        with self._patches():
            count = notifier.run_gasu(self.cfg, today=date(2026, 12, 15))
        self.assertEqual(count, 2)
        self.assertIn("PUBYEAR > 2025 AND PUBYEAR < 2027", self.queries[0])
        summary = self.tg.sent[0][0]
        self.assertIn("Статьи ГАГУ в Scopus за 2026 год: 2", summary)
        self.assertIn("Самые активные авторы", summary)
        self.assertEqual(self.tg.docs[0][0], "GAGU_Scopus_2026.xlsx")


class AuthorTaskTests(TaskTests):
    def _author_fetch(self, query, key, limit):
        self.queries.append(query)
        ivanova = {"surname": "Ivanova", "given": "Anna", "authid": "57000000001", "orcid": "0000-0002-1825-0097"}
        petrov = {"surname": "Petrov", "given": "Ivan", "authid": "57000000002"}
        return [
            rec("2-s2.0-5", title="Paper five", authors=[ivanova, petrov], cited_by_count=10, doi="10.1/e", volume="1", issue="", pages=""),
            rec("2-s2.0-4", title="Paper four", year="2024", cover_date="2024-01-01",
                authors=[ivanova], cited_by_count=2, doi="10.1/d", volume="", issue="", pages=""),
        ]

    def test_parse_author_args(self):
        self.assertEqual(notifier.parse_author_args("https://orcid.org/0000-0002-1825-009x 2021-2026"),
                         ("0000-0002-1825-009X", "", "2021-2026"))
        self.assertEqual(notifier.parse_author_args("57000000001 2025"), ("", "57000000001", "2025"))
        with self.assertRaises(ValueError):
            notifier.parse_author_args("Ivanova")

    def test_author_by_orcid_finds_author_id_and_sends_files(self):
        self.cfg.task_args = "0000-0002-1825-0097"
        with self._patches(), patch.object(notifier, "fetch_scopus_data", side_effect=self._author_fetch), \
                patch.object(notifier, "fetch_author_profile", return_value={}):
            count = notifier.run_author(self.cfg, today=date(2026, 12, 15))
        self.assertEqual(count, 2)
        self.assertEqual(self.queries[0], 'ORCID("0000-0002-1825-0097")')
        self.assertEqual(self.queries[1], 'AU-ID(57000000001) OR ORCID("0000-0002-1825-0097")')
        summary = self.tg.sent[0][0]
        self.assertIn("Ivanova, Anna", summary)
        self.assertIn("Цитирований: 12", summary)
        self.assertIn("h-индекс по этим статьям: 2", summary)
        self.assertIn("Petrov I. (1)", summary)
        self.assertNotIn("Не указано", summary)
        self.assertNotIn("Ivanova, Anna (", summary)
        names = [name for name, _, _ in self.tg.docs]
        self.assertEqual(names, ["Ivanova_GOST_vse_gody.docx", "Ivanova_Scopus_vse_gody.xlsx"])

    def test_author_bad_args(self):
        self.cfg.task_args = "Ivanova"
        with self._patches():
            self.assertEqual(notifier.run_author(self.cfg, today=date(2026, 12, 15)), 0)
        self.assertIn("ORCID", self.tg.sent[0][0])


class SupabaseRetryTests(unittest.TestCase):
    def test_retries_cloudflare_html_then_succeeds(self):
        class Resp:
            def __init__(self, code, text=""):
                self.status_code, self.text, self.headers = code, text, {}

        calls = iter([Resp(409, "<!doctype html>DNS resolution error"), Resp(201)])
        with patch.object(notifier.time, "sleep"):
            response = notifier.Supabase._retry(lambda: next(calls))
        self.assertEqual(response.status_code, 201)

    def test_real_conflict_is_not_retried(self):
        class Resp:
            status_code, text, headers = 409, '{"code":"23505"}', {}

        seen = []
        response = notifier.Supabase._retry(lambda: seen.append(1) or Resp())
        self.assertEqual((response.status_code, len(seen)), (409, 1))
