"""按首次提交时间归档论文。公告和推荐日期只用于发现论文。"""
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree as ET

import requests

import config
from common import normalize_url

log = logging.getLogger("pipeline")
ARXIV = "https://export.arxiv.org/api/query"
HF = "https://huggingface.co/api/daily_papers"
HF_NAME = "Hugging Face Daily Papers"
TERMS = ("reinforcement learning", "RLHF", "GRPO", "RLVR", "agentic RL",
         "reward model", "policy optimization", "post-training", "mixture of experts")
QUERY = "(cat:cs.AI OR cat:cs.LG OR cat:cs.CL) AND (" + " OR ".join(
    f'{field}:"{term}"' for term in TERMS for field in ("ti", "abs")
) + ")"
ATOM = "{http://www.w3.org/2005/Atom}"
TOTAL = "{http://a9.com/-/spec/opensearch/1.1/}totalResults"


def _get(url, **params):
    resp = requests.get(url, params=params, headers={"User-Agent": config.USER_AGENT},
                        timeout=(config.HTTP_TIMEOUT, 45 if url == ARXIV else config.HTTP_TIMEOUT))
    resp.raise_for_status()
    return resp


def _page(**params):
    root = ET.fromstring(_get(ARXIV, **params).content)
    if root.tag != ATOM + "feed":
        raise ValueError("arXiv 未返回 Atom")
    rows = []
    for entry in root.findall(ATOM + "entry"):
        url = normalize_url(entry.findtext(ATOM + "id", ""))
        if not url.startswith("https://arxiv.org/abs/"):
            raise ValueError("arXiv 查询异常 " + entry.findtext(ATOM + "title", "")[:100])
        # Atom published 为 v1 提交时间，updated 可能是多年后的修订时间。
        ts = datetime.fromisoformat(entry.findtext(ATOM + "published", "").replace("Z", "+00:00"))
        if ts.tzinfo is None:
            raise ValueError("arXiv 发布时间缺少时区")
        title = " ".join(entry.findtext(ATOM + "title", "").split())
        summary = " ".join(entry.findtext(ATOM + "summary", "").split())
        if title and summary:
            rows.append((ts, dict(url=url, norm_url=url, title=title, snippet=summary,
                                  source_name="arXiv", tier="paper", type="paper",
                                  published=ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))))
    total = root.findtext(TOTAL)
    return rows, int(total) if total is not None else None


def _search(page, cutoff, upper, items):
    size = max(1, min(config.ARXIV_MAX, 200))
    start = 0
    for _ in range(10):
        rows, total = page(search_query=QUERY, sortBy="submittedDate", sortOrder="descending",
                           start=start, max_results=size)
        items.extend(item for ts, item in rows if cutoff <= ts <= upper)
        start += len(rows)
        if (total is not None and start >= total) or any(ts < cutoff for ts, _ in rows):
            return
        if not rows:
            if total is not None and start < total:
                raise ValueError("arXiv 分页提前返回空结果")
            return
        if total is None and len(rows) < size:
            return
    raise ValueError(f"arXiv 达到分页上限，已读取 {start} 条，时间窗可能未覆盖完整")


def _daily(page, cutoff, upper, known, items, errors):
    # 即使回填旧日期，也检查最近的推荐。HF 卡片的时间常只有日期精度，
    # 按 ID 批量取原始 Atom 元数据，避免将推荐日或午夜占位值写进索引。
    today = datetime.now(timezone.utc).date()
    day = today
    ids = set()
    while day >= cutoff.date():
        try:
            # 北京早晨 UTC 已跨日，HF 当日榜可能还未开放，直接请求最新榜。
            params = {} if day == today else {"date": day.isoformat()}
            entries = _get(HF, limit=100, **params).json()
            if not isinstance(entries, list):
                raise ValueError("Daily Papers 未返回列表")
            for entry in entries:
                paper = entry.get("paper") or {}
                # 先用 HF 的论文日期排除明显过期的推荐，预留一天时差。
                # 最终是否入窗仍由 arXiv 的精确时间决定。
                stamp = paper.get("publishedAt")
                if stamp and stamp[:10] < (cutoff.date() - timedelta(days=1)).isoformat():
                    continue
                pid = paper.get("id") or ""
                if re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?", pid):
                    ids.add(pid.split("v")[0])
        except (requests.RequestException, ValueError, AttributeError) as exc:
            errors.append(f"{day} {exc}")
            if len(errors) >= 3 or getattr(getattr(exc, "response", None), "status_code", None) == 429:
                break
        day -= timedelta(days=1)
    pending = []
    for pid in sorted(ids, reverse=True):
        url = "https://arxiv.org/abs/" + pid
        if url in known:
            items.append(dict(known[url], source_name=HF_NAME))
        else:
            pending.append(pid)
    for start in range(0, len(pending), 100):
        batch = pending[start:start + 100]
        try:
            rows, _ = page(id_list=",".join(batch), max_results=len(batch))
        except (requests.RequestException, ET.ParseError, ValueError) as exc:
            errors.append(str(exc))
            if len(errors) >= 3 or getattr(getattr(exc, "response", None), "status_code", None) == 429:
                break
            continue
        items.extend(dict(item, source_name=HF_NAME) for ts, item in rows if cutoff <= ts <= upper)


def fetch(cutoff, upper, report):
    upper = upper or datetime.now(timezone.utc)
    last_request = None

    def page(**params):
        nonlocal last_request
        if last_request is not None:
            time.sleep(max(0, 3.1 - (time.monotonic() - last_request)))
        for attempt in range(2):
            try:
                return _page(**params)
            except (requests.Timeout, requests.HTTPError) as exc:
                response = exc.response
                if attempt or (response is not None and response.status_code not in (429, 502, 503, 504)):
                    raise
                wait = response.headers.get("Retry-After", "15") if response is not None else "4"
                if not wait.isdigit() or int(wait) > 60:
                    raise
                time.sleep(max(4, int(wait)))
            finally:
                last_request = time.monotonic()

    papers, daily = [], []
    for name, items in (("arXiv", papers), (HF_NAME, daily)):
        errors = []
        try:
            if name == "arXiv":
                _search(page, cutoff, upper, papers)
            else:
                _daily(page, cutoff, upper, {p["url"]: p for p in papers}, daily, errors)
        except (requests.RequestException, ET.ParseError, ValueError) as exc:
            errors.append(str(exc))
        log.info("%s 窗口内 %d 条，异常 %d 次", name, len(items), len(errors))
        report(name, items, " | ".join(errors) or None)
    return papers + daily
