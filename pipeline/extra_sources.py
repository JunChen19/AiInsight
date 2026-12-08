"""官方公告、框架发布和模型权重。采集窗口只用于发现，归档使用原始日期。"""
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from time import monotonic
from urllib.parse import urljoin

import feedparser
import requests
from lxml import html

import config
from common import normalize_url, strip_html

EXTRA_FEEDS = [
    {"name": name, "url": url, "tier": "official"}
    for name, url in [
        ("Mistral", "https://mistral.ai/news/rss"),
        ("NVIDIA Developer", "https://developer.nvidia.com/blog/feed/"),
        ("Microsoft Research", "https://www.microsoft.com/en-us/research/feed/"),
        ("AWS Machine Learning", "https://aws.amazon.com/blogs/machine-learning/feed/"),
    ]
]

HF_ORGS = ("Qwen", "deepseek-ai", "moonshotai", "MiniMaxAI", "zai-org", "inclusionAI",
           "ByteDance-Seed", "mistralai", "meta-llama", "google", "openai", "nvidia")
FRAMEWORKS = ("vllm-project/vllm", "sgl-project/sglang", "huggingface/trl", "verl-project/verl")


def _get(url, **params):
    response = requests.get(url, params=params, timeout=(4, 10),
                            headers={"User-Agent": config.USER_AGENT})
    response.raise_for_status()
    return response


def _date(value):
    dt = datetime.fromisoformat(value.replace(" UTC", "+00:00").replace("Z", "+00:00"))
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _page(url):
    return html.fromstring(_get(url).content.decode("utf-8"))


def _anthropic():
    base = "https://www.anthropic.com/news"
    for article in _page(base).xpath("//article[.//time]"):
        links = article.xpath(".//a[@href][.//h2 or .//h3]")
        if not links:
            continue
        link = links[0]
        title = link.xpath("string(.//h2 | .//h3)").strip()
        try:
            date = datetime.strptime(article.xpath("string(.//time)").strip(), "%b %d, %Y")
        except ValueError:
            continue
        yield urljoin(base, link.get("href")), title, article.text_content(), date.replace(tzinfo=timezone.utc)


def _kimi():
    base = "https://www.kimi.com/blog/"
    for link in _page(base).xpath('//a[starts-with(@href,"/en/blog/") and @aria-label]'):
        card = link.getparent().text_content()
        date = re.search(r"20\d\d-\d\d-\d\d", card)
        if date:
            yield urljoin(base, link.get("href")), link.get("aria-label"), card, _date(date.group())


def _deepseek():
    base = "https://api-docs.deepseek.com/updates/"
    for heading in _page(base).xpath('//article//h2[starts-with(@id,"date-")]'):
        date = heading.get("id")[5:]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            continue
        section = []
        for node in heading.itersiblings():
            if node.tag == "h2":
                break
            section.append(node)
        links = [href for node in section for href in node.xpath('.//a/@href')
                 if href.startswith("/news/")]
        if links and section:
            yield (urljoin(base, links[0]), section[0].text_content().strip("\u200b"),
                   " ".join(n.text_content() for n in section), _date(date))


def _releases(repo, cutoff):
    # Atom 的 updated 会随编辑变化，只用来发现。归档取发布详情中的原始时间。
    base = f"https://github.com/{repo}/releases"
    entries = feedparser.parse(_get(base + ".atom").content).entries
    if not entries:
        raise ValueError("empty release feed")
    for entry in entries[:10]:
        if not entry.link.startswith(base + "/tag/") or _date(entry.updated) < cutoff:
            continue
        if re.search(r"(?:rc|alpha|beta|dev)\d*", entry.link.rsplit("/", 1)[-1], re.I):
            continue
        dates = _page(entry.link).xpath("//relative-time/@datetime")
        if not dates:
            raise ValueError(f"missing release date: {entry.link}")
        title = f"{repo.split('/')[-1]} release {entry.title}"
        yield entry.link, title, strip_html(entry.get("summary", "")), _date(dates[0])


def _weight(path):
    return path.lower().endswith((".safetensors", ".gguf", ".pth", "pytorch_model.bin"))


def _first_weights(model, deadline):
    # 创建仓库和修改 README 都不能代表权重首次上传。只对历史完整的短仓库核对早期提交。
    base = "https://huggingface.co/api/models/" + model
    history = _get(base + "/commits/main")
    if "next" in history.links:
        return None
    for commit in list(reversed(history.json()))[:6]:
        if monotonic() > deadline:
            raise TimeoutError("model source time budget reached")
        tree = _get(base + "/tree/" + commit["id"]).json()
        if any(_weight(f["path"]) for f in tree):
            return _date(commit["date"])
    return None


def model_intro(url):
    """提取模型卡技术说明，跳过元数据、徽章和导航。读取失败时沿用仓库标签。"""
    try:
        text = _get(url + "/raw/main/README.md").content.decode("utf-8", "replace")
    except requests.RequestException:
        return ""
    text = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", text, count=1, flags=re.S)
    text = re.sub(r"!\[[^]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^]]+)\]\([^)]*\)", r"\1", strip_html(text))
    return " ".join(line.strip() for line in text.splitlines()
                    if len(line.strip()) >= 60 and not line.lstrip().startswith(("|", "<", "http")))[:1100]


def _models(org, cutoff):
    deadline = monotonic() + 45
    models = _get("https://huggingface.co/api/models", author=org, sort="lastModified",
                  direction=-1, limit=30, full="true").json()
    if not isinstance(models, list):
        raise ValueError("invalid model listing")
    checked = 0
    for model in sorted(models, key=lambda m: m.get("createdAt") or "", reverse=True):
        if model.get("gated") or _date(model["lastModified"]) < cutoff:
            continue
        if not any(_weight(f["rfilename"]) for f in model.get("siblings", [])):
            continue
        # 优先检查新仓库，避免长期维护的旧模型耗尽查询预算。
        if not model.get("createdAt") or _date(model["createdAt"]) < cutoff - timedelta(days=30):
            continue
        checked += 1
        if checked > 6:
            break
        name = model["id"]
        published = _first_weights(name, deadline)
        if published:
            title = f"{name} model weights released on Hugging Face"
            yield ("https://huggingface.co/" + name, title,
                   title + ". " + ", ".join(model.get("tags", [])), published)


def fetch(cutoff, upper, report):
    jobs = [(name, fn, ()) for name, fn in [
        ("Anthropic", _anthropic), ("Kimi", _kimi), ("DeepSeek", _deepseek)]]
    jobs.extend((repo + " releases", _releases, (repo, cutoff)) for repo in FRAMEWORKS)
    jobs.extend(("HF " + org, _models, (org, cutoff)) for org in HF_ORGS)

    def collect(job):
        name, fn, args = job
        items = {}
        try:
            parsed = False
            for url, title, snippet, date in fn(*args):
                if not title or not date:
                    continue
                parsed = True
                if date < cutoff or (upper and date > upper):
                    continue
                norm = normalize_url(url)
                items[norm] = dict(url=url, norm_url=norm, title=title.strip(),
                                   snippet=snippet.strip()[:1200], source_name=name,
                                   tier="official", type="blog",
                                   published=date.strftime("%Y-%m-%dT%H:%M:%SZ"))
            if not args and not parsed:
                raise ValueError("no dated articles in announcement page")
            error = None
        except Exception as exc:  # 单源格式变化或请求失败，保留已核实的其他条目。
            error = str(exc)
        return name, list(items.values()), error

    result = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        for name, items, error in pool.map(collect, jobs):
            report(name, items, error)
            result.extend(items)
    return result
