"""page_location() of all-ats-scrape/jobs_report.py: the place a job page names (the dataset has none for some ATSs).

jobs_report.py is a script (it parses arguments and scrapes on import), so only this function is taken out of it.
"""
import ast
import html
import json
import re
import unittest
from pathlib import Path

SRC = (Path(__file__).resolve().parent.parent / "all-ats-scrape" / "jobs_report.py").read_text(encoding="utf-8")
NS = {"re": re, "json": json, "htmllib": html}
exec(ast.get_source_segment(SRC, next(n for n in ast.parse(SRC).body
                                      if isinstance(n, ast.FunctionDef) and n.name == "page_location")), NS)
page_location = NS["page_location"]


class PageLocation(unittest.TestCase):
    def test_schema_org_itemprop_markup_of_a_successfactors_page(self):  # HSBC
        body = ('<meta itemprop="addressLocality" content="Guangzhou"><meta itemprop="addressRegion" content="GD">'
                '<meta itemprop="postalCode" content="510620"><meta itemprop="addressCountry" content="CN">')
        self.assertEqual(page_location(body), ("Guangzhou, GD, CN", "CN"))

    def test_labelled_city_and_state_have_no_country(self):  # Wipro
        body = ('<span class="l">City: </span> <span class="v">Gurugram </span>'
                '<span class="l">State/Province: </span> <span class="v">Haryana </span>')
        self.assertEqual(page_location(body), ("Gurugram, Haryana", ""))

    def test_json_ld_job_location(self):  # Phenom
        ld = {"@type": "JobPosting", "jobLocation": [
            {"@type": "Place", "address": {"addressLocality": "Bengaluru", "addressRegion": "Karnātaka",
                                           "addressCountry": "India"}}]}
        body = f'<script type="application/ld+json">{json.dumps(ld)}</script>'
        self.assertEqual(page_location(body), ("Bengaluru, Karnātaka, India", "India"))

    def test_empty_json_ld_address_and_no_markup_name_no_place(self):
        body = '<script type="application/ld+json">{"jobLocation":[{"@type":"Place","address":{}}]}</script>'
        self.assertEqual(page_location(body), ("", ""))
        self.assertEqual(page_location("<html>no place here</html>"), ("", ""))


if __name__ == "__main__":
    unittest.main()
