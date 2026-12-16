"""Ephemeral postings over the visible documents of ONE platform snapshot."""
from collections import defaultdict
from math import log
import unicodedata

from boards import is_ai


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).strip("# ")


def hit_groups(titles, tags):
    """Disjoint for one snapshot. Never infer subject relevance from a hit."""
    return {"title_only": titles - tags, "both": titles & tags, "tag_only": tags - titles}


class BoardIndex:
    def __init__(self, names, tags):
        self.titles = {k: normalize(v) for k, v in names.items()}
        self.postings = defaultdict(set)
        self.tagged = set()
        self.display = {}
        for key in self.titles:
            for tag in tags.get(key, ()):
                token = normalize(tag)
                if token:
                    self.postings[token].add(key)
                    self.tagged.add(key)
                    self.display.setdefault(token, tag)

    def lookup(self, terms):
        words = {normalize(t) for t in terms if normalize(t)}
        title = {k for k, v in self.titles.items() if is_ai(v, words)} if words else set()
        tags = set().union(*(self.postings.get(t, ()) for t in words))
        return title, tags

    def select(self, include, exclude=(), facet=""):
        titles, tags = self.lookup(include)
        blocked = set.union(*self.lookup(exclude))
        keys = (titles | tags if include else set(self.titles)) - blocked
        if facet:
            keys &= self.postings.get(normalize(facet), set())
        return keys, titles & keys, tags & keys, blocked

    def matched_keywords(self, key, terms):
        """Explain the displayed hit with the same normalized title and tag postings."""
        hits = {"title": [], "tag": []}
        for term in terms:
            word = normalize(term)
            if word and is_ai(self.titles[key], [word]):
                hits["title"].append(term)
            if key in self.postings.get(word, ()):
                hits["tag"].append(term)
        return hits

    def facets(self, keys, excluded=()):
        """Overlapping drill-downs. IDF affects display order only, never velocity or membership."""
        skip = {normalize(x) for x in excluded}
        candidates = []
        for token, posting in self.postings.items():
            members = posting & keys
            if token in skip or len(members) < 2 or len(posting) == len(self.tagged):
                continue
            weight = len(members) * log((1 + len(self.tagged)) / (1 + len(posting)))
            candidates.append((-weight, token, members))
        for _, token, members in sorted(candidates):
            yield self.display[token], members
