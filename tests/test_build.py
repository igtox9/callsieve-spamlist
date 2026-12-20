import datetime as dt
import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import build_spam_list as b


def rec(num, city, state="Texas", area="817", seq=1):
    return {"type": "dnc_complaint", "id": "x", "attributes": {
        "company-phone-number": num, "created-date": "2026-11-17 14:52:41",
        "violation-date": "2026-11-17 12:46:00", "consumer-city": city,
        "consumer-state": state, "consumer-area-code": area,
        "subject": "Other", "recorded-message-or-robocall": "Y", "seq": seq}}


def data_lines(counts):
    return [l for l in b.build_lines(counts, dt.date(2026, 11, 19), 20) if not l.startswith("#")]


class BuildTest(unittest.TestCase):
    def test_clean_number(self):
        self.assertEqual(b.clean_number("6014833411"), "6014833411")
        self.assertEqual(b.clean_number("1-601-483-3411"), "6014833411")
        self.assertEqual(b.clean_number(6014833411), "6014833411")
        self.assertIsNone(b.clean_number("12345"))
        self.assertIsNone(b.clean_number("0014833411"))   # bad area code
        self.assertIsNone(b.clean_number("6011833411"))   # bad exchange
        self.assertIsNone(b.clean_number("5555555555"))
        self.assertIsNone(b.clean_number("06/10/2026"))   # seen in real API data
        self.assertIsNone(b.clean_number(""))
        self.assertIsNone(b.clean_number(None))

    def test_distinct_reporters_and_floor(self):
        rows = b.rows_from_records([
            rec("6014833411", "Keller"), rec("6014833411", "Keller"),
            rec("6014833411", "Dallas"), rec("6014833411", "Austin"),
            rec("2282621203", "Keller"), rec("2282621203", "Dallas"),
        ])
        self.assertEqual(len(rows), 6)
        counts = b.count_reporters([rows])
        self.assertEqual(counts["6014833411"], 3)      # same city twice counts once
        self.assertEqual(data_lines(counts), ["6014833411,3"])  # 2 is under the floor

    def test_counts_add_across_days_and_sort(self):
        day1 = b.rows_from_records([rec("8176238484", c) for c in "abcd"])
        day2 = b.rows_from_records([rec("8176238484", c) for c in "cdef"]
                                   + [rec("4692832023", c) for c in "abc"])
        self.assertEqual(data_lines(b.count_reporters([day1, day2])),
                         ["8176238484,6", "4692832023,3"])

    def test_number_blocks_need_several_numbers_and_reporters(self):
        hot = [rec(f"84455512{i:02d}", f"city{i}") for i in range(8)]      # 8 numbers, 8 reporters
        one_reporter = [rec(f"84466612{i:02d}", "Keller") for i in range(8)]  # 8 numbers, 1 reporter
        one_number = [rec("8447771200", f"city{i}") for i in range(8)]     # 1 number, 8 reporters
        rows = b.rows_from_records(hot + one_reporter + one_number)
        counts = b.count_prefixes([rows])
        self.assertEqual(counts["844555"], (8, 8))
        self.assertEqual(counts["844666"], (8, 1))
        self.assertEqual(counts["844777"], (1, 8))
        self.assertEqual(b.hot_prefixes(counts), {"844555": 8})

    def test_blocks_are_written_after_numbers_in_format_2(self):
        lines = b.build_lines({"8447771200": 8, "6014833411": 2}, dt.date(2026, 11, 26), 3,
                              prefixes={"844555": 8, "212555": 12})
        self.assertIn("format 2", lines[0])
        self.assertIn("window_days=3", lines[2])
        self.assertIn("numbers=1 prefixes=2", lines[2])
        self.assertEqual(lines[3:], ["8447771200,8", "212555*,12", "844555*,8"])

    def test_window_is_the_newest_days_with_reports(self):
        files = [f"2026-11-{d}.tsv" for d in (18, 19, 20, 21, 22, 23, 24, 25)]
        non_empty = [f for f in files if f[8:10] not in ("21", "22")]  # a weekend
        self.assertEqual(b.window_files(files, non_empty),
                         ["2026-11-23.tsv", "2026-11-24.tsv", "2026-11-25.tsv"])
        self.assertEqual(b.window_files(files[:5], non_empty[:3]),
                         ["2026-11-18.tsv", "2026-11-19.tsv", "2026-11-20.tsv"])

    def test_junk_records_are_skipped(self):
        junk = [None, {}, {"attributes": None}, {"attributes": {"company-phone-number": "G"}},
                rec("not a number", "Keller")]
        self.assertEqual(b.rows_from_records(junk + [rec("6014833411", "Keller")]),
                         [("6014833411", "keller|texas|817")])
        self.assertEqual(b.rows_from_records(None), [])

    def test_missing_location_counts_each_report(self):
        rows = b.rows_from_records([rec("6014833411", "", "", "", seq=s) for s in (1, 2, 3)])
        self.assertEqual(b.count_reporters([rows])["6014833411"], 3)

    def test_cache_round_trip_and_prune(self):
        with tempfile.TemporaryDirectory() as d:
            day = dt.date(2026, 11, 17)
            rows = b.rows_from_records([rec("6014833411", "Kel\tler"), rec("6014833411", "Dallas")])
            b.write_day(d, day, rows)
            b.write_day(d, dt.date(2026, 10, 1), [])
            self.assertEqual(sorted(b.read_day(b.cache_path(d, day))), sorted(set(rows)))
            b.prune_cache(d, dt.date(2026, 10, 20))
            self.assertEqual(os.listdir(d), ["2026-11-17.tsv"])

    def test_partial_day_is_resumed_and_finished(self):
        day = dt.date(2026, 11, 17)
        pages = {0: [rec(f"601483{3000 + i}", f"c{i}") for i in range(50)],
                 50: [rec(f"601484{3000 + i}", f"c{i}") for i in range(50)],
                 100: [rec("6014853000", "last")]}

        class FakeApi(b.Api):
            def __init__(self, budget):
                super().__init__("k")
                self.budget = budget
            def page(self, d, offset):
                if self.budget <= 0:
                    raise b.OutOfBudget()
                self.budget -= 1
                return pages[offset]

        with tempfile.TemporaryDirectory() as d:
            progress = {"rows": [], "offset": 0}
            with self.assertRaises(b.OutOfBudget):
                FakeApi(2).day(day, progress)
            self.assertEqual(progress["offset"], 100)
            b.write_part(d, day, progress["rows"], progress["offset"])

            rows, offset = b.read_part(d, day)
            self.assertEqual((len(rows), offset), (100, 100))
            progress = {"rows": rows, "offset": offset}
            self.assertEqual(FakeApi(5).day(day, progress), 101)
            self.assertEqual(len(progress["rows"]), 101)
            # A damaged part file is ignored, never trusted.
            open(b.part_path(d, day), "w").write("#offset=37\n")
            self.assertEqual(b.read_part(d, day), ([], 0))
            self.assertEqual(b.read_part(d, dt.date(2026, 1, 1)), ([], 0))

    def test_no_key_exits_cleanly(self):
        old = os.environ.pop("FTC_API_KEY", None)
        try:
            self.assertEqual(b.main("unused.txt", "unused"), 2)
            self.assertFalse(os.path.exists("unused.txt"))
        finally:
            if old is not None:
                os.environ["FTC_API_KEY"] = old


if __name__ == "__main__":
    unittest.main()

class HistoryTest(unittest.TestCase):
    def test_boundaries_and_distinct_people(self):
        today = dt.date(2026, 12, 20)
        rows = [(today - dt.timedelta(days=d), [("2125550101", who)])
                for d, who in [(0,"x"), (7,"a"), (8,"a"), (14,"b"), (15,"c"), (30,"d"), (31,"e")]]
        self.assertEqual(b.risk_lines(rows, today), [
            "# history through=2026-12-13 days=5 lookback=30", "# risk 2125550101,4,8"])

    def test_pairs_only_in_extension(self):
        today = dt.date(2026, 12, 20)
        rows = [("2125550100", "a"), ("2125550100", "b"), ("2125550101", "a")]
        extra = b.risk_lines([(today - dt.timedelta(days=2), rows)], today)
        self.assertEqual(extra[1:], ["# risk 2125550100,2,8"])
        self.assertTrue(all(line.startswith("#") for line in extra))
        self.assertEqual(data_lines(b.count_reporters([rows])), [])
