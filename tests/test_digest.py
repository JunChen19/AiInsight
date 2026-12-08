import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline"))
import main
import sources


def item(i, kind="paper"):
    return dict(title=str(i), type=kind, source_name=kind, score=i, llm_score=i, category="rl",
                published="2026-12-04T12:00:00Z", tier="paper" if kind == "paper" else "official")


class DigestTest(unittest.TestCase):
    def test_beijing_day_budget_across_retries(self):
        now = datetime(2026, 12, 8, 2, tzinfo=timezone.utc)
        old = dict(fetched_at="2026-12-07T15:59:59Z")
        new = dict(fetched_at="2026-12-07T16:00:00Z")
        self.assertEqual(main.remaining([old, new], now), 8)
        self.assertEqual(main.remaining([new] * 9, now), 0)

    def test_early_schedule_reserves_room_for_morning_news(self):
        early = datetime(2026, 12, 7, 22, 29, tzinfo=timezone.utc)
        morning = datetime(2026, 12, 7, 22, 30, tzinfo=timezone.utc)
        first = [dict(fetched_at="2026-12-07T17:00:00Z")] * 6
        self.assertEqual(main.remaining([], early, scheduled=True), 6)
        self.assertEqual(main.remaining(first, early, scheduled=True), 0)
        self.assertEqual(main.remaining(first, morning, scheduled=True), 3)
        self.assertEqual(main.remaining(first, early), 3)
        self.assertEqual(main.remaining(first + first[:3], morning, scheduled=True), 0)

    def test_shortlist_keeps_news_and_original_date(self):
        now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        pool = [item(i) for i in range(80)] + [item(0, "blog")]
        chosen = sources.shortlist(pool, now)
        self.assertEqual(len(chosen), 48)
        self.assertEqual(chosen[0]["type"], "blog")
        self.assertEqual(chosen[0]["published"], "2026-12-04T12:00:00Z")

    @patch.object(main.llm, "curate", side_effect=lambda batch, covered: batch)
    def test_cap_and_top_up(self, curate):
        pool = [item(i) for i in range(40)] + [item(0, "blog")]
        self.assertEqual(len(main.select(pool, 9, Mock())), 9)
        self.assertEqual(curate.call_count, 1)
        curate.side_effect = [[], [pool[-1]]]
        self.assertEqual(main.select(pool, 9, Mock()), [pool[-1]])
        self.assertEqual(curate.call_count, 3)

    def test_no_updated_date_substitution(self):
        self.assertIsNone(sources._entry_date({"updated_parsed": (2026, 12, 7, 0, 0, 0)}))
