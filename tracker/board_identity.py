"""Keep an immutable founding BV set. Representatives are display text only."""
import json
from collections import defaultdict
from hashlib import sha256

from .board_sources import ranked_video
from .sections import MAX_AGE


def group_snapshot(stamp, batch, previous=()):
    semantic = batch["semantic"]
    if "groups" in semantic:
        return semantic["groups"]
    model = semantic.get("model_name", "")
    units = defaultdict(set)
    for video in batch["videos"]:
        if ranked_video(video):
            name = semantic["mapping"].get(sha256(video["title"].encode()).hexdigest())
            if name:
                units[name].add(video["id"])
    units = {k: v for k, v in units.items() if len(v) >= 2}
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for i, old in enumerate(previous):
        if model != old["model"] or not 0 < stamp - old["ts"] <= MAX_AGE:
            continue
        members = set(old["members"])
        for name, keys in units.items():
            common = len(members & keys)
            if common >= 2 and 2 * common >= len(members | keys):
                incoming[name].append(i)
                outgoing[i].append(name)
    result = []
    for name, keys in sorted(units.items()):
        ids = sorted(keys)
        parents = incoming[name]
        old = previous[parents[0]] if len(parents) == 1 and len(outgoing[parents[0]]) == 1 else None
        if old and len(keys.intersection(old["core"])) >= 2:
            identity = {k: old[k] for k in ("group_id", "core", "first_seen")}
        else:
            code = json.dumps(["B站", stamp, model, ids]).encode()
            identity = {"group_id": "bv-" + sha256(code).hexdigest()[:20], "core": ids, "first_seen": stamp}
        result.append(identity | {"ts": stamp, "name": name, "members": ids, "model": model})
    return result


def previous_groups(conn, stamp):
    for ts, raw in conn.execute("SELECT ts,items FROM bili_reference WHERE ts>=? AND ts<? ORDER BY ts DESC",
                                (stamp - MAX_AGE, stamp)):
        data = json.loads(raw)
        if isinstance(data, dict) and "semantic" in data and any(ranked_video(v) for v in data["videos"]):
            return group_snapshot(ts, data)
    return []
