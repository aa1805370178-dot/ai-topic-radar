"""Append-only event identities and lineage. The existing cluster_id is the event_id."""
import json
from collections import Counter, defaultdict

from .db import HOUR


def snapshot(conn, topic_id, ts, model, states, signals, version="lineage-v2"):
    members = defaultdict(list)
    for cid, platform, key, sim in conn.execute("""SELECT cluster_id,platform,work_id,similarity
            FROM cluster_members WHERE topic_id=? AND cluster_id>0 ORDER BY platform,work_id""", (topic_id,)):
        members[cid].append((platform, key, round(sim, 5)))
    run = conn.execute("INSERT INTO event_runs(topic_id,ts,model,version) VALUES(?,?,?,?)",
                       (topic_id, ts, model, version)).lastrowid
    for cid, title, keywords, macro, prior in conn.execute("""SELECT cluster_id,display_title,keywords_json,
            macro_group,metrics_json FROM discovered_clusters WHERE topic_id=? AND status='active'""", (topic_id,)):
        metrics = signals.get(cid, {"legacy": json.loads(prior)})
        conn.execute("INSERT INTO event_snapshots VALUES (?,?,?,?,?,?,?,?)",
                     (run, cid, title, keywords, macro, json.dumps(members[cid], ensure_ascii=False),
                      json.dumps(metrics, ensure_ascii=False), states.get(cid, "baseline")))
    return run


def seed_history(conn):
    """Copy only still-observable pre-upgrade memberships, never reconstruct earlier ones."""
    for topic, ts, model in conn.execute("""SELECT topic_id,clustered_at,model_name FROM topic_cluster_state s
            WHERE NOT EXISTS(SELECT 1 FROM event_runs r WHERE r.topic_id=s.topic_id)""").fetchall():
        snapshot(conn, topic, ts, model, {}, {}, "legacy")


def continuity(shared, old_size, new_size, cosine):
    """Require evidence in both directions. Semantic similarity alone is a relation."""
    overlap = shared / max(1, min(old_size, new_size))
    jaccard = shared / max(1, old_size + new_size - shared)
    flow = shared >= 2 and overlap >= .4
    # At least one in eight members on each side. Small clusters may lose
    # a few members during sampling, so strong semantics relax the 40% test.
    coverage = shared / max(1, old_size, new_size)
    allowed = shared >= 2 and coverage >= .125 and (
        jaccard >= .5 or (flow and (cosine or 0.) >= .72) or (cosine or 0.) >= .88)
    return allowed, flow, jaccard


def align(conn, topic_id, groups, model, now):
    """One continuing ID per event. Secondary edges describe movement, not extra votes."""
    if not groups:
        return {}, []
    import numpy as np
    from scipy.optimize import linear_sum_assignment

    previous = conn.execute("SELECT MAX(run_id) FROM event_runs WHERE topic_id=?", (topic_id,)).fetchone()[0]
    old = conn.execute("""SELECT c.cluster_id,c.centroid,c.dim,c.model_name,s.members,s.run_id
        FROM discovered_clusters c JOIN event_snapshots s ON s.event_id=c.cluster_id
        WHERE c.topic_id=? AND (c.status='active' OR c.last_active>=?)
        AND s.run_id=(SELECT MAX(run_id) FROM event_snapshots WHERE event_id=c.cluster_id)
        ORDER BY c.cluster_id""", (topic_id, now - 72*HOUR)).fetchall()
    keys = [set(group["keys"]) for group in groups]
    offers, candidates = [], []
    for cid, blob, dim, old_model, raw, run in old:
        before = {(p, k) for p, k, _ in json.loads(raw)}
        vector = np.frombuffer(blob, dtype="<f4") if old_model == model else None
        for i, group in enumerate(groups):
            shared = len(keys[i] & before)
            cosine = None
            if vector is not None and dim == len(group["centroid"]):
                cosine = round(float(vector @ group["centroid"]), 6)
            similarity = cosine or 0.
            allowed, flow, jaccard = continuity(shared, len(before), len(keys[i]), cosine)
            edge = (run, cid, i, shared, cosine)
            if run != previous:
                # Dormant branches cannot displace a live one on semantic resemblance alone.
                if jaccard >= .6 and shared >= 2:
                    offers.append((1, -jaccard, -shared, cid, i, edge))
                continue
            if flow or jaccard >= .5 or similarity >= .8:
                candidates.append((edge, flow))
            if allowed:
                offers.append((0, -jaccard * (1 + max(0., similarity)), -shared, cid, i, edge))
    # Globally maximize continuity across competing branches. Live matches take priority.
    matched, used = {}, set()
    for dormant in (0, 1):
        options = {(cid, i): (-cost, edge) for phase, cost, _, cid, i, edge in offers
                   if phase == dormant and cid not in used and i not in matched}
        if not options:
            continue
        parents = sorted({cid for cid, _ in options})
        scores = np.zeros((len(parents), len(groups)))
        for row, cid in enumerate(parents):
            for i in range(len(groups)):
                scores[row, i] = options.get((cid, i), (0,))[0]
        for row, i in zip(*linear_sum_assignment(scores, maximize=True)):
            cid = parents[row]
            if (cid, i) in options:
                matched[int(i)] = cid
                used.add(cid)
                if dormant:
                    candidates.append((options[cid, i][1], False))
    outgoing = Counter(edge[1] for edge, flow in candidates if flow)
    incoming = Counter(edge[2] for edge, flow in candidates if flow)
    links = []
    for (run, cid, i, shared, cosine), flow in candidates:
        kinds = []
        if matched.get(i) == cid:
            kinds.append("continue" if run == previous else "revive")
        if flow and outgoing[cid] > 1:
            kinds.append("split")
        if flow and incoming[i] > 1:
            kinds.append("merge")
        if not kinds and (flow or (cosine or 0) >= .84):
            kinds.append("related")
        links.extend((run, cid, i, kind, shared, cosine) for kind in kinds)
    return matched, links


def save_history(conn, topic_id, now, model, groups, edges):
    from .platform_trends import snapshot_signals, observations

    end = now // HOUR * HOUR
    data = observations(conn, topic_id, None, end, 3 * HOUR)

    links, states, signals = [], {}, {}
    for before, parent, index, kind, shared, cosine in edges:
        child = groups[index]["id"]
        links.append((before, parent, child, kind, shared, cosine))
    incoming = defaultdict(set)
    for _, _, child, kind, _, _ in links:
        incoming[child].add(kind)
    for group in groups:
        cid = group["id"]
        states[cid] = next((kind for kind in ("merge", "split", "revive", "continue", "related")
                            if kind in incoming[cid]), "new")
        signals[cid] = snapshot_signals(group, data, end, states[cid])
    run = snapshot(conn, topic_id, now, model, states, signals)
    conn.executemany("INSERT INTO event_links VALUES(?,?,?,?,?,?,?)", [(run, *link) for link in links])


def identity_check(conn, run, cid):
    row = conn.execute("""SELECT l.shared,l.cosine,json_array_length(a.members),json_array_length(b.members)
        FROM event_links l JOIN event_snapshots a ON a.event_id=l.parent AND a.run_id=l.parent_run
        JOIN event_snapshots b ON b.event_id=l.child AND b.run_id=l.run_id
        WHERE l.run_id=? AND l.child=? AND l.kind='continue'""", (run, cid)).fetchone()
    if not row:
        return {}
    shared, cosine, parent, child = row
    allowed, _, j = continuity(shared, parent, child, cosine)
    return {"shared": shared, "parent_count": parent, "child_count": child, "jaccard": round(j, 4),
            "identity_check": "supported" if allowed else "weak_overlap"}


def history(conn, topic_id, event_id=None, limit=12, at=None, member_limit=10, offset=0):
    end = at if at is not None else 2**63 - 1
    query = """SELECT r.run_id,r.ts,r.version,s.* FROM event_runs r JOIN event_snapshots s USING(run_id)
               WHERE r.topic_id=? AND r.ts<=?"""
    args = [topic_id, end]
    if event_id is not None:
        query += " AND s.event_id=?"
        args.append(event_id)
    else:
        query += " AND r.run_id=(SELECT MAX(run_id) FROM event_runs WHERE topic_id=? AND ts<=?)"
        args.extend([topic_id, end])
    query += " ORDER BY r.ts DESC,r.run_id DESC,s.event_id LIMIT ?"
    snapshots, links = [], []
    for row in conn.execute(query, (*args, limit)):
        cid, run = row["event_id"], row["run_id"]
        members = json.loads(row["members"])
        snapshots.append({"event_id": cid, "run_id": run, "ts": row["ts"], "version": row["version"], "name": row["title"],
                          "state": row["state"], "macro_group": row["macro_group"],
                          "keywords": json.loads(row["keywords"]), "metrics": json.loads(row["metrics"]),
                          "member_count": len(members), "has_more": offset + member_limit < len(members),
                          "members": [{"platform": p, "work_id": key, "similarity": sim}
                                      for p, key, sim in members[offset:offset + member_limit]]})
        links.extend(dict(r) for r in conn.execute("""SELECT l.*,r.ts FROM event_links l JOIN event_runs r USING(run_id)
           WHERE r.topic_id=? AND r.ts<=? AND ((l.child=? AND l.run_id=?) OR (l.parent=? AND l.parent_run=?))
           ORDER BY l.run_id,l.parent,l.child,l.kind""", (topic_id, end, cid, run, cid, run)))
    unique = {(l["run_id"], l["parent"], l["child"], l["kind"]): l for l in links}
    for link in unique.values():
        if link["kind"] == "continue":
            link.update(identity_check(conn, link["run_id"], link["child"]))
    reviews = []
    for origin in snapshots:
        if event_id is None:
            break
        for platform, signal in origin["metrics"].get("platforms", {}).items():
            forecast = signal.get("forecast")
            if not forecast:
                continue
            due = forecast["end"]
            outcome = next((s for s in reversed(snapshots) if s["metrics"].get("window_end") == due), None)
            if not outcome:
                continue
            actual = outcome["metrics"]["platforms"].get(platform, {}).get("velocity")
            if actual is None:
                continue
            between = [link for link in unique.values()
                       if origin["run_id"] < link["run_id"] <= outcome["run_id"]]
            branched = any(link["kind"] in ("split", "merge", "revive") for link in between)
            weak = any(link.get("identity_check") == "weak_overlap" for link in between)
            reviews.append({"platform": platform, "from_run": origin["run_id"], "to_run": outcome["run_id"],
                            "forecast": forecast, "actual": actual, "branched": branched,
                            "weak_overlap": weak,
                            "absolute_error": None if branched or weak else round(abs(actual-forecast["velocity"]), 3)})
    latest = conn.execute("""SELECT run_id,ts FROM event_runs WHERE topic_id=? AND ts<=?
        ORDER BY ts DESC,run_id DESC LIMIT 1""", (topic_id, end)).fetchone()
    active = snapshots[0]["run_id"] == latest["run_id"] if event_id and snapshots else None
    return {"topic_id": topic_id, "event_id": event_id, "snapshots": snapshots,
            "active": active, "last_run_at": latest["ts"] if latest else None,
            "links": list(unique.values()), "forecast_review": reviews}
