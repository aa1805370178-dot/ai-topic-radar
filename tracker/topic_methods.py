"""Topic descriptions and example selection. Neither step changes cluster membership."""
import math
import re
import unicodedata
from collections import Counter
from functools import lru_cache

from .board_clusters import digest
from .clustering import zh_hashtag_tokenizer


@lru_cache(maxsize=8192)
def title_terms(title):
    text = unicodedata.normalize("NFKC", title).casefold()
    tokens = [t for t in zh_hashtag_tokenizer(text) if not t.isdecimal() and len(t) <= 24]
    # Preserve compound names that word segmentation sometimes splits into single characters.
    for phrase in re.findall(r"[\u3400-\u9fff]{3,}", text):
        tokens.extend(phrase[i:i+size] for size in (3, 4, 5) for i in range(len(phrase)-size+1))
    return tuple(tokens)


def cluster_keywords(names, groups, requested, limit=3):
    """BERTopic-style c-TF-IDF, then require support from at least two titles."""
    if not requested:
        return {}
    counts, support, total = {}, {}, Counter()
    for name, members in groups.items():
        words, documents = Counter(), Counter()
        for key in members:
            tokens = title_terms(names[key])
            words.update(tokens)
            documents.update(set(tokens))
        total.update(words)
        if name in requested:
            counts[name], support[name] = words, documents
    average = total.total() // max(1, len(groups))
    profiles = {}
    for name, words in counts.items():
        scores = {term: tf / words.total() * math.log1p(average / total[term])
                  for term, tf in words.items() if support[name][term] >= 2 and average}
        chosen = []
        for term in sorted(scores, key=lambda t: (-scores[t], -len(t), t)):
            if not any(term in old or old in term for old in chosen):
                chosen.append(term)
                if len(chosen) == limit:
                    break
        profiles[name] = chosen
    return profiles


def diverse_examples(hits, names, weights, links, limit=5):
    """MMR on normalized heat and maximum title redundancy. Break ties by stable item id."""
    candidates = {}
    for key in sorted(hits, key=lambda k: (-weights[k], k)):
        text = " ".join(unicodedata.normalize("NFKC", names[key]).casefold().split())
        candidates.setdefault(text, key)
    pool = list(candidates.values())
    if not pool:
        return []
    maximum = weights[pool[0]] or 1
    tokens = {k: set(title_terms(names[k])) for k in pool}
    hashes = {k: digest(names[k]) for k in pool}
    redundancy = dict.fromkeys(pool, 0.)
    result = []
    while pool and len(result) < limit:
        best = max(pool, key=lambda k: .7 * weights[k] / maximum - .3 * redundancy[k])
        result.append(names[best])
        pool.remove(best)
        similar = links.get(hashes[best], {})
        for key in pool:
            union = tokens[best] | tokens[key]
            lexical = len(tokens[best] & tokens[key]) / len(union) if union else 0.
            redundancy[key] = max(redundancy[key], lexical, similar.get(hashes[key], 0.))
    return result
