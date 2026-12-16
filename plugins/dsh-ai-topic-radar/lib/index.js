import { spawn } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { setTimeout as sleep } from 'node:timers/promises'

export const name = 'dsh-ai-topic-radar'
export const inject = ['tools', 'skills']

function registerSkill(ctx) {
  const bundled = new URL('../skills/ai-topic-radar/SKILL.md', import.meta.url)
  const source = existsSync(bundled) ? bundled : new URL('../../../skills/ai-topic-radar/SKILL.md', import.meta.url)
  const path = fileURLToPath(source)
  const raw = readFileSync(path, 'utf8').replaceAll('\r\n', '\n')
  const parts = /^---\n([\s\S]+?)\n---\n([\s\S]+)$/.exec(raw)
  const description = parts?.[1].match(/^description: (.+)$/m)?.[1]
  if (!description) throw new Error('Invalid Topic Radar skill metadata')
  ctx.skills.register({ name: 'ai-topic-radar', description, content: parts[2].trim(),
    source: 'bundled', provider: name, path,
    resourceBase: { kind: 'directory', path: fileURLToPath(new URL('.', source)) } })
}

const periods = ['24h', '7d', '30d', 'all']
const platforms = ['B站', '微博', '抖音', '小红书']
const metrics = ['normalized_index', 'delta_engagement', 'total_engagement',
  'delta_comments', 'delta_views', 'delta_likes', 'board_rank']
const topicId = { type: 'integer', minimum: 1, description: 'Local radar topic ID.' }
const options = values => ({ type: 'string', enum: values })
const platformList = { type: 'array', minItems: 1, maxItems: 4, items: options(platforms) }
const ingestInteger = { type: 'integer', minimum: 0, maximum: Number.MAX_SAFE_INTEGER }
const ingestFields = {
  platform: options(platforms),
  title: { type: 'string', minLength: 1 },
  url: { type: 'string', description: 'HTTP or HTTPS URL.' },
  ts: { ...ingestInteger, description: 'Observation time in Unix seconds. Defaults to the current time.' },
}
const workObservations = {
  type: 'array', maxItems: 200, items: {
    type: 'object', additionalProperties: false, required: ['platform', 'title'],
    anyOf: [{ required: ['work_id'] }, { required: ['url'] }],
    properties: {
      ...ingestFields,
      work_id: { type: 'string', minLength: 1, description: 'Can be omitted with a recognizable work URL.' },
      author: { type: 'string', default: '' },
      author_id: { type: 'string', maxLength: 160 },
      follower_count: ingestInteger,
      description: { type: 'string', maxLength: 1200 },
      tags: { type: 'array', maxItems: 20, items: { type: 'string', maxLength: 60 } },
      published: { ...ingestInteger, default: 0, description: 'Publication time in Unix seconds.' },
      views: ingestInteger, likes: ingestInteger, comments: ingestInteger, shares: ingestInteger,
      collects: ingestInteger, danmaku: ingestInteger,
      pin: { type: 'boolean', default: false },
    },
  },
}
const boardObservations = {
  type: 'array', maxItems: 200, items: {
    type: 'object', additionalProperties: false, required: ['platform', 'title', 'rank'],
    properties: {
      ...ingestFields,
      board: { type: 'string', default: '外部热榜' },
      rank: { ...ingestInteger, minimum: 1 },
      heat: ingestInteger,
    },
  },
}

function configOf(config) {
  const url = new URL(config.url ?? 'http://127.0.0.1:8765')
  if (url.protocol !== 'http:' || !['127.0.0.1', 'localhost'].includes(url.hostname) ||
      url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
    throw new Error('Radar URL must be a loopback HTTP origin.')
  }
  const startSeconds = config.startSeconds ?? 60
  if (!Number.isFinite(startSeconds) || startSeconds <= 0 || startSeconds > 600) {
    throw new Error('startSeconds must be greater than zero and at most 600.')
  }
  const defaultRange = config.defaultRange ?? '24h'
  if (!periods.includes(defaultRange)) throw new Error('Invalid defaultRange.')
  const startCommand = config.startCommand || null
  if (startCommand !== null && typeof startCommand !== 'string' &&
      !(Array.isArray(startCommand) && startCommand[0] && startCommand.every(part => typeof part === 'string'))) {
    throw new Error('startCommand must be a shell string or an executable and arguments array.')
  }
  return { url, startCommand, startCwd: config.startCwd || undefined, startSeconds, defaultRange }
}

function withCancellation(promise, signal) {
  if (!signal) return promise
  // The startup is shared. Abandon this caller without interrupting other tools.
  return new Promise((resolve, reject) => {
    const abort = () => reject(signal.reason)
    promise.then(resolve, reject).finally(() => signal.removeEventListener('abort', abort))
    if (signal.aborted) abort()
    else signal.addEventListener('abort', abort, { once: true })
  })
}

function localClient(config) {
  let startup

  async function ping(signal, timeout = 1500) {
    const probe = AbortSignal.timeout(timeout)
    const combined = signal ? AbortSignal.any([probe, signal]) : probe
    let response
    try {
      response = await fetch(new URL('/ping', config.url), { signal: combined, redirect: 'manual' })
    } catch {
      signal?.throwIfAborted()
      return false
    }
    const payload = response.ok ? await response.json().catch(() => null) : null
    signal?.throwIfAborted()
    if (payload?.ok === true && payload.service === 'ai-topic-radar') return true
    throw new Error('The configured port is responding with a different service.')
  }

  async function start() {
    const command = config.startCommand
    const [file, ...args] = Array.isArray(command) ? command : [command]
    const child = spawn(file, args, { cwd: config.startCwd, shell: typeof command === 'string',
      detached: true, windowsHide: true, stdio: 'ignore' })
    let failed = false
    child.once('error', () => { failed = true })
    child.once('exit', (code, signal) => { if (code !== 0 || signal) failed = true })
    child.unref()
    const deadline = Date.now() + config.startSeconds * 1000
    for (;;) {
      if (failed) throw new Error('The Radar start command failed. Check startCommand and startCwd.')
      const remaining = Math.floor(deadline - Date.now())
      if (remaining <= 0) throw new Error('Radar did not become ready before the startup timeout.')
      if (await ping(undefined, Math.min(remaining, 1500))) return
      await sleep(Math.min(200, Math.max(0, deadline - Date.now())))
    }
  }

  async function ensure(signal) {
    signal?.throwIfAborted()
    if (!startup && await ping(signal)) return
    if (!startup) {
      if (!config.startCommand) throw new Error('Radar is offline. Start the dashboard or configure startCommand.')
      startup = start().finally(() => { startup = undefined })
    }
    await withCancellation(startup, signal)
  }

  return async (path, { method = 'GET', query, body, signal } = {}) => {
    await ensure(signal)
    const url = new URL(path, config.url)
    for (const [key, value] of Object.entries(query ?? {})) {
      if (value != null) url.searchParams.set(key, String(value))
    }
    const timeout = AbortSignal.timeout(30000)
    const response = await fetch(url, { method, signal: signal ? AbortSignal.any([timeout, signal]) : timeout,
      redirect: 'error', headers: body == null ? undefined : { 'Content-Type': 'application/json' },
      body: body == null ? undefined : JSON.stringify(body) })
    if (!response.ok) throw new Error(`Radar API failed (HTTP ${response.status}).`)
    if (response.status === 204) return { ok: true }
    return response.json()
  }
}

function topicPath(id) {
  if (!Number.isSafeInteger(id) || id < 1) throw new Error('A positive integer topic_id is required.')
  return `/api/topics/${id}`
}

// DSH 0.3 only accepts a subset of JSON Schema. Keep omitted constraints at execution time.
function dshSchema(schema) {
  const { minimum, maximum, minItems, maxItems, minLength, maxLength, anyOf, properties, items, ...result } = schema
  if (properties) result.properties = Object.fromEntries(Object.entries(properties).map(([k, v]) => [k, dshSchema(v)]))
  if (items) result.items = dshSchema(items)
  return result
}

function withinLimits(schema, value) {
  if (value == null) return false
  if (schema.anyOf && !schema.anyOf.some(choice => withinLimits(choice, value))) return false
  if (schema.required?.some(k => value[k] == null)) return false
  if (schema.properties && !Object.entries(schema.properties).every(([k, v]) =>
    value[k] === undefined || withinLimits(v, value[k]))) return false
  if (schema.items && (!Array.isArray(value) || !value.every(item => withinLimits(schema.items, item)))) return false
  const length = typeof value === 'string' ? [...value].length : value.length
  return !(value < schema.minimum || value > schema.maximum || length < schema.minItems ||
    length > schema.maxItems || length < schema.minLength || length > schema.maxLength)
}

export function apply(ctx, rawConfig = {}) {
  const config = configOf(rawConfig ?? {})
  registerSkill(ctx)
  const request = localClient(config)
  const period = { ...options(periods), default: config.defaultRange }
  const output = {
    schema: { type: 'object', additionalProperties: true },
    render: (_args, value) => [
      ...(typeof value?.markdown === 'string' ? [{ type: 'text', text: value.markdown }] : []),
      { type: 'text', text: JSON.stringify(value) },
    ],
  }
  function register(name, description, properties, required, handler, schema = {}) {
    const input = { type: 'object', additionalProperties: false, properties, required, ...schema }
    ctx.tools.register({
      name, description, parameters: dshSchema(input),
      output,
      timeoutMs: Math.ceil(config.startSeconds * 1000) + 35000,
      execute: async (args, exec) => {
        if (args?.topic_id != null) topicPath(args.topic_id)
        if (args?.cluster_id != null && (!Number.isSafeInteger(args.cluster_id) || args.cluster_id < 1))
          throw new Error('Invalid cluster_id.')
        if (!withinLimits(input, args ?? {})) throw new Error('Invalid arguments for ' + name)
        return handler(args ?? {}, exec?.signal)
      },
    })
  }
  for (const name of ['radar_traffic_summary', 'radar_agent_summary']) {
    register(name, '读取话题的八项动力学、分平台对比和四层简报，含群体共振前五及单作驱动警示。24h 的 site_ranks 提供关键词话题估算名次，须说明覆盖。',
      { topic_id: topicId, period, top_works: { type: 'integer', minimum: 0, maximum: 50, default: 5 } }, [],
      (args, signal) => request('/api/agent/summary', { signal,
        query: { topic_id: args.topic_id, range: args.period ?? config.defaultRange, top_works: args.top_works ?? 5 } }))
  }

  register('radar_platform_trends', '省略 topic_id 看热榜 rising 与 new_entries，keyword 查标题或完整标签，facet 叠加完整标签。传 topic_id 查事件，same_works 按最近三轮同作对比，B站看播放时速，其他看互动时速。revisit_rate 按最新时速排，accelerating_authors 按加速作者数排，rate_gain 按时速变化排。title_focus 仅统计标题词命中子集。follow_up 单列整点后下一轮回访，slower 单列慢回访。', {
    platform: options(platforms), topic_id: topicId,
    keyword: { type: 'string', maxLength: 100 }, facet: { type: 'string', maxLength: 60 },
    sort_by: options(['heat','velocity','acceleration','breadth','diffusion','concentration','novelty','persistence','saturation','accelerating_authors','rate_gain','revisit_rate']),
    hours: { type: 'integer', minimum: 1, maximum: 12, default: 3 },
    limit: { type: 'integer', minimum: 1, maximum: 10, default: 5 },
  }, ['platform'], (args, signal) => request('/api/agent/platform-trends', { signal, query: {
    platform: args.platform, topic_id: args.topic_id, keyword: args.keyword, facet: args.facet, hours: args.hours ?? 3, limit: args.limit ?? 5, sort_by: args.sort_by ?? 'heat',
  } }))
  register('radar_event_history', '查看事件成员、分裂合并关系和预测复盘。at 为截至 Unix 秒。', {
    topic_id: topicId, event_id: topicId, at: { type: 'integer', minimum: 0 },
    limit: { type: 'integer', minimum: 1, maximum: 100 },
    member_limit: { type: 'integer', minimum: 0, maximum: 100 },
    offset: { type: 'integer', minimum: 0, maximum: 2147483647 },
  }, ['topic_id'], ({ topic_id, ...query }, signal) => request(`${topicPath(topic_id)}/events`, { signal, query }))
  register('radar_topic_curves', 'Read a topic’s measured time series. Timestamps are Unix seconds.',
    { topic_id: topicId, period, granularity: options(['raw', 'hour', 'day']), metric: options(metrics),
      platforms: platformList }, ['topic_id'],
    (args, signal) => request(`${topicPath(args.topic_id)}/curves`, { signal,
      query: { range: args.period ?? config.defaultRange, granularity: args.granularity ?? 'hour',
        metric: args.metric ?? 'normalized_index', platforms: args.platforms?.join(',') } }))

  const clusterLimit = { type: 'integer', minimum: 1, maximum: 100, default: 20 }
  const clusterPlatform = { ...options(['', ...platforms]), default: '' }
  register('radar_topic_boards', '按平台和榜名核对命中，rank_eligible 为 false 时只报列表位置。feed_comparison 对比登录与访客，collection 显示采集状态。', {
    topic_id: topicId, period, platform: options(platforms), board: { type: 'string' },
    limit: clusterLimit, offset: { type: 'integer', minimum: 0, maximum: 2147483647 },
  }, ['topic_id'], (args, signal) => request(topicPath(args.topic_id) + '/boards', { signal, query: {
    range: args.period ?? config.defaultRange, platform: args.platform, board: args.board,
    limit: args.limit ?? 20, offset: args.offset ?? 0,
  } }))
  register('radar_board_clusters', '读取已采集榜单样本的全局语义聚类。', {
    platform: clusterPlatform, limit: clusterLimit,
  }, [], (args, signal) => request('/api/sections/clusters', { signal, query: {
    platform: args.platform ?? '', limit: args.limit ?? 20,
  } }))
  register('radar_chart_samples', '列出近24小时各榜覆盖，按平台、榜名翻页核对原始名次。', {
    platform: clusterPlatform, board: { type: 'string', maxLength: 80 }, limit: clusterLimit,
    offset: { type: 'integer', minimum: 0, maximum: 2147483647 },
  }, [], (args, signal) => request('/api/sections/samples', { signal, query: {
    platform: args.platform ?? '', board: args.board ?? '', limit: args.limit ?? 20, offset: args.offset ?? 0,
  } }))
  register('radar_section_rankings', '查看独立分区热度总榜或单平台榜，每区附三条样本。无需话题。', {
    platform: clusterPlatform, limit: { ...clusterLimit, default: 10 }, refresh: { type: 'boolean', default: true },
  }, [], (args, signal) => request('/api/sections', { signal, query: {
    platform: args.platform ?? '', limit: args.limit ?? 10, examples: 3, refresh: args.refresh ?? true,
  } }))
  register('radar_section_curves', '按分区名查询热度占比曲线，空平台对比四站。', {
    section: { type: 'string', minLength: 1, maxLength: 80 }, platform: clusterPlatform,
    period: { ...options(['24h', '7d', '30d']), default: '24h' },
  }, ['section'], (args, signal) => request('/api/sections/curves', { signal, query: {
    section: args.section, platform: args.platform ?? '', range: args.period ?? '24h',
  } }))
  const drillRange = { ...options(periods), default: '24h' }
  register('radar_topic_clusters', '读取共振总榜、分平台榜及八项动力学。用 cluster_id 下钻。',
    { topic_id: topicId, period, limit: clusterLimit, platform: clusterPlatform,
      sort: { ...options(['resonance', 'total', 'cross_platform', 'spike', 'discussion']), default: 'resonance' },
      drive_type: options(['group_resonance', 'single_hit', 'mixed', 'quiet']) }, ['topic_id'],
    (args, signal) => request(topicPath(args.topic_id) + '/clusters', { signal,
      query: { range: args.period ?? config.defaultRange, limit: args.limit ?? 20,
        platform: args.platform, sort: args.sort, drive_type: args.drive_type } }))

  register('radar_cluster_works', '读取驱动结构与簇成员。share_of_cluster_delta 始终以全簇增量为分母。',
    { topic_id: topicId, cluster_id: { type: 'integer', minimum: 1, maximum: Number.MAX_SAFE_INTEGER },
      range: drillRange, platform: clusterPlatform, limit: clusterLimit, offset: { ...ingestInteger, default: 0 } },
    ['topic_id', 'cluster_id'], (args, signal) => {
      if (!Number.isSafeInteger(args.cluster_id) || args.cluster_id < 1) throw new Error('Invalid cluster_id.')
      return request(`${topicPath(args.topic_id)}/clusters/${args.cluster_id}/works`, { signal,
        query: { range: args.range ?? '24h', platform: args.platform ?? '', limit: args.limit ?? 20,
          offset: args.offset ?? 0 } })
    })

  register('radar_work_history', '读取单作品的累计采样、逐采样增量和小时增量。B站追踪点不足时返回近24小时独立榜单序列 source=board。时间戳为 Unix 秒。',
    { platform: options(platforms), work_id: { type: 'string', minLength: 1 }, range: drillRange },
    ['platform', 'work_id'], (args, signal) => {
      const id = args.work_id
      if (!platforms.includes(args.platform) || typeof id !== 'string' || !id ||
          id === '.' || id === '..' || id.includes('/') || id.includes('\\')) throw new Error('Invalid work address.')
      return request(`/api/works/${encodeURIComponent(args.platform)}/${encodeURIComponent(id)}/history`,
        { signal, query: { range: args.range ?? '24h' } })
    })

  const topicFields = {
    name: { type: 'string', minLength: 1, maxLength: 120 },
    keywords: { type: 'array', minItems: 1, maxItems: 60, items: { type: 'string' } },
    exclude: { type: 'array', maxItems: 60, items: { type: 'string' } },
    platforms: platformList,
    status: options(['active', 'paused', 'archived']),
    interval_minutes: { type: 'integer', minimum: 1, maximum: 10080 },
    discover_every_n: { type: 'integer', minimum: 1, maximum: 48 },
    notes: { type: 'string', maxLength: 4000 },
  }
  register('radar_manage_topic', 'List topics, create with name and keywords, or update/delete an authorized topic by ID.',
    { action: options(['list', 'create', 'update', 'delete']), topic_id: topicId, ...topicFields }, ['action'],
    async (args, signal) => {
      const body = Object.fromEntries(Object.keys(topicFields).filter(key => args[key] != null)
        .map(key => [key, args[key]]))
      switch (args.action) {
        case 'list':
          return { topics: await request('/api/topics', { signal }) }
        case 'create':
          return request('/api/topics', { method: 'POST', body, signal })
        case 'update':
          return request(topicPath(args.topic_id), { method: 'PATCH', body, signal })
        case 'delete':
          return request(topicPath(args.topic_id), { method: 'DELETE', signal })
        default:
          throw new Error('Choose list, create, update or delete.')
      }
    })

  register('radar_ingest_metrics', 'Write external cumulative counters or board snapshots to a local topic.',
    { topic_id: topicId, works: workObservations, boards: boardObservations,
      source: { type: 'string', maxLength: 64, default: 'external', description: 'External collector name.' } },
    ['topic_id'], (args, signal) => request(`${topicPath(args.topic_id)}/ingest`, {
      method: 'POST', body: { source: args.source, works: args.works, boards: args.boards }, signal,
    }), {
      anyOf: ['works', 'boards'].map(key => ({ required: [key], properties: { [key]: { minItems: 1 } } })),
    })

  register('radar_run_sample', 'Queue a sampling round for one topic or all active topics.',
    { topic_id: topicId }, [], (args, signal) => request(args.topic_id == null
      ? '/api/topics/sample' : `${topicPath(args.topic_id)}/sample`, { method: 'POST', signal }))

  register('radar_schedule_status', 'Read sampling state, upcoming checks, topic intervals, and recent runs.',
    { limit_runs: { type: 'integer', minimum: 1, maximum: 100, default: 10 } }, [],
    (args, signal) => request('/api/schedule', { signal, query: { limit_runs: args.limit_runs ?? 10 } }))

  register('radar_auth_status', 'Read masked credential coverage and verification status.',
    {}, [], (_args, signal) => request('/api/auth/status', { signal }))
}
