"""Read-only to ranking. Learn keyword associations solely from newly committed hourly charts."""
import json
import math
import re
from collections import defaultdict
from functools import lru_cache

from boards import is_ai
from .adapters.base import valid_id
from .board_index import normalize
from .board_sources import ranked_video
from .db import DAY

WINDOW = 30 * DAY
ALPHA = .05
TABLES = {"candidates": "bili_term_candidates", "verified": "bili_term_verified"}


def extract(text):
    """Return unique surface forms per title. Keep model names next to decimal versions."""
    words = set(re.findall(r"[a-z]{2,40}(?![a-z])", text))
    for chunk in re.findall(r"[\u4e00-\u9fff]+", text):
        for length in (2, 3, 4):
            words.update(chunk[i:i+length] for i in range(len(chunk)-length+1))
    versions = re.findall(r"([a-z]{2,40})[ -]*(\d+(?:\.\d+)+)", text)
    versions.extend((name, version) for version, name in
                    re.findall(r"(\d+(?:\.\d+)+)[ -]*([a-z]{2,40})", text))
    for name, version in versions:
        if len(version) <= 20:
            words.discard(name)
            words.add(f"{name} {version}")
    return words


@lru_cache(maxsize=8192)
def _tail(total, focus, hits, overlap):
    # One-sided Fisher exact test, evaluated with integer combinations.
    return sum(math.comb(hits, i)*math.comb(total-hits, focus-i)
               for i in range(overlap, min(focus, hits)+1)) / math.comb(total, focus)


def _stats(authors, focus, hits, same_title, tests):
    # Same-title support is a conservative lower bound for author overlap.
    count = len(same_title)
    bg = len(hits-focus)
    score = 1.0
    if count >= 2 and len(authors) > len(focus) and count*len(authors) > len(focus)*len(hits):
        score = min(1., tests*_tail(len(authors), len(focus), len(hits), count))
    return {"support": count, "focus": len(focus), "outside": bg,
            "background": len(authors)-len(focus), "adjusted_p": score}


def _load(conn):
    rows = {}
    for table in TABLES.values():
        for key, term, ts, evidence in conn.execute(f"SELECT keyword,term,first_ts,evidence FROM {table}"):
            rows[key, term] = json.loads(evidence) | {"first_ts": ts}
    return rows


def _build(works, keywords, old, now):
    # Deduplicate copied titles and reappearances. Never invent authors for missing IDs.
    authors, titles, docs = {}, set(), []
    focus = defaultdict(set)
    supports = defaultdict(dict)
    vocabulary = set()
    for bv, author, raw, stamp in works:
        text = normalize(raw)
        authors.setdefault(author, stamp)
        if text in titles:
            continue
        titles.add(text)
        words = extract(text)
        vocabulary.update(words)
        docs.append((author, text))
        for key in keywords:
            if not is_ai(text, [key]):
                continue
            focus[key].add(author)
            for word in words:
                if word in key or word.startswith(key+" "):
                    continue
                supports[key, word][author] = (bv, raw, stamp)
    # Copied titles do not add an author to the statistical denominator either.
    authors = {author: authors[author] for author, _ in docs}
    active = {pair for pair, people in supports.items() if len(people) >= 2}
    active.update(pair for pair, row in old.items()
                  if pair[0] in keywords and row["last_seen"] > now-WINDOW)
    wanted = {word for _, word in active}
    postings = defaultdict(set)
    for author, text in docs:
        for word in wanted.intersection(extract(text)):
            postings[word].add(author)
    result = {}
    tests = max(1, len(vocabulary))
    for key, word in sorted(active):
        pair = key, word
        people = supports[pair]
        previous = old.get(pair, {})
        row = previous | {"current": _stats(authors, focus[key], postings[word], people, tests),
                          "first_ts": previous.get("first_ts", now),
                          "last_seen": max((item[2] for item in people.values()),
                                           default=previous.get("last_seen", now))}
        if people:
            row["examples"] = [{"work_id": bv, "title": title, "observed_at": stamp}
                               for bv, title, stamp in list(people.values())[-3:][::-1]]
        if not row.get("qualified_at") and row["current"]["adjusted_p"] <= ALPHA:
            row.update(qualified_at=now, discovery=row["current"])
        result[pair] = row

    # Freeze the discovery boundary. Only first-time authors after that cutoff can validate.
    families = defaultdict(list)
    for pair, row in result.items():
        if row.get("qualified_at"):
            families[pair[0], row["qualified_at"]].append(pair)
    for (key, cutoff), pairs in families.items():
        fresh = {a for a, seen in authors.items() if seen >= cutoff+DAY}
        for pair in pairs:
            row = result[pair]
            if row.get("verified_at"):
                continue
            follow = _stats(fresh, focus[key] & fresh, postings[pair[1]] & fresh,
                            supports[pair].keys() & fresh, len(pairs))
            row["follow_up"] = follow
            if follow["adjusted_p"] <= ALPHA and row["current"]["adjusted_p"] <= ALPHA:
                row["verified_at"] = now
    return result


def collect(db, now):
    """Consume only the just-published batch. Do not replay old snapshots on install or read."""
    with db.connect() as conn:
        state = conn.execute("SELECT ts,stats FROM bili_term_state WHERE id=1").fetchone()
        if state and state[0] >= now:
            return
        source = conn.execute("SELECT items FROM bili_reference WHERE ts=?", (now,)).fetchone()
        if not source:
            return
        payload = json.loads(source[0])
        chart = [v for v in payload["videos"] if ranked_video(v) and valid_id("B站", v["id"])]
        if not chart:
            return
        keywords = {normalize(word) for words, platforms in conn.execute(
            "SELECT keywords_json,platforms_json FROM topics WHERE status='active'")
            if "B站" in json.loads(platforms) for word in json.loads(words) if normalize(word)}
        old = _load(conn)
        works = list(conn.execute("""SELECT bv,creator,title,first_ts FROM bili_term_works
                                     WHERE first_ts>? ORDER BY first_ts,bv""", (now-WINDOW,)))
    seen = {row[0] for row in works}
    added = sorted((v["id"], v["creator"], v["title"], now) for v in chart
                   if v.get("creator") and v["id"] not in seen)
    works.extend(added)
    prior = json.loads(state[1]) if state else {}
    stats = {"started_at": prior.get("started_at", now), "observed": len(chart),
             "missing_author": sum(not v.get("creator") for v in chart),
             "new_works": len(added), "works": len(works), "keywords": sorted(keywords),
             "authors": len({row[1] for row in works}),
             "batches": prior.get("batches", 0)+1}
    result = _build(works, keywords, old, now)
    with db.connect(write=True) as conn:
        if conn.execute("SELECT 1 FROM bili_term_state WHERE ts>=?", (now,)).fetchone():
            return
        conn.execute("DELETE FROM bili_term_works WHERE first_ts<=?", (now-WINDOW,))
        conn.executemany("INSERT OR IGNORE INTO bili_term_works VALUES(?,?,?,?)", added)
        # Move terms atomically. No reader can see a row in both stages.
        for pair, previous in old.items():
            if pair not in result and pair[0] not in keywords and previous["last_seen"] > now-WINDOW:
                continue
            if pair not in result or previous.get("verified_at") != result[pair].get("verified_at"):
                table = TABLES["verified" if previous.get("verified_at") else "candidates"]
                conn.execute(f"DELETE FROM {table} WHERE keyword=? AND term=?", pair)
        for pair, row in result.items():
            if row == old.get(pair):
                continue
            data = (*pair, row["first_ts"], json.dumps(row, ensure_ascii=False))
            if row.get("verified_at"):
                conn.execute("INSERT OR REPLACE INTO bili_term_verified VALUES(?,?,?,?,?)",
                             (*data, row["verified_at"]))
            else:
                conn.execute("INSERT OR REPLACE INTO bili_term_candidates VALUES(?,?,?,?)", data)
        conn.execute("INSERT OR REPLACE INTO bili_term_state VALUES(1,?,?)",
                     (now, json.dumps(stats, ensure_ascii=False)))


def read(conn, keyword="", term="", limit=20, offset=0):
    state = conn.execute("SELECT ts,stats FROM bili_term_state WHERE id=1").fetchone()
    result = {"platform": "B站", "as_of": state[0] if state else None,
              "coverage": json.loads(state[1]) if state else None, "window_days": WINDOW//DAY,
              "affects_ranking": False, "limit": limit, "offset": offset, "counts": {}}
    where, params = [], []
    for field, value in (("keyword", keyword), ("term", term)):
        if normalize(value):
            where.append(f"{field}=?" if field == "keyword" else "instr(term,?)>0")
            query = normalize(value)
            if field == "term" and re.fullmatch(r"(?:[a-z]+[ -]*[0-9.]+|[0-9.]+[ -]*[a-z]+)", query):
                query = next((word for word in extract(query) if " " in word), query)
            params.append(query)
    condition = " WHERE "+" AND ".join(where) if where else ""
    for group, table in TABLES.items():
        result["counts"][group] = conn.execute(f"SELECT count(*) FROM {table}"+condition, params).fetchone()[0]
        rows = conn.execute(f"""SELECT keyword,term,evidence FROM {table}{condition}
            ORDER BY json_extract(evidence,'$.current.adjusted_p'),
                     json_extract(evidence,'$.current.support') DESC, keyword, term LIMIT ? OFFSET ?""",
                            [*params, limit, offset])
        result[group] = [json.loads(raw) | {"keyword": key, "term": word} for key, word, raw in rows]
    return result
