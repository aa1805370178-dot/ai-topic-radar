"""Deterministic traffic dynamics and creator baselines for topic and cluster summaries."""
import math
from collections import Counter, defaultdict
from statistics import median

from .db import DAY, HOUR

SPIKE_HOURS, SPIKE_BASELINE_HOURS = 2, 6
LIFECYCLE_LABELS = {"emerging": "萌芽期", "exploding": "爆发期", "peaking": "高峰／分化期",
                    "declining": "衰退期", "dormant": "低活跃／沉寂期"}
SATURATION_LABELS = {"undersupplied": "红利期", "balanced": "平衡", "saturating": "趋于饱和",
                     "insufficient_data": "基线不足"}
TRAFFIC_COUNTERS = ("engagement", "views")
COMPARISON_HOURS = {"24h": 6, "7d": 24, "30d": 72, "all": 168}


def author_key(work):
    for value in (work.get("author_id"), work.get("author")):
        author = str(value or "").strip()
        if author.strip("* "):
            return work["platform"], author
    return None


def growth_rate(recent, prior):
    return (recent - prior) / prior if recent is not None and prior else None


def lifecycle(metrics):
    acceleration = metrics["traffic_acceleration"]
    growth = metrics["engagement_growth_rate"]
    traffic = metrics["delta_engagement_per_hour"] or metrics["delta_views_per_hour"] or 0
    if growth is None and metrics["view_growth_rate"] is not None:
        acceleration, growth = metrics["view_acceleration"], metrics["view_growth_rate"]
    velocity = metrics["recent_supply_velocity"]
    authors = metrics["unique_author_growth"]
    spread = metrics["cross_platform_spread_rate"]
    supply = metrics["content_supply_growth_rate"]
    spike = metrics["spike_ratio"]
    if growth is not None and growth <= -.25 and (spike is None or spike < 1.5):
        stage, rule = "declining", "流量较前窗下降"
    elif not traffic and not velocity and not authors and not metrics["new_works_velocity"]:
        stage, rule = "dormant", "近期作品与流量信号稀少"
    elif (acceleration is not None and acceleration > 0 and growth is not None and growth >= .5 and authors >= 2
          and (spread >= .5 or (supply is not None and supply >= .25) or (spike is not None and spike >= 1.5))):
        stage, rule = "exploding", "流量加速，独立作者扩散"
    elif not traffic or growth is None or (growth >= .25 and authors > 0):
        stage, rule = "emerging", "新增活动出现，扩散仍在积累"
    else:
        stage, rule = "peaking", "流量保持活跃，变化趋缓"
    def shown(value, spec):
        return "暂无" if value is None else format(value, spec)

    reason = (f"{rule}。全窗新增 {metrics['new_works_velocity']:.2f} 件/h，"
              f"近期 {velocity:.2f} 件/h，互动加速 {shown(metrics['traffic_acceleration'], '+.2f')}，"
              f"播放加速 {shown(metrics['view_acceleration'], '+.2f')}，新作者 {authors} 位，"
              f"平台覆盖 {spread:.0%}，供给变化 {shown(supply, '+.0%')}，突增 {shown(spike, '.2f')} 倍。")
    return {"lifecycle_stage": stage, "lifecycle_label": LIFECYCLE_LABELS[stage], "lifecycle_reason": reason}


def measured_rates(buckets, lower, upper):
    """Average each counter over its observed hourly buckets for creator comparisons."""
    totals, coverage = Counter(), Counter()
    for ts, deltas in buckets.items():
        if lower <= ts < upper:
            for metric in TRAFFIC_COUNTERS:
                if metric in deltas:
                    totals[metric] += deltas[metric]
                    coverage[metric] += 1
    return {metric: totals[metric] / coverage[metric] for metric in coverage}


def top_quintile(scores):
    """Exclude high values at or above the top-quintile cutoff. Keep median ties together."""
    if len(scores) < 2:
        return set()
    values = sorted(scores.values())
    cutoff = values[-math.ceil(len(values) / 5)]
    middle = median(values)
    return {author for author, value in scores.items() if value >= cutoff and value > middle}


class TopicDynamics:
    """One observation window and matched platform baselines for a topic and its subtopics."""

    def __init__(self, conn, topic, period, now):
        from .analytics import RANGES, bucket_at, work_buckets

        self.period, self.now = period, now
        self.platforms = tuple(dict.fromkeys(topic["platforms"]))
        self.end = bucket_at(now, HOUR)
        self.hours = COMPARISON_HOURS[period]
        self.split = self.end - self.hours * HOUR
        self.start = self.split - self.hours * HOUR
        self.lower = self.end - RANGES[period]
        if period == "all":
            first = conn.execute("SELECT MIN(added_at) FROM topic_works WHERE topic_id=?", (topic["id"],)).fetchone()[0]
            self.lower = bucket_at(first, HOUR) if first is not None and first < self.end else self.end - HOUR
        self.baseline_start = self.split - 30 * DAY
        lower = min(self.lower, self.start, self.baseline_start)
        self.histories = {(work["platform"], work["work_id"]): (work, totals, growth)
                          for work, totals, growth in work_buckets(
                              conn, topic, self.platforms, HOUR, lower, self.end, observed_through=now,
                              include_creators=True)}
        self.profiles, self.platform_baselines, self.large_authors = {}, {}, {}
        self._creator_baselines()

    def _creator_baselines(self):
        platform_levels, author_levels = defaultdict(list), defaultdict(lambda: defaultdict(list))
        followers, historical_works = {}, Counter()
        for key, (work, totals, deltas) in self.histories.items():
            author = author_key(work)
            recent = measured_rates(deltas, self.split, self.end)
            historical = measured_rates(deltas, self.baseline_start, self.split)
            self.profiles[key] = author, recent
            if author and work["follower_count"] is not None:
                followers[author] = max(work["follower_count"], followers.get(author, 0))
            if author and (historical or any(self.baseline_start <= ts < self.split and row.get("engagement")
                                            is not None for ts, row in totals.items())
                           or self.baseline_start <= (work["published"] or work["added_at"]) < self.split):
                historical_works[author] += 1
            for metric, value in historical.items():
                platform_levels[key[0], metric].append(value)
                if author:
                    author_levels[key[0], metric][author].append(value)
        self.platform_baselines = {key: median(values) for key, values in platform_levels.items()}
        for platform in self.platforms:
            known = {author: value for author, value in followers.items() if author[0] == platform}
            follower_tier = top_quintile(known)
            output_tier = top_quintile({author: count for author, count in historical_works.items()
                                        if author[0] == platform})
            for metric in TRAFFIC_COUNTERS:
                historic = author_levels[platform, metric]
                performance_tier = top_quintile({author: median(values) for author, values in historic.items()})
                self.large_authors[platform, metric] = ((performance_tier | output_tier) - known.keys()
                                                        if len(known) >= 2 else performance_tier | output_tier)
                if len(known) >= 2:
                    self.large_authors[platform, metric].update(follower_tier)

    def creator_metrics(self, keys):
        candidates = defaultdict(lambda: defaultdict(list))
        for key in keys:
            author, rates = self.profiles[key]
            if author is None:
                continue
            for metric, rate in rates.items():
                cohort = key[0], metric
                if author not in self.large_authors[cohort]:
                    candidates[cohort][author].append(rate)
        results = {}
        by_platform = {}
        for platform in self.platforms:
            values = {}
            for metric in TRAFFIC_COUNTERS:
                cohort = platform, metric
                baseline = self.platform_baselines.get(cohort)
                authors = candidates.get(cohort, {})
                typical = median(median(rates) for rates in authors.values()) if authors else None
                ratio = typical / baseline if typical is not None and baseline else None
                values[metric] = {"ratio": ratio, "small_author_median": typical,
                                  "baseline_median": baseline, "sample_authors": len(authors)}
            by_platform[platform] = values
        for metric in TRAFFIC_COUNTERS:
            platform = max(self.platforms, key=lambda name: (by_platform[name][metric]["ratio"] is not None,
                                                            by_platform[name][metric]["sample_authors"]),
                           default=None)
            sample = by_platform[platform][metric] if platform is not None else {}
            results.update({f"small_author_excess_{metric}_ratio": sample.get("ratio"),
                            f"small_author_median_{metric}": sample.get("small_author_median"),
                            f"baseline_median_{metric}": sample.get("baseline_median"),
                            f"small_author_{metric}_platform": platform if sample.get("sample_authors") else None})
        results["small_author_by_platform"] = by_platform
        return results

    @staticmethod
    def comparable(recent, prior, metric, per_work=False):
        # Restrict changes to platforms where this counter was measured in both windows.
        platforms = [platform for platform in recent.keys() & prior.keys()
                     if recent[platform][metric] and prior[platform][metric]]
        if not platforms:
            return None, None
        output = []
        for window in (recent, prior):
            values = [value for platform in sorted(platforms) for value in window[platform][metric]]
            output.append(sum(values) / len(values) if per_work else sum(values))
        return tuple(output)

    def traffic_rates(self, recent, prior):
        rates = {}
        for metric in TRAFFIC_COUNTERS:
            values = [value for counters in recent.values() for value in counters[metric]]
            measured, baseline = self.comparable(recent, prior, metric)
            name = "view" if metric == "views" else metric
            rates[f"delta_{metric}_per_hour"] = sum(values) / self.hours if values else None
            rates[f"{name}_growth_rate"] = growth_rate(measured, baseline)
            acceleration = "traffic_acceleration" if metric == "engagement" else "view_acceleration"
            rates[acceleration] = (measured - baseline) / self.hours if baseline is not None else None
        return rates

    def metrics(self, keys=None):
        keys = self.histories if keys is None else (self.histories.keys() & set(keys))
        supply, platforms = Counter(), Counter()
        authors, recent_authors, prior_authors = set(), set(), set()
        traffic = [defaultdict(lambda: defaultdict(list)) for _ in range(4)]
        spike_split = self.end - SPIKE_HOURS * HOUR
        windows = ((self.split, self.end), (self.start, self.split), (spike_split, self.end),
                   (spike_split - SPIKE_BASELINE_HOURS * HOUR, spike_split))
        for key in sorted(keys):
            work, totals, growth = self.histories[key]
            platform, author = key[0], self.profiles[key][0]
            published = work["published"]
            entered = published if 0 < published <= self.now else work["added_at"]
            if not published and (work["source"] == "legacy_import" or (work["pinned"] and not totals)):
                entered = -1
            if self.lower <= entered < self.end:
                supply["active"] += 1
            if self.start <= entered < self.end:
                supply["recent" if entered >= self.split else "prior"] += 1

            activity = {ts for ts, values in totals.items() if any(value is not None for value in values.values())}
            activity.update(growth)
            if entered < self.end:
                activity.add(entered)
            last = max(activity, default=-1)
            if self.lower <= last < self.end:
                platforms[platform] += 1
                if author:
                    authors.add(author)
            if author:
                if self.split <= last < self.end:
                    recent_authors.add(author)
                if any(self.start <= ts < self.split for ts in activity):
                    prior_authors.add(author)
            changes = [Counter() for _ in windows]
            for ts, values in growth.items():
                for (lower, upper), change in zip(windows, changes):
                    if lower <= ts < upper:
                        for metric in TRAFFIC_COUNTERS:
                            if metric in values:
                                change[metric] += values[metric]
            for window, change in zip(traffic, changes):
                for metric, value in change.items():
                    window[platform][metric].append(value)

        recent, prior, spike_recent, spike_prior = traffic
        rates = self.traffic_rates(recent, prior)
        spike_now, spike_base = self.comparable(spike_recent, spike_prior, "engagement")
        if spike_base is None:
            spike_now, spike_base = self.comparable(spike_recent, spike_prior, "views")
        spike = (spike_now / SPIKE_HOURS) / (spike_base / SPIKE_BASELINE_HOURS) if spike_base else None
        recent_supply, prior_supply = supply["recent"] / self.hours, supply["prior"] / self.hours
        supply_growth = growth_rate(supply["recent"], supply["prior"])
        demand_basis = "engagement" if rates["engagement_growth_rate"] is not None else "views"
        demand_growth = rates["engagement_growth_rate"] if demand_basis == "engagement" else rates["view_growth_rate"]
        per_work = growth_rate(*self.comparable(recent, prior, demand_basis, per_work=True))
        if supply_growth is None or demand_growth is None or per_work is None:
            saturation = "insufficient_data"
        elif supply_growth >= .25 and per_work <= -.10:
            saturation = "saturating"
        elif demand_growth > 0 and demand_growth - supply_growth >= .15 and per_work >= 0:
            saturation = "undersupplied"
        else:
            saturation = "balanced"

        new_authors = len(recent_authors - prior_authors)
        population = platforms.total()
        shares = [count / population for count in platforms.values()]
        configured = len(self.platforms)
        metrics = rates | {
            "new_works_velocity": supply["active"] / max(1, (self.end - self.lower) / HOUR),
            "new_works": supply["active"],
            "unique_author_growth": new_authors,
            "unique_author_growth_rate": new_authors / len(prior_authors) if prior_authors else None,
            "prior_unique_authors": len(prior_authors), "total_unique_authors": len(authors),
            "cross_platform_spread_rate": len(platforms) / configured if configured else 0.0,
            "non_leading_platform_share": 1 - max(shares) if shares else 0.0,
            "active_platforms": [platform for platform in self.platforms if platforms[platform]],
            "configured_platforms": list(self.platforms),
            "platform_work_counts": {platform: platforms[platform] for platform in self.platforms},
            "platform_traffic": {platform: self.traffic_rates({platform: recent[platform]},
                                                            {platform: prior[platform]})
                                 for platform in self.platforms},
            "recent_supply_velocity": recent_supply, "prior_supply_velocity": prior_supply,
            "content_supply_growth_rate": supply_growth, "spike_ratio": spike,
            "saturation_status": saturation, "saturation_label": SATURATION_LABELS[saturation],
            "demand_basis": demand_basis if demand_growth is not None else None,
            "per_work_traffic_growth_rate": per_work,
        } | self.creator_metrics(keys)
        metrics.update(lifecycle(metrics))
        return metrics | {"metadata": {
            "version": 1, "range": self.period, "observed_through": self.now,
            "window_start": self.lower, "window_end": self.end,
            "recent_start": self.split, "prior_start": self.start, "comparison_hours": self.hours,
            "spike_hours": SPIKE_HOURS, "spike_baseline_hours": SPIKE_BASELINE_HOURS,
            "windows": "Half-open UTC windows ending at the last complete hour. Valid counter pairs are prorated by elapsed time.",
            "supply": "Uses known publication time, otherwise topic linkage time. Undated legacy imports and unsampled manual pins are excluded.",
            "authors": "Platform-scoped author ID or author name. Recent active authors absent from the prior window divided by prior active authors.",
            "growth": "Fractional change on platforms with that counter measured in both windows. Acceleration is recent minus prior velocity.",
            "platform_balance": "Share of active works outside the leading platform by work count.",
            "creator_baseline": "Prior 30 days before recent_start. Per-work delta per observed hour; platform baseline is the median work.",
            "small_author_proxy": "Exclude the top quintile by follower count when at least two authors have follower metadata. For others, exclude the historical top quintile by author median hourly traffic or work count, keeping median ties. Compare the median of small-author medians against the same platform's work baseline.",
            "small_author_reference": "Per counter, prefer a positive platform baseline, then the most eligible authors; ties follow configured platform order.",
        }}



def creator_metrics_line(metrics):
    def show(key, spec=".2f"):
        value = metrics[key]
        return "暂无" if value is None else format(value, spec)

    platforms = "、".join(metrics["active_platforms"]) or "暂无"
    return (f"**{metrics['lifecycle_label']}** · {metrics['saturation_label']} · 新增 {show('new_works_velocity')} 件/h"
            f" · 播放 {show('delta_views_per_hour')} /h（{show('view_growth_rate', '+.1%')}）"
            f" · 互动 {show('delta_engagement_per_hour')} /h（{show('engagement_growth_rate', '+.1%')}）"
            f" · 加速 互动 {show('traffic_acceleration', '+.2f')} /h、播放 {show('view_acceleration', '+.2f')} /h"
            f" · 新作者 {metrics['unique_author_growth']} 位"
            f"（{show('unique_author_growth_rate', '.1%')}，全窗 {metrics['total_unique_authors']} 位）"
            f" · 跨平台 {show('cross_platform_spread_rate', '.0%')}（{platforms}，非领先占比 "
            f"{show('non_leading_platform_share', '.1%')}）"
            f" · 小作者相对基线 播放 {show('small_author_excess_views_ratio')} 倍、"
            f"互动 {show('small_author_excess_engagement_ratio')} 倍"
            f" · 供给 {show('content_supply_growth_rate', '+.1%')}"
            f"（{show('prior_supply_velocity')} → {show('recent_supply_velocity')} 件/h）")
