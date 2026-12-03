import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from statistics import median
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

HOUR = 3600
WINDOW = 3 * HOUR
STOP = set("ai 人工 工智 智能 新闻 最新 模型 大模 热门 视频 今日 科技 实测 体验 发布 the a an of in on for to with new ai-news".split())
ALIASES = {
    "deepseek": ["深度求索"], "openai": ["开放人工智能"], "qwen": ["通义千问", "千问"],
    "outage": ["宕机", "服务中断", "大面积掉线", "服务瘫痪"],
    "refund": ["退款", "退费"], "pricing": ["涨价", "提价", "price hike"],
    "shutdown": ["下架", "下线", "停止服务"], "opensource": ["开源", "open source", "open-source"],
}
EVENT_ACTIONS = {"outage", "refund", "pricing", "shutdown", "opensource"}
ENTITIES = ("claude", "deepseek", "qwen", "chatgpt", "gemini", "grok", "豆包", "可灵", "即梦", "kimi")


def signature(title):
    text = normalize(title)
    entities = frozenset(e for e in ENTITIES if e in text)
    actions = frozenset(a for a in EVENT_ACTIONS if a in text.split() or a in terms(text))
    versions = frozenset(re.findall(r"\d+(?:\.\d+)+", text))
    return entities,actions,versions


def normalize(s):
    s = unicodedata.normalize("NFKC", s).lower()
    for target, variants in ALIASES.items():
        for source in variants:
            s = s.replace(source, f" {target} ")
    return s


def terms(s):
    result = []
    for word in re.findall(r"[a-z]+[a-z0-9]*(?:[-.]\d+)*|\d+(?:\.\d+)*|[\u3400-\u9fff]+", normalize(s)):
        if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
            result.extend(word[i:i+2] for i in range(len(word)-1))
        else:
            result.append(word)
    return [w for w in result if w not in STOP]


def canonical(url):
    u = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
             if not k.startswith("utm_") and k not in {"spm_id_from", "fbclid", "xsec_token", "xsec_source"}]
    return urlunsplit((u.scheme.lower(), u.netloc.lower(), u.path.rstrip("/"), urlencode(sorted(query)), ""))


@dataclass
class Work:
    platform: str
    item_id: str
    author: str
    title: str
    url: str
    published: int
    origin: str
    last: int
    samples: list = field(default_factory=list)


class Index:
    """Retrieve titles through postings, use corpus IDF for similarity and BM25 for lookup."""
    def __init__(self, works):
        self.works = works
        self.freq = [Counter(terms(w.title)) for w in works]
        self.post = defaultdict(set)
        for i, words in enumerate(self.freq):
            for word in words:
                self.post[word].add(i)
        self.idf = {w: math.log1p((len(works)-len(ids)+0.5)/(len(ids)+0.5))
                    for w, ids in self.post.items()}
        self.avg = sum(sum(f.values()) for f in self.freq) / max(1, len(works)) or 1

    def related(self, words):
        return set().union(*(self.post.get(w, ()) for w in words))

    def search(self, query):
        words = set(terms(query))
        def relevance(i):
            freq = self.freq[i]
            norm = 1.2 * (0.25 + 0.75 * sum(freq.values()) / self.avg)
            return sum(self.idf[w] * 2.2 * freq[w] / (freq[w] + norm) for w in words if w in freq)
        return sorted(self.related(words), key=lambda i: (-relevance(i), -self.works[i].last, i))

    def similarity(self, i, j):
        a, b = self.freq[i].keys(), self.freq[j].keys()
        shared = a & b
        if len(shared) < 2:
            return 0
        return sum(self.idf[k] for k in shared) / sum(self.idf[k] for k in a | b)


def event_rule(title, rules):
    s = normalize(title)
    for name, rule in rules.items():
        if rule["all"] and all(normalize(w) in s for w in rule["all"]) and not any(
                normalize(w) in s for w in rule.get("exclude", [])):
            return name
    return ""


def group_works(index, rules):
    # Keep each group's earliest representative fixed. A bridging title cannot join two groups.
    groups, anchors, urls, exact, labels = {}, set(), {}, {}, {}
    signatures = [signature(w.title) for w in index.works]
    signature_anchors = defaultdict(set)
    for i, w in enumerate(index.works):
        title = re.sub(r"[^\w.]+", "", normalize(w.title))
        origin = canonical(w.origin) if w.origin else ""
        label = event_rule(w.title, rules)
        anchor = urls.get(origin) if origin else None
        if anchor is None:
            anchor = exact.get(title)
        if anchor is None and label:
            anchor = labels.get(label)
        if anchor is None:
            entity, action, version = signatures[i]
            candidates = index.related(index.freq[i]) & anchors
            if len(entity) == len(action) == 1:
                candidates |= signature_anchors[entity, action]
            choices = []
            for j in candidates:
                other = index.works[j]
                if label and groups[j]["rule"] and groups[j]["rule"] != label:
                    continue
                distance = abs((w.published or w.last) - (other.published or other.last))
                if distance > 3*86400:
                    continue
                # Different version numbers commonly indicate different releases.
                other_entity, other_action, other_version = signatures[j]
                if version and other_version and version.isdisjoint(other_version):
                    continue
                if entity and other_entity and entity.isdisjoint(other_entity):
                    continue
                if action and other_action and action.isdisjoint(other_action):
                    continue
                sim = index.similarity(i, j)
                if (len(entity) == len(action) == 1 and entity == other_entity and action == other_action
                        and distance <= 86400):
                    choices.append((max(sim, 0.5), -j, j))
                    continue
                shared = index.freq[i].keys() & index.freq[j].keys()
                # A short title may share only the model name and version.
                if shared <= {"gpt","claude","gemini","qwen","deepseek","openai","llm","anthropic","anthropicai"} | {
                        k for k in shared if re.fullmatch(r"[\d.]+", k)}:
                    continue
                if sim >= 0.31:
                    choices.append((sim, -j, j))
            if choices:
                anchor = max(choices)[2]
        if anchor is None:
            anchor = i
            anchors.add(i)
            groups[i] = {"rule": label, "families": []}
            entity, action, _ = signatures[i]
            if len(entity) == len(action) == 1:
                signature_anchors[entity,action].add(i)
        if label:
            labels.setdefault(label, anchor)
            groups[anchor]["rule"] = label
        exact[title] = anchor
        if origin:
            urls[origin] = anchor
        # Within one event, only near-identical headlines / the same linked original collapse.
        for family in groups[anchor]["families"]:
            j = family[0]
            old = index.works[j]
            old_title = re.sub(r"[^\w.]+", "", normalize(old.title))
            same_source = origin and old.origin and origin == canonical(old.origin)
            if same_source or title == old_title or index.similarity(i, j) >= 0.82:
                family.append(i)
                break
        else:
            groups[anchor]["families"].append([i])
    return list(groups.values())


def increments(work, end):
    totals = [0.0, 0.0]
    coverage = [0, 0]
    for (a, x), (b, y) in zip(work.samples, work.samples[1:]):
        if x is None or y is None or y < x or not 0 < b-a <= 100*60:
            continue
        for slot, lo in enumerate((end-2*WINDOW, end-WINDOW)):
            overlap = max(0, min(b, lo+WINDOW) - max(a, lo))
            coverage[slot] += overlap
            totals[slot] += (y-x) * overlap/(b-a)
    return totals, coverage


def rank(index, groups, end):
    works = index.works
    measurements = [increments(w, end) for w in works]
    pools = defaultdict(list)
    for w, (totals, coverage) in zip(works, measurements):
        pools[w.platform].extend(v for v, c in zip(totals, coverage) if c >= WINDOW/2 and v > 0)
    units = {p: max(1, median(v)) for p, v in pools.items() if v}
    out = []
    for g in groups:
        family_count = len(g["families"])
        by_author = defaultdict(lambda: [0., 0.])
        evidence, amounts, raw = [], [], [0., 0.]
        for family in g["families"]:
            # Select one comparable thread per copied source, using measured activity.
            choices = []
            for i in family:
                w = works[i]
                totals, coverage = measurements[i]
                # Newly published works have a known zero before publication.
                covered = [c + (max(0, min(WINDOW, w.published-lo)) if w.published else 0)
                           for c, lo in zip(coverage, (end-2*WINDOW, end-WINDOW))]
                if coverage[1] >= HOUR/2 and min(covered) >= WINDOW/2 and w.last >= end-100*60:
                    choices.append((totals[1], totals[0], i, covered))
            if choices:
                _, _, i, covered = max(choices)
                w = works[i]
                totals, _ = measurements[i]
                author = (w.platform, w.author)
                for k in range(2):
                    raw[k] += totals[k]
                    normalized = totals[k] * WINDOW / min(WINDOW, covered[k]) / units.get(w.platform, 1)
                    by_author[author][k] += normalized
                    if k == 1:
                        amounts.append((normalized, i))
            else:
                i = family[0]
            evidence.append(i)
        authors = sorted(by_author.values(), key=lambda vals: -vals[1])
        prev, cur = [sum(v[k] for v in authors) for k in range(2)]
        top = authors[0] if authors else [0, 0]
        share = top[1]/cur if cur else 0
        growth = (cur+1)/(prev+1)
        rest = (cur-top[1]+1)/(prev-top[0]+1)
        active = sum(v[1] > 0 for v in authors)
        spreading = active >= 3 and share <= 0.65 and raw[1] >= 10 and growth >= 1.5 and rest >= 1.3
        if spreading:
            tag = "多作者升温"
        elif raw[1] >= 10 and share > 0.65:
            tag = "单作者集中"
        elif cur > 0:
            tag = "观察中"
        else:
            tag = "新线索"
        if tag == "新线索" and not any(end-86400 <= works[i].published <= end for i in evidence):
            continue
        score = (35 * min(1, max(0, math.log2(growth))/2)
                 + 30 * min(1, max(0, math.log2(rest))/2)
                 + 20 * min(1, active/5) + 15 * min(1, math.log2(1+cur)/4)) if cur else 0
        activity = {i: value for value, i in amounts}
        evidence.sort(key=lambda i: (-activity.get(i, 0), -works[i].published, i))
        out.append(dict(tag=tag, score=score, growth=growth, rest=rest, share=share, authors=active,
                        raw=raw, evidence=evidence, title=g["rule"] or works[evidence[0]].title,
                        copies=sum(len(f)-1 for f in g["families"]), families=family_count,
                        members=[i for f in g["families"] for i in f]))
    priority = {"多作者升温": 0, "单作者集中": 1, "观察中": 2, "新线索": 3}
    return sorted(out, key=lambda r: (priority[r["tag"]], -r["score"], -r["raw"][1],
                                      -max(works[i].published for i in r["evidence"]), r["title"]))
