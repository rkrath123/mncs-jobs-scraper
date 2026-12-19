"""Tests of sync_workday_csv.py. Run: python3 -m unittest discover -s tests"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sync_workday_csv as s  # noqa: E402


def rows(*items):
    return [{"name": n, "slug": "", "url": u} for n, u in items]


class MergeTest(unittest.TestCase):
    def test_upstream_names_win_and_new_sites_go_to_the_end(self):
        local = rows(("Abb", "https://abb.wd3.myworkdayjobs.com/ext"), ("Ours", "https://ours.wd1.myworkdayjobs.com/c"))
        up = rows(("New Co", "https://new.wd5.myworkdayjobs.com/n"), ("ABB", "https://abb.wd3.myworkdayjobs.com/ext/"))
        merged, added, renamed, replaced = s.merge(local, up)
        self.assertEqual([r["name"] for r in merged], ["ABB", "Ours", "New Co"])   # our order kept, new at the end
        self.assertEqual(renamed, [("Abb", "ABB")])
        self.assertEqual([r["name"] for r in added], ["New Co"])
        self.assertEqual(replaced, [])

    def test_a_board_that_upstream_moved_to_another_host_is_replaced(self):
        local = rows(("Grpr", "https://grpr.wd116.myworkdayjobs.com/palace_jobs"),
                     ("Bayer", "https://bayer.wd103.myworkdayjobs.com/Bayer_External_Career_Site"))
        up = rows(("Parques Reunidos", "https://grpr.wd3.myworkdayjobs.com/palace_jobs"))
        merged, added, _renamed, replaced = s.merge(local, up)
        self.assertEqual([r["url"] for r in merged],
                         ["https://bayer.wd103.myworkdayjobs.com/Bayer_External_Career_Site",   # only ours: kept
                          "https://grpr.wd3.myworkdayjobs.com/palace_jobs"])
        self.assertEqual(len(replaced), 1)
        self.assertEqual(len(added), 1)

    def test_a_second_run_changes_nothing(self):
        local = rows(("A", "https://a.wd1.myworkdayjobs.com/x"))
        up = rows(("A2", "https://a.wd1.myworkdayjobs.com/x"), ("B", "https://b.wd1.myworkdayjobs.com/y"))
        merged, *_ = s.merge(local, up)
        again, added, renamed, replaced = s.merge(merged, up)
        self.assertEqual(again, merged)
        self.assertEqual((added, renamed, replaced), ([], [], []))


class MainTest(unittest.TestCase):
    def run_main(self, d, upstream_text, **kw):
        argv = ["prog", "--csv", str(Path(d) / "workday.csv"), "--upstream", str(Path(d) / "up.csv")]
        (Path(d) / "up.csv").write_text(upstream_text, encoding="utf-8")
        with mock.patch.object(sys, "argv", argv), mock.patch.object(s, "MIN_UPSTREAM_ROWS", kw.get("min_rows", 1)):
            return s.main()

    def test_writes_the_merged_file_and_keeps_it_when_upstream_is_too_small(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "workday.csv"
            p.write_text("name,slug,url\nA,a/x,https://a.wd1.myworkdayjobs.com/x\n", encoding="utf-8")
            self.run_main(d, "name,slug,url\nB,b/y,https://b.wd1.myworkdayjobs.com/y\n")
            self.assertIn("B,b/y", p.read_text(encoding="utf-8"))
            before = p.read_text(encoding="utf-8")
            self.run_main(d, "name,slug,url\nC,c/z,https://c.wd1.myworkdayjobs.com/z\n", min_rows=100)   # broken download
            self.assertEqual(p.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
