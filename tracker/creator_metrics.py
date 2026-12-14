"""Creator and lifecycle metrics for the latest two complete hours and preceding six."""
import math
from collections import Counter, defaultdict
from itertools import groupby
from statistics import median

from . import METRICS, engagement
from .db import DAY, HOUR

SPIKE_HOURS, SPIKE_BASELINE_HOURS = 2, 6
LIFECYCLE_LABELS = {"emerging": "萌芽期", "exploding": "爆发期", "peaking": "高峰期",
                    "saturated": "饱和期", "declining": "衰退期", "quiet": "平静期"}


def author_key(work):
    for value in (work.get("author_id"), work.get("author")):
        author = str(value or "").strip()
        if author.strip("* "):
            return work["platform"], author
    return None


def baseline_ratio(recent, prior):
    return recent / prior if recent is not None and prior else None


def lifecycle_stage(recent_traffic, prior_traffic, acceleration_ratio, works_velocity,
                    new_authors, dividend, supply_growth, saturation):
    """Evaluate the same ordered rules for each snapshot."""
    if supply_growth is not None and supply_growth >= 1.25 and saturation is not None and saturation >= .5:
        return "saturated", "供给提速且单作品流量跟不上"
    if acceleration_ratio is not None and acceleration_ratio <= -.25:
        return "declining", "流量速度较基线下降至少 25%"
    if not recent_traffic:
        if works_velocity or new_authors:
            return "emerging", "已有新作品或新作者，流量信号尚弱"
        return "quiet", "近期无新增作品或可观察的流量增长"
    if (not prior_traffic or (acceleration_ratio is not None and acceleration_ratio >= .5)) and (
            new_authors >= 2 or (dividend is not None and dividend > 1.5)):
        return "exploding", "流量加速或从零启动，且新作者扩散或小作者获得流量红利"
    if not prior_traffic and (works_velocity or new_authors):
        return "emerging", "近期出现新作品或新作者，流量基线仍在积累"
    return "peaking", "流量活跃，扩散与加速未达到爆发条件"


class TopicDynamics:
    def __init__(self, conn, topic, now):
        from .analytics import BASELINES, bucket_at, topic_max_gap

        self.traffic_scales = BASELINES
        self.end = bucket_at(now, HOUR)
        self.split = self.end - SPIKE_HOURS * HOUR
        self.start = self.split - SPIKE_BASELINE_HOURS * HOUR
        self.platforms = tuple(dict.fromkeys(topic["platforms"]))
        self.works = {(row["platform"], row["work_id"]): dict(row) for row in conn.execute("""
            SELECT w.platform,w.work_id,w.author,w.published,tw.added_at,s.author_id
            FROM topic_works tw JOIN tracked_works w USING(platform,work_id)
            LEFT JOIN work_semantic_metadata s USING(platform,work_id) WHERE tw.topic_id=?
            ORDER BY w.platform,w.work_id""", (topic["id"],)) if row["platform"] in self.platforms}
        self.recent, self.prior, self.platform_baselines, self.author_tiers = {}, {}, {}, {}
        if not self.works:
            return
        max_gap = topic_max_gap(topic)
        history_start = self.start - 30 * DAY
        slots = ",".join("?" for _ in self.platforms)
        points = conn.execute(f"""SELECT m.*,w.author,s.author_id FROM work_metrics m
            LEFT JOIN tracked_works w USING(platform,work_id)
            LEFT JOIN work_semantic_metadata s USING(platform,work_id)
            WHERE m.platform IN ({slots}) AND m.ts BETWEEN ? AND ? ORDER BY m.platform,m.work_id,m.ts""",
            (*self.platforms, min(history_start, self.start - max_gap), now))
        platform_rates, author_levels = defaultdict(list), defaultdict(list)
        for key, group in groupby(points, key=lambda row: (row["platform"], row["work_id"])):
            history = list(group)
            recent, prior = self._window_rates((p for p in history if p["ts"] >= self.start - max_gap), max_gap)
            if key in self.works:
                self.recent[key], self.prior[key] = recent, prior
            for basis, velocity in prior.items():
                platform_rates[key[0], basis].append(velocity)
            if author := author_key(dict(history[0])):
                levels = {}
                for row in history:
                    if history_start <= row["ts"] < self.start:
                        levels.update({field: row[field] for field in METRICS if row[field] is not None})
                for basis, value in (("views", levels.get("views")), ("engagement", engagement(levels))):
                    if value is not None:
                        author_levels[author, basis].append(value)
        self.platform_baselines = {key: median(rates) for key, rates in platform_rates.items()}
        platform_authors = defaultdict(dict)
        for (author, basis), levels in author_levels.items():
            if len(levels) >= 3:
                platform_authors[author[0], basis][author] = median(levels)
        # Calibrate the top quintile against platform peers with at least three historical works each.
        for (_, basis), authors in platform_authors.items():
            if len(authors) < 5:
                continue
            levels = sorted(authors.values())
            cutoff, middle = levels[-math.ceil(len(levels) / 5)], median(levels)
            for author, level in authors.items():
                self.author_tiers[author, basis] = level >= cutoff and level > middle

    def _window_rates(self, points, max_gap):
        from .analytics import counter_deltas

        recent, prior = Counter(), Counter()
        windows = ((recent, self.split, self.end, SPIKE_HOURS), (prior, self.start, self.split, SPIKE_BASELINE_HOURS))
        for metric, start, end, delta in counter_deltas(points, max_gap):
            for rates, lower, upper, hours in windows:
                seconds = min(end, upper) - max(start, lower)
                if seconds > 0:
                    # A valid pair of equal counter values is measured zero traffic.
                    rates[metric] += delta * seconds / (end - start) / hours
        return tuple({key: value for key, value in (("views", rates.get("views")), ("engagement", engagement(rates)))
                      if value is not None} for rates in (recent, prior))

    def _creator_dividend(self, authors, author_traffic):
        lead = max(author_traffic, key=lambda author: (author_traffic[author], author), default=None)
        for basis in ("views", "engagement"):
            comparable = [median(rates[basis]) / baseline for author, rates in authors.items()
                          if basis in rates and not self.author_tiers.get((author, basis), author == lead)
                          and (baseline := self.platform_baselines.get((author[0], basis)))]
            if comparable:
                return median(comparable), basis
        return None, None

    def metrics(self, keys=None):
        entries, authors, author_traffic = {}, defaultdict(lambda: defaultdict(list)), Counter()
        active, supply, traffic, playback = set(), Counter(), ([], []), ([], [])
        for key in self.works if keys is None else keys:
            work = self.works.get(key)
            if work is None:
                continue
            platform, author = work["platform"], author_key(work)
            entered = work["published"] or work["added_at"]
            if author is not None:
                entries[author] = min(entered, entries.get(author, entered))
            if self.start <= entered < self.end:
                supply[entered >= self.split] += 1
                if entered >= self.split:
                    active.add(platform)
            scale, view_weight, _ = self.traffic_scales[platform]
            for index, rates in enumerate((self.recent.get(key, {}), self.prior.get(key, {}))):
                if not rates:
                    continue
                velocity = (rates.get("engagement", 0) + view_weight * rates.get("views", 0)) / scale
                traffic[index].append(velocity)
                if "views" in rates:
                    playback[index].append(rates["views"])
                if index == 0:
                    if velocity > 0:
                        active.add(platform)
                    if author is not None:
                        author_traffic[author] += velocity
                        for basis, rate in rates.items():
                            authors[author][basis].append(rate)

        recent_authors = sum(self.split <= ts < self.end for ts in entries.values())
        prior_authors = sum(self.start <= ts < self.split for ts in entries.values())
        works_velocity = supply[True] / SPIKE_HOURS
        recent_traffic, prior_traffic = (sum(values) if values else None for values in traffic)
        views, prior_views = (sum(values) if values else None for values in playback)
        acceleration = recent_traffic - prior_traffic if recent_traffic is not None and prior_traffic is not None else None
        acceleration_ratio = baseline_ratio(acceleration, prior_traffic)
        supply_growth = baseline_ratio(works_velocity, supply[False] / SPIKE_BASELINE_HOURS)
        per_work_growth = baseline_ratio(*(sum(values) / len(values) if values else None for values in traffic))
        saturation = supply_growth - per_work_growth if supply_growth is not None and per_work_growth is not None else None
        dividend, basis = self._creator_dividend(authors, author_traffic)
        stage, reason = lifecycle_stage(recent_traffic, prior_traffic, acceleration_ratio, works_velocity,
                                        recent_authors, dividend, supply_growth, saturation)
        values = {"new_works_velocity": works_velocity, "views_growth_rate": views, "views_per_hour": views,
                  "views_growth_ratio": baseline_ratio(views, prior_views), "traffic_acceleration": acceleration,
                  "acceleration_ratio": acceleration_ratio, "new_authors_growth": recent_authors,
                  "author_growth_rate": baseline_ratio(recent_authors / SPIKE_HOURS, prior_authors / SPIKE_BASELINE_HOURS),
                  "cross_platform_spread": len(active) / len(self.platforms) if self.platforms else 0.0,
                  "small_creator_outperformance": dividend, "supply_growth_rate": supply_growth,
                  "supply_saturation_index": saturation}
        return {key: round(value, 4) if isinstance(value, float) else value for key, value in values.items()} | {
            "supply_recent_works": supply[True], "supply_baseline_works": supply[False],
            "active_platforms": [name for name in self.platforms if name in active],
            "active_platforms_count": len(active), "enabled_platforms_count": len(self.platforms),
            "outperformance_basis": basis, "lifecycle_stage": stage, "lifecycle_label": LIFECYCLE_LABELS[stage],
            "lifecycle_reason": reason, "window_end": self.end,
        }


def creator_metrics_line(metrics):
    def display(key, suffix="", *, spec=".4g"):
        value = metrics[key]
        return "—" if value is None else format(value, spec) + suffix

    basis = {"views": "（播放）", "engagement": "（互动）", None: ""}[metrics["outperformance_basis"]]
    platforms = "、".join(metrics["active_platforms"])
    spread = f"{metrics['active_platforms_count']}/{metrics['enabled_platforms_count']}"
    return (f"**{metrics['lifecycle_label']}** · 小作者超额倍数 {display('small_creator_outperformance', '×')}{basis}"
            f" · 饱和指数 {display('supply_saturation_index')}"
            f" · 流量加速度 {display('traffic_acceleration', spec='+.4g')}（{display('acceleration_ratio', spec='+.1%')}）"
            f" · 新增作者 {metrics['new_authors_growth']}（{display('author_growth_rate', '×')}）"
            f" · 跨平台 {spread}{f'（{platforms}）' if platforms else ''}"
            f" · 新增作品 {display('new_works_velocity', ' 件/小时')}"
            f" · 播放增速 {display('views_per_hour', '/小时')}（{display('views_growth_ratio', '×')}）"
            f" · 供给增长 {display('supply_growth_rate', '×')}")
