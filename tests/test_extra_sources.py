import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from lxml import html

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline"))
import extra_sources as sources


class ExtraSourcesTest(unittest.TestCase):
    def test_weights_use_first_upload_even_if_repo_created_before_window(self):
        model = dict(id="org/model", createdAt="2026-11-29", lastModified="2026-12-08",
                     siblings=[{"rfilename": "model.safetensors"}])
        commits = [dict(id="edit", date="2026-12-08"), dict(id="upload", date="2026-12-07"),
                   dict(id="init", date="2026-11-29")]
        responses = [Mock(json=lambda: [model]), Mock(links={}, json=lambda: commits),
                     Mock(json=lambda: [{"path": "README.md"}]),
                     Mock(json=lambda: [{"path": "model.safetensors"}])]
        with patch.object(sources, "_get", side_effect=responses):
            rows = list(sources._models("org", sources._date("2026-12-01")))
        self.assertEqual(rows[0][-1], sources._date("2026-12-07"))

    def test_model_intro_skips_metadata_and_preserves_technical_details(self):
        text = "---\ntags: " + "x" * 80 + "\n---\n![badge](url)\n"
        text += "A new multimodal model with [open weights](url) and a million token context window."
        with patch.object(sources, "_get", return_value=Mock(content=text.encode())):
            intro = sources.model_intro("https://huggingface.co/org/model")
        self.assertTrue(intro.startswith("A new multimodal model with open weights"))
        self.assertNotIn("tags:", intro)

    def test_incomplete_commit_history_does_not_invent_date(self):
        with patch.object(sources, "_get", return_value=Mock(links={"next": {}})):
            self.assertIsNone(sources._first_weights("org/model", float("inf")))

    def test_releases_use_detail_date_and_skip_rc(self):
        entries = [Mock(link="https://github.com/org/tool/releases/tag/" + v,
                        updated="2026-12-07", title=v, get=lambda *args: "notes")
                   for v in ["v1.0", "v1.1rc1"]]
        page = html.fromstring('<relative-time datetime="2026-12-02 01:00:00 UTC"/>')
        with patch.object(sources, "_get"), patch.object(sources.feedparser, "parse",
                return_value=Mock(entries=entries)), patch.object(sources, "_page", return_value=page):
            rows = list(sources._releases("org/tool", sources._date("2026-12-01")))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][-1], sources._date("2026-12-02T01:00:00Z"))

    def test_source_errors_isolated_and_dates_required(self):
        page = html.fromstring("""
            <main>
              <article><time>Dec 7, 2026</time><a href="/news/new"><h3>New</h3></a></article>
              <article><time>Dec 8, 2026</time><a href="/news/late"><h3>Late</h3></a></article>
              <article><a href="/news/unknown"><h3>Undated</h3></a></article>
            </main>""")
        reports = {}
        with patch.object(sources, "_page", return_value=page), \
             patch.object(sources, "FRAMEWORKS", ()), patch.object(sources, "HF_ORGS", ()):
            rows = sources.fetch(sources._date("2026-12-01"), sources._date("2026-12-07"),
                                 lambda n, items, err: reports.update({n: err}))
        self.assertEqual([r["title"] for r in rows], ["New"])
        self.assertEqual(rows[0]["published"], "2026-12-07T00:00:00Z")
        self.assertIsNone(reports["Anthropic"])
        self.assertTrue(reports["Kimi"])
        self.assertTrue(reports["DeepSeek"])
