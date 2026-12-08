"""新闻源采集：官方博客 RSS + 科技媒体 RSS + arXiv（强化学习过滤）。

设计原则：
- 每个源独立 try/except，单个源挂了不影响整体
- 官方实验室博客（tier=official）的条目几乎必然相关，直接进入候选
- arXiv 只取最近提交的强化学习相关论文摘要
"""
import logging
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import feedparser
import requests

import config
import extra_sources
import papers
from common import normalize_url, strip_html, title_similarity

log = logging.getLogger("pipeline")

# tier=official：AI 实验室官方博客，条目默认相关（仍会送 LLM 分类）
# 注：Anthropic 与 DeepLearning.AI(The Batch) 已下线 RSS（2026-11 验证 404），
#     其重要发布由 The Verge / MIT TR / MarkTechPost / Simon Willison 等媒体源覆盖
SOURCES = [
    {"name": "OpenAI",          "url": "https://openai.com/news/rss.xml",                        "tier": "official"},
    {"name": "Google DeepMind", "url": "https://deepmind.google/blog/rss.xml",                   "tier": "official"},
    {"name": "Hugging Face",    "url": "https://huggingface.co/blog/feed.xml",                   "tier": "official"},
    {"name": "Google Research", "url": "https://research.google/blog/rss/",                      "tier": "official"},
    {"name": "Meta Newsroom",   "url": "https://about.fb.com/news/feed/",                        "tier": "media"},
    {"name": "MarkTechPost",    "url": "https://www.marktechpost.com/feed/",                     "tier": "media"},
    {"name": "VentureBeat AI",  "url": "https://venturebeat.com/category/ai/feed/",              "tier": "media"},
    {"name": "The Verge AI",    "url": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "tier": "media"},
    {"name": "MIT Tech Review AI", "url": "https://www.technologyreview.com/topic/artificial-intelligence/feed/", "tier": "media"},
    {"name": "Simon Willison",  "url": "https://simonwillison.net/atom/everything/",             "tier": "media"},
]

def _get(url: str) -> requests.Response:
    return requests.get(url, timeout=config.HTTP_TIMEOUT,
                        headers={"User-Agent": config.USER_AGENT}, allow_redirects=True)


def _entry_date(entry) -> datetime | None:
    st = entry.get("published_parsed")
    return datetime(*st[:6], tzinfo=timezone.utc) if st else None


def _fetch_feed(source, cutoff, upper):
    resp = _get(source["url"])
    resp.raise_for_status()
    feed = feedparser.parse(resp.content)
    if not feed.entries:
        raise ValueError("empty or invalid XML feed")
    items = []
    for entry in feed.entries:
        link = getattr(entry, "link", "") or ""
        title = getattr(entry, "title", "") or ""
        if not link or not title:
            continue
        pub = _entry_date(entry)
        if not pub or not cutoff <= pub <= upper:
            continue  # 超出时间窗口
        items.append({
            "url": link,
            "norm_url": normalize_url(link),
            "title": title.strip(),
            "snippet": strip_html(getattr(entry, "summary", ""))[:1200],
            "source_name": source["name"],
            "tier": source["tier"],
            "published": pub.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "type": "blog",
        })
    log.info("源 %-28s %d 条", source["name"], len(items))
    return items


# ---------------- 关键词初筛 ----------------
RL_TERMS = [
    "reinforcement learning", "rlhf", "grpo", "ppo", "reward model", "reward modeling",
    "policy gradient", "policy optimization", "q-learning", "actor-critic", "offline rl",
    "gspo", "reward shaping", "rollout", "multi-agent rl", "rlvr", "agentic rl", "self-play", "curriculum learning",
]
RELEASE_TERMS = [
    "release", "releases", "launch", "launches", "announc", "introduc", "unveil",
    "new model", "open weights", "open-weight", "open-source model", "frontier model", "weights",
]
TECH_TERMS = [
    " moe ", "post training", "architecture", "attention", "transformer", "diffusion model", "distillation", "fine-tun",
    "post-training", "pretraining", "scaling law", "mixture-of-experts", "mixture of experts",
    "long context", "reasoning", "chain-of-thought", "test-time", "inference", "quantization",
    "speculative decoding", "kv cache", "world model", "vision-language", "multimodal",
]
PERF_TERMS = [
    "benchmark", "sota", "state-of-the-art", "accuracy", "flops", "throughput", "latency",
    "fp8", "int4", "int8", "mmlu", "gsm8k", "humaneval", "eval", "evaluation", "performance",
]
NEG_TERMS = [
    "funding", "raises $", "series a", "series b", "series c", "ipo", "layoff", "layoffs",
    "lawsuit", "regulation", "regulator", "ban ", "bans ", "stock", "acquisition", "acquires",
    "hiring", "resign", "scandal", "donate", "donation",
]


def keyword_score(item: dict) -> int:
    text = (item["title"] + " \n " + item["snippet"]).lower()
    score = 0
    score += 3 * sum(t in text for t in RL_TERMS)
    score += 3 * sum(t in text for t in RELEASE_TERMS)
    score += 2 * sum(t in text for t in TECH_TERMS)
    score += 2 * sum(t in text for t in PERF_TERMS)
    score -= 5 * sum(t in text for t in NEG_TERMS)
    if item["tier"] == "official":
        score += 2  # 官方博客默认加分
    if item["tier"] == "paper":
        score += 2  # arXiv RL 论文已经过主题过滤
    return score


def balanced(items):
    """交替选取已排序的新闻和论文，任一类不足时由另一类补齐。"""
    queues = [deque(x for x in items if (x["type"] == "paper") == paper)
              for paper in (False, True)]
    while any(queues):
        for queue in queues:
            if queue:
                yield queue.popleft()


def publication_windows(items, now):
    """按原文时间划分互斥的滚动窗口。所有阶段共用本轮开始时间。"""
    groups = [[], [], []]
    oldest = now - timedelta(hours=config.FETCH_WINDOW_HOURS)
    day, two_days = now - timedelta(hours=24), now - timedelta(hours=48)
    for item in items:
        try:
            published = datetime.fromisoformat(item["published"].replace("Z", "+00:00"))
        except (KeyError, ValueError, AttributeError):
            continue
        if published.tzinfo is None or not oldest <= published <= now:
            continue
        group = 0 if published >= day else 1 if published >= two_days else 2
        groups[group].append(item)
    return groups


def _candidate_priority(item):
    text = (item["title"] + " " + item.get("snippet", "")).lower()
    official = item["tier"] == "official"
    release = official and any(term in text for term in RELEASE_TERMS)
    rl = any(term in text for term in RL_TERMS)
    return (release, rl, official, item["score"], item["published"])


def shortlist(scored, now):
    # 分窗限额和轮换来源，避免历史论文挤掉新报道，也避免较新窗口全被拒后无候选可补。
    result = []
    for group in publication_windows(scored, now):
        counts = Counter()
        ranked = []
        for item in sorted(group, key=_candidate_priority, reverse=True):
            name = item["source_name"]
            ranked.append((counts[name], item))
            counts[name] += 1
        ordered = [it for _, it in sorted(ranked, key=lambda pair: pair[0])]
        result.extend(list(balanced(ordered))[:2 * config.CANDIDATE_LIMIT])
    return result


def gather_candidates(seen_norm_urls, seen_titles, health, now=None):
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=config.FETCH_WINDOW_HOURS)
    upper = now - timedelta(hours=config.FETCH_UNTIL_HOURS)
    all_items = []
    feeds = SOURCES + extra_sources.EXTRA_FEEDS
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [(src, pool.submit(_fetch_feed, src, cutoff, upper)) for src in feeds]
        for src, job in jobs:
            try:
                items = job.result()
            except Exception as exc:
                health.report(src["name"], [], exc)
                continue
            health.report(src["name"], items)
            all_items.extend(items)
    all_items.extend(extra_sources.fetch(cutoff, upper, health.report))
    all_items.extend(papers.fetch(cutoff, upper, health.report))

    # 先按时效、再按一手来源去重，避免列表中靠前的旧转载遮住新原文。
    ordered = [it for group in publication_windows(all_items, now)
               for it in sorted(group, key=lambda x: x["tier"] == "official", reverse=True)]
    uniq: list[dict] = []
    batch_urls: set = set()
    for it in ordered:
        if not it["norm_url"] or it["norm_url"] in seen_norm_urls or it["norm_url"] in batch_urls:
            continue
        # 标题去重：同一新闻被多个源报道（与历史 & 本批）
        if any(title_similarity(it["title"], t) >= 0.75 for t in seen_titles):
            continue
        if any(title_similarity(it["title"], u["title"]) >= 0.75 for u in uniq):
            continue
        batch_urls.add(it["norm_url"])
        uniq.append(it)

    scored = []
    for it in uniq:
        it["score"] = keyword_score(it)
        if it["score"] >= 3 or it["tier"] == "official":
            scored.append(it)
    health.stage("去重", uniq)
    health.stage("初筛", scored)
    log.info("抓到 %d → 去重 %d → 初筛 %d", len(all_items), len(uniq), len(scored))
    return shortlist(scored, now)
