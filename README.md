# AI Topic Radar

**English** | [简体中文](README.zh-CN.md)

> **Disclaimer Summary**
>
> - **This project provides a local data visualization and statistical analysis framework for personal academic and technical research only.**
> - **It does not bundle, supply, or store third-party platform credentials, anti-scraping bypasses, or raw platform datasets.**
> - **Users must comply with each platform's Terms of Service and `robots.txt`, using only personally authorized credentials for low-frequency testing. Commercial data resale, high-frequency scraping, and privacy violations are strictly prohibited.**
> - **Users bear full responsibility for any account restrictions or legal consequences. Rights-holder takedown or adapter removal requests are handled promptly.**
>
> Rights-holder notices: <aa1805370178@gmail.com> · Community QQ Group: `426652308`
>
> [Full Disclaimer (ZH)](DISCLAIMER.md) · [MIT License](LICENSE)

**AI Topic Radar** is a local-first, **evidence-first**, Agent-ready multi-platform trend tracker and time-series workbench. It currently tracks **Bilibili, Weibo, Douyin, and Xiaohongshu** in a local SQLite database—giving you long-horizon curves (`24h` / `7d` / `30d` / `all`), verifiable work-level evidence, local semantic clustering, and native integrations for **MCP, Claude Code, Codex, Antigravity, DeepSeek Harness (DSH), Gemini CLI, and WorkBuddy**.

- **Local Dashboard (`127.0.0.1:8765`)**: Inspect category shares, board changes, topic rankings, work-level playback velocity, and export Markdown summaries—zero cloud database required.
- **Evidence-First v3.0.0 Architecture**: Every topic hit traces back to exact works, boards, native tags, and timestamps. Unsupervised clustering discovers related subtopics and reference groups, without silently rewriting topic scope or rank.
- **Zero-Cost Local Semantic Engine**: Automatically uses `Qwen/Qwen3-Embedding-0.6B` (GPU FP16) when CUDA is available, or falls back to `BAAI/bge-small-zh-v1.5` (CPU via FastEmbed, no PyTorch required).
- **Agent-Native 4-Layer Drill-Down + BYOD**: Plug any MCP/CLI/REST Agent into the same SQLite memory, or push your own compliant data sources via `POST /api/topics/{id}/ingest`.

---

## Why Evidence-First (What's New in v3.0.0)

In trend tracking, relying purely on unsupervised clustering to define topic scope breaks down fast:

| Limitation of Pure Clustering | Practical Impact | v3.0.0 Approach |
| --- | --- | --- |
| One video spans multiple themes (e.g., LLM + benchmark + animation) | Assigning it to the single nearest cluster drops other angles; naive double-counting inflates totals | Union recall across title + exact native tags (deduplicated by `BV`), intersection filtering via `facet` |
| Brand-new releases often start as singletons | Singletons fall into density-clustering noise and disappear from rankings | Keep matched works directly in the feed; explicitly report why a rank cannot be estimated when samples are sparse |
| New items change hierarchical merge order | Tracking cluster IDs across rounds mistakes membership churn for traffic surges | Compare rank & views/hour strictly on **same board + same work**; maintain separate persistent IDs for public groups vs. subscribed events |
| Title similarity ≠ event equivalence ≠ click attribution | Semantic proximity cannot prove why viewers clicked | Record `title_only` / `both` / `tag_only`, platform `topic_id`, `mission_id`, and observation timestamps separately |

In an audited v2 replay (`1,380` samples, `21` hits, `50` stratified 80% subsamples), single-cluster projection swung between **rank #2 and #9**, while hit-preserving reference de-weighting stayed stable. v3 keeps unsupervised clustering where it shines—discovering similar videos, organizing reference groups, and tracking subscribed event lineage—while grounding topic scope and velocity in auditable evidence.

### Key v3.0.0 Capabilities

- **Decoupled Board Sampling & Work Revisits**: Dashboard, scheduler, and CLI share one SQLite-coordinated Bilibili board pull (guest browser session first, public HTTP fallback) with partial-result preservation and independent work revisits.
- **Title + Native Tag Inverted Index**: Search public boards by `keyword` and exact native-tag `facet` without re-clustering (`radar_platform_trends`).
- **Dynamic Statistical Term Lexicon (`B站动态知识词库`)**: Learns co-occurring terms strictly from newly collected hourly board snapshots (30-day window, deduplicated by `BV` and author). Candidates must pass a one-sided **Fisher's exact test + Bonferroni correction (≤ 0.05)**, then pass an independent **24-hour holdout validation** on newly appearing authors before promotion. Verified terms never auto-mutate tags, subscriptions, or ranks.
- **8 Creator Dynamics + Resonance vs. Single-Hit Detection**: Distinguishes multi-author group resonance from single-video spikes across `24h` / `7d` / `30d` / `all` windows, tracking velocity, acceleration, breadth, diffusion, concentration, novelty, persistence, and supply saturation.

---

## Architecture & BYOD Ingestion

AI Topic Radar decouples **collection** from **long-term storage and analysis**. Built-in adapters handle supported boards and revisits, and you can feed any compliant external source (official open APIs, public board mirrors, self-hosted collectors, or upstream MCP tools) into the same SQLite time-series engine:

```text
[Built-in Adapters / External APIs / Public Mirrors / Upstream Agent Tools]
                                    │
                                    ▼
   [POST /api/topics/{id}/ingest  or  radar_ingest_metrics (MCP / DSH)]
                                    │
                                    ▼
 [Local SQLite: works, counters, board snapshots, tag evidence, audit logs]
                                    │
                                    ▼
 [Web Dashboard · Local Semantic Clustering · Agent 4-Layer Drill-Down]
```

**4-Stage Workflow**: `① Multi-platform Collection` → `② Local Semantic Cleaning` → `③ Dynamics & Resonance Analysis` → `④ 4-Layer Agent Drill-Down`.

---

## Quick Start

### Option A: Windows One-Click Installer

Download or build `dist/热点雷达-一键安装-x64.exe` (bundles Python 3.13 + core dependencies, installs to `%LOCALAPPDATA%\TopicRadar`, preserves existing data on upgrade). To build from source on Windows x64:

```powershell
py -3.13 package_windows.py
```

### Option B: Run from Source (Windows / macOS / Linux)

Requires **Python 3.11+** and a modern browser.

**Windows PowerShell**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\start_dashboard.ps1
```

**macOS / Linux**

```bash
bash install.sh
bash start_dashboard.sh
```

Open `http://127.0.0.1:8765` in your browser. Use `RADAR_PYTHON` to point to a custom Python 3.11+ interpreter (an existing `.venv` takes priority).

### Optional: Local Semantic Clustering (CPU / GPU)

```powershell
# CPU mode (FastEmbed + BAAI/bge-small-zh-v1.5, no PyTorch needed)
python -m pip install -r requirements-cluster.txt
python radar_cli.py cluster --topic-id 1

# GPU mode (install CUDA PyTorch first, then Qwen/Qwen3-Embedding-0.6B FP16)
python -m pip install -r requirements-gpu.txt
python radar_cli.py doctor --probe gpu
```

### Optional: Background Hourly Scheduling

Keep collecting even when the browser dashboard is closed:

| Action | Windows PowerShell | macOS / Linux |
| --- | --- | --- |
| Register / update | `.\setup_schedule.ps1` | `bash setup_schedule.sh` |
| Run check immediately | `.\setup_schedule.ps1 -RunNow` | `bash setup_schedule.sh --run-now` |
| Inspect status | `.\setup_schedule.ps1 -Status` | `bash setup_schedule.sh --status` |

---

## 3-Tier Installation & Agent Integration

| Tier | Requirements | Capabilities |
| --- | --- | --- |
| **L1 Base Workbench** | Python 3.11+ & browser | Zero AI dependencies. Sampling, curves, board flow, rankings, and Markdown export. |
| **L2 One-Click Deep Analysis** | Any local logged-in Agent CLI (`agy`, `codex`, `claude`, `dsh`, `codebuddy`, or custom stdin→stdout CLI) | Run deep verification reports right inside the dashboard, or click **Copy Analysis Prompt** for any web AI. |
| **L3 Agent Ecosystem** | MCP / Skill / DSH client | Connect via stdio MCP (`python -m tracker.mcp_server`), `SKILL.md`, native DSH plugin, CLI JSON, or local REST API. |

### 4-Layer Agent Drill-Down

Agents traverse from macro trend overview down to hourly work-level deltas before verifying primary sources:

| Layer | MCP / DSH Tool | CLI (`python radar_cli.py ...`) | REST (`http://127.0.0.1:8765`) |
| --- | --- | --- | --- |
| 1 · Overview | `radar_agent_summary(topic_id=1, period="24h")` | `agent-summary --topic-id 1 --range 24h` | `/api/agent/summary?topic_id=1&range=24h` |
| 2 · Subtopic Ranks | `radar_topic_clusters(topic_id=1, period="24h", platform="微博", sort="resonance")` | `clusters --topic-id 1 --platform 微博 --sort resonance` | `/api/topics/1/clusters?range=24h&platform=微博&sort=resonance` |
| 3 · Cluster Works | `radar_cluster_works(topic_id=1, cluster_id=42, range="24h", platform="微博")` | `cluster-works --topic-id 1 --cluster-id 42 --platform 微博` | `/api/topics/1/clusters/42/works?range=24h&platform=微博` |
| 4 · Work Hourly Deltas | `radar_work_history(platform="微博", work_id="ID", range="24h")` | `work-history --platform 微博 --work-id ID --range 24h` | `/api/works/微博/ID/history?range=24h` |

**v3 Public Board & Evidence Tools (MCP / REST)**:
- `radar_platform_trends(platform="B站", keyword="GPT", facet="跑分")` — query rising/new entries on public boards (omit `keyword`/`facet` for full board; pass `topic_id` for subscribed event trends).
- `radar_bili_topics(bv="BV19RC1z5EYf")` / `radar_bili_topics(platform_topic_id=3957)` — inspect platform topics, ordinary tags, mission IDs, and local topic history.
- `radar_bili_terms(keyword="GPT")` — inspect candidate and holdout-verified co-occurring terms.
- `radar_event_history(topic_id=1, event_id=42)` — inspect event snapshots, split/merge lineage, and 3-hour forecast reviews.

### Supported Clients

| Client | Quick Setup |
| --- | --- |
| **Claude Code** | Activate `.venv`, launch `claude` from repo root, enable `.mcp.json` |
| **Codex CLI** | Add `[mcp_servers.ai-topic-radar]` in `config.toml` pointing to `.venv` Python |
| **Antigravity** | Add stdio MCP server (`python -m tracker.mcp_server`) or install staged plugin (`package_agent_plugin.py`) |
| **DeepSeek Harness (DSH)** | `dsh plugin --profile web add <abs-path-to-plugins/dsh-ai-topic-radar>` |
| **WorkBuddy / CodeBuddy** | Add custom MCP connector or run `codebuddy --mcp-config .mcp.json` |
| **Gemini CLI / OpenClaw / Others** | Configure stdio MCP, call `radar_cli.py`, or query local REST endpoints |

### BYOD Ingestion Example

```json
{
  "source": "my-collector",
  "works": [
    {"platform": "B站", "work_id": "BV1Ab411c7ZZ", "title": "AI Example Video", "views": 1200, "likes": 80}
  ]
}
```

```bash
curl http://127.0.0.1:8765/api/topics/1/ingest \
  -H "Content-Type: application/json" \
  --data-binary "@ingest.json"
```

---

## Platform Coverage & Data Hygiene

| Platform | Primary Public Board | Notes & Fallback |
| --- | --- | --- |
| **Bilibili** | Site-wide Top 100 + up to 14 partition boards (≤100 each) + hourly random new-post sample (≤150) | Guest browser session first, public HTTP fallback; login/guest popular feeds recorded separately for reference only |
| **Weibo** | Authorized source first, fallback to [60s mirror](https://github.com/vikiboss/60s) Top 50 | Mirror timestamps reflect local read time |
| **Douyin** | Open platform or public real-time hot words Top 50 | Falls back to public snapshot when expired |
| **Xiaohongshu** | [Public hot-search snapshot](https://github.com/solarhell/hot-search-crawler) | Typically Top 20; also serves as fallback for Weibo/Douyin |

All databases, encrypted/local credentials, logs, and isolated browser profiles stay inside `data/` (or `~/.ai-topic-radar/data/` when wheel-installed). APIs and logs strictly return masked credential status only.

---

## Documentation

The full manual and deep-dive engineering specs are currently maintained in Chinese:

- **[Full Chinese Manual (`README.zh-CN.md`)](README.zh-CN.md)** — Complete feature reference, board details, and UI walkthrough
- **[Architecture & v3 Migration (`DESIGN.md`)](DESIGN.md)** — Collection recovery, why v3 decoupled clustering from topic scope, and v2→v3 upgrade guide
- **[Knowledge Engineering & Board Index (`docs/BOARD_INDEX.md`)](docs/BOARD_INDEX.md)** — Inverted tag index, evidence boundaries, Fisher + 24h holdout term validation
- **[Ranking & Offline Replay (`docs/RANKING.md`)](docs/RANKING.md)** — Reference de-weighting, lineage-v2 event tracking, walk-forward & holdout audit CLIs
- **[Models & GPU Setup (`docs/MODELS.md`)](docs/MODELS.md)** — CPU/CUDA sizing, offline model caching, and troubleshooting
- **[Agent & MCP Setup (`docs/AGENT_SETUP.md`)](docs/AGENT_SETUP.md)** — Copy-paste configs for Claude Code, Codex, Antigravity, DSH, and BYOD schema
- **[Credentials Guide (`docs/CREDENTIALS.md`)](docs/CREDENTIALS.md)** — Optional login/cookie and open-platform configuration
- **[Sampling Capacity Notes (`docs/SAMPLING.md`)](docs/SAMPLING.md)** — Platform volume estimates and single-machine sampling budgets

---

## License & Contact

- **License**: [MIT License](LICENSE)
- **Community & Feedback (QQ Group)**: `426652308`
- **Rights-Holder / Takedown Contact**: <aa1805370178@gmail.com>
