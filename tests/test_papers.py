import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline"))
import papers
from common import normalize_url


def atom(pid, published, total=1):
    return Mock(content=f"""
        <feed xmlns="http://www.w3.org/2005/Atom" xmlns:o="http://a9.com/-/spec/opensearch/1.1/">
          <o:totalResults>{total}</o:totalResults>
          <entry><id>http://arxiv.org/abs/{pid}v2</id><title>RL paper</title>
            <summary>abstract</summary><published>{published}</published>
            <updated>2099-01-01T00:00:00Z</updated></entry>
        </feed>""".encode())


class PaperTest(unittest.TestCase):
    def test_id_key(self):
        canonical = "https://arxiv.org/abs/2612.06700"
        for link in ("http://arxiv.org/abs/2612.06700v1",
                     "https://arxiv.org/pdf/2612.06700v3.pdf?x=1",
                     "https://huggingface.co/papers/2612.06700#title"):
            self.assertEqual(normalize_url(link), canonical)
        self.assertNotEqual(normalize_url("https://example.org/abs/2612.06700"), canonical)

    @patch("papers.config.ARXIV_MAX", 1)
    @patch("papers.time.sleep")
    @patch("papers._get")
    def test_pages_stop_at_cutoff_and_use_v1(self, get, sleep):
        now = datetime.now(timezone.utc)
        def respond(url, **params):
            if url == papers.HF:
                return Mock(json=lambda: [])
            i = params["start"]
            return atom(f"2612.0670{i}", (now - timedelta(days=3 + 3*i)).isoformat(), 10)
        get.side_effect = respond
        report = Mock()
        rows = papers.fetch(now - timedelta(days=7), None, report)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["published"], (now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual([c.kwargs["start"] for c in get.call_args_list if c.args[0] == papers.ARXIV], [0, 1, 2])
        self.assertEqual(report.call_count, 2)
        self.assertTrue(sleep.called)

    @patch("papers.time.sleep")
    @patch("papers._get")
    def test_daily_uses_atom_date_even_when_search_fails(self, get, sleep):
        now = datetime.now(timezone.utc)
        original = now - timedelta(days=3)
        def respond(url, **params):
            if url == papers.HF:
                return Mock(json=lambda: [{"publishedAt": now.isoformat(),
                                           "paper": {"id": "2612.06700"}}])
            if "id_list" in params:
                self.assertEqual(params["id_list"], "2612.06700")
                return atom("2612.06700", original.isoformat())
            return Mock(content=b"<html/>")
        get.side_effect = respond
        report = Mock()
        rows = papers.fetch(now - timedelta(days=7), now - timedelta(days=2), report)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["published"], original.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(rows[0]["source_name"], papers.HF_NAME)
        self.assertTrue(report.call_args_list[0].args[2])
        self.assertIsNone(report.call_args_list[1].args[2])

    @patch("papers.config.ARXIV_MAX", 1)
    @patch("papers.time.sleep")
    @patch("papers._get")
    def test_partial_failure_preserves_first_page(self, get, sleep):
        now = datetime.now(timezone.utc)
        get.side_effect = [atom("2612.06700", (now-timedelta(hours=1)).isoformat(), 2),
                           papers.requests.Timeout("timeout"), papers.requests.Timeout("timeout")] + [Mock(json=lambda: [])]*3
        report = Mock()
        rows = papers.fetch(now - timedelta(days=1), None, report)
        self.assertEqual(len(rows), 1)
        self.assertIn("timeout", report.call_args_list[0].args[2])
