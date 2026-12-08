"""逐源统计。只持久化错误类别，避免在公开数据和 Actions 摘要中泄露请求详情。"""
import html
import logging
import os
import re
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import config
from common import load_json, now_utc, save_json

log = logging.getLogger("pipeline")


def _error_kind(error):
    text = str(error).lower()
    status = re.search(r"\b(?:http(?: error)?[ :]+)?([45]\d\d)\b", text)
    if status:
        return "HTTP " + status[1]
    if "timeout" in text or "timed out" in text:
        return "超时"
    if "ssl" in text or "certificate" in text:
        return "TLS 错误"
    if any(word in text for word in ("parse", "xml", "json", "解析")):
        return "解析失败"
    return "采集异常"


def _cell(value):
    return html.escape(str(value)).replace("|", "&#124;").replace("\n", " ")


class Health:
    def __init__(self):
        self.path = config.DATA_DIR / "source_health.json"
        self.previous = load_json(self.path, {}).get("sources", {})
        self.now = now_utc()
        self.rows = {}
        self.stages = {}

    def report(self, name, items, error=None):
        old = self.previous.get(name, {})
        # 采集器统一输出 UTC 时间。重复抓到同一批旧条目不能重置停更计时。
        latest = max((item.get("published") or "" for item in items), default="")
        previous_latest = old.get("latest_published") or ""
        advanced = latest > previous_latest or (items and not latest and not previous_latest)
        unchanged_since = self.now if advanced else old.get("unchanged_since", self.now)
        failures = old.get("consecutive_errors", 0) + 1 if error is not None else 0
        alerts = []
        if failures >= 2:
            alerts.append(f"连续 {failures} 次采集异常")
        elapsed = datetime.fromisoformat(self.now) - datetime.fromisoformat(unchanged_since)
        if elapsed >= timedelta(days=7):
            alerts.append(f"{elapsed.days} 天未发现更新")
        self.rows[name] = {
            "in_window": len(items),
            "latest_published": max(latest, previous_latest) or None,
            "unchanged_since": unchanged_since,
            "consecutive_errors": failures,
            "error": _error_kind(error) if error is not None else None,
            "alerts": alerts,
        }

    def stage(self, label, items):
        self.stages.setdefault(label, Counter()).update(item["source_name"] for item in items)

    def finish(self):
        columns = ["来源", "窗口内", *self.stages, "最近原文（UTC）", "状态"]
        lines = ["## 采集统计", "", " | ".join(columns), " | ".join(["---"] * len(columns))]
        for name, row in sorted(self.rows.items()):
            row["stages"] = {label: counts[name] for label, counts in self.stages.items()}
            status = "，".join(filter(None, [row["error"], *row["alerts"]])) or "正常"
            values = [name, row["in_window"], *row["stages"].values(),
                      row["latest_published"] or "—", status]
            lines.append(" | ".join(map(_cell, values)))
            if row["alerts"] and os.getenv("GITHUB_ACTIONS"):
                print(f"::warning::{name} {status}")
            if row["error"] or row["alerts"]:
                log.warning("%s %s", name, status)
        save_json(self.path, {"checked_at": self.now, "sources": self.rows})
        if summary := os.getenv("GITHUB_STEP_SUMMARY"):
            with Path(summary).open("a", encoding="utf-8") as out:
                out.write("\n".join(lines) + "\n\n")
