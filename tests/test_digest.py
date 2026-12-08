import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline"))
import main
import sources


NOW = datetime(2026, 12, 8, 2, tzinfo=timezone.utc)


def item(i, kind="paper", hours=12, **updates):
    published = (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = dict(title=str(i), type=kind, source_name=kind, score=i, llm_score=8,
               category="rl", snippet="", url=f"https://example.org/{i}",
               published=published, tier="paper" if kind == "paper" else "official")
    row.update(updates)
    return row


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
        old = [item(i, hours=84) for i in range(80)]
        release = item(90, "blog", hours=86, category="model-release")
        recent = item(1)
        chosen = sources.shortlist(old + [release, recent], NOW)
        self.assertEqual(len(chosen), 1 + 2 * sources.config.CANDIDATE_LIMIT)
        self.assertEqual(chosen[0], recent)
        self.assertIn(release, chosen)
        self.assertEqual(release["published"], "2026-12-04T12:00:00Z")

    def test_rolling_boundaries_and_window(self):
        fresh = item(1, hours=24)
        yesterday = item(2, hours=48)
        oldest = item(3, hours=168)
        pool = [oldest, yesterday, fresh, item(4, hours=-1), item(5, hours=169)]
        self.assertEqual(sources.shortlist(pool, NOW), [fresh, yesterday, oldest])
        with patch.object(main.llm, "curate", side_effect=lambda batch, covered: batch) as curate:
            self.assertEqual(main.select(pool, 2, Mock(), now=NOW), [fresh, yesterday])
            self.assertEqual([call.args[0] for call in curate.call_args_list], [[fresh], [yesterday]])

    @patch.object(main.llm, "curate", side_effect=lambda batch, covered: batch)
    def test_fresh_news_fills_quota_before_older_high_score_papers(self, curate):
        fresh = [item(i, "blog", hours=20, category="technique") for i in range(9)]
        pool = [item(90, hours=25, llm_score=10), *fresh, item(99, hours=60, llm_score=10)]
        chosen = main.select(pool, 9, Mock(), now=NOW)
        self.assertCountEqual(chosen, fresh)
        self.assertEqual(curate.call_count, 1)

    @patch.object(main.llm, "curate")
    def test_rejections_and_second_batch_before_backfill(self, curate):
        fresh = [item(i) for i in range(25)]
        yesterday = item(30, hours=30)
        old = item(31, hours=70)
        curate.side_effect = lambda batch, covered: [] if yesterday in batch else batch[:5]
        chosen = main.select(fresh + [yesterday, old], 9, Mock(), now=NOW)
        self.assertEqual(len(chosen), 7)
        self.assertTrue(all(row in fresh for row in chosen[:-1]))
        self.assertEqual(chosen[-1], old)
        self.assertEqual([len(call.args[0]) for call in curate.call_args_list], [24, 1, 1, 1])

    @patch.object(main.llm, "curate", side_effect=lambda batch, covered: batch)
    def test_official_release_and_rl_beat_ordinary_items_in_same_window(self, curate):
        release = item(1, "blog", category="model-release", title="New model weights released")
        rl = item(2, llm_score=9)
        ordinary = [item(10, "blog", tier="media", category="technique"),
                    item(11, category="technique")]
        chosen = main.select(ordinary + [release, rl], 2, Mock(), now=NOW)
        self.assertCountEqual(chosen, [release, rl])

    @patch.object(main.llm, "curate", side_effect=lambda batch, covered: batch)
    def test_early_review_leaves_old_backfill_for_later(self, curate):
        pool = [item(1), item(2, hours=36), item(3, hours=49)]
        chosen = main.select(pool, 6, Mock(), now=NOW, allow_history=False)
        self.assertEqual(chosen, pool[:2])
        self.assertEqual(curate.call_count, 2)

    @patch.object(main.llm, "curate")
    def test_failed_review_does_not_promote_older_news(self, curate):
        pool = [item(1), item(2, hours=36), item(3, hours=49)]
        curate.side_effect = [[pool[0]], main.llm.LLMError("offline")]
        with self.assertLogs(main.log, level="ERROR"):
            chosen = main.select(pool, 9, Mock(), now=NOW)
        self.assertEqual(chosen, pool[:1])
        self.assertEqual(curate.call_count, 2)

    @patch.object(main, "model_intro", return_value="Model details")
    @patch.object(main.llm, "curate", side_effect=lambda batch, covered: batch)
    def test_weight_release_gets_card_and_priority(self, curate, intro):
        weights = item(1, "blog", source_name="HF demo", category="technique")
        other = item(2, "blog", category="technique", llm_score=9)
        chosen = main.select([other, weights], 1, Mock(), now=NOW)
        self.assertEqual(chosen, [weights])
        intro.assert_called_once_with(weights["url"])
        self.assertIn("Model details", weights["snippet"])

    @patch.object(main.llm, "curate", side_effect=lambda batch, covered: batch)
    def test_cap_and_top_up(self, curate):
        pool = [item(i) for i in range(40)] + [item(0, "blog")]
        self.assertEqual(len(main.select(pool, 9, Mock(), now=NOW)), 9)
        self.assertEqual(curate.call_count, 1)
        curate.side_effect = lambda batch, covered: [] if len(batch) == 24 else batch[:1]
        chosen = main.select(pool, 9, Mock(), now=NOW)
        self.assertEqual(chosen, curate.call_args.args[0][:1])
        self.assertEqual(curate.call_count, 3)

    def test_no_updated_date_substitution(self):
        self.assertIsNone(sources._entry_date({"updated_parsed": (2026, 12, 7, 0, 0, 0)}))
