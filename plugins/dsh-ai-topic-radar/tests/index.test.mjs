import assert from 'node:assert/strict'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { apply, inject, name } from '../lib/index.js'

function tools(config) {
  const definitions = new Map()
  apply({ tools: { register: definition => definitions.set(definition.name, definition) },
    skills: { register(skill) {
      assert.equal(skill.name, 'ai-topic-radar')
      assert.ok(skill.content.includes('radar_platform_trends'))
      assert.ok(skill.description.length > 10)
    } } }, config)
  return definitions
}

async function listen(server) {
  await new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', resolve)
  })
  return `http://127.0.0.1:${server.address().port}`
}

function json(response, data, status = 200) {
  response.writeHead(status, { 'Content-Type': 'application/json' }).end(JSON.stringify(data))
}

const ping = { ok: true, service: 'ai-topic-radar', version: '3.0.0' }

test('registers Cordis tools with raw schemas and calls the expected HTTP routes', async t => {
  const seen = []
  const masked = { platforms: { 'B站': { configured: true, masked_preview: 'cookie=***' } } }
  const server = createServer(async (request, response) => {
    const url = new URL(request.url, 'http://127.0.0.1')
    const path = url.pathname
    if (path === '/ping') return json(response, ping)
    assert.equal(request.headers.cookie, undefined)
    assert.equal(request.headers.authorization, undefined)
    let bytes = ''
    for await (const chunk of request) bytes += chunk
    const input = { method: request.method, path, query: Object.fromEntries(url.searchParams),
      body: bytes ? JSON.parse(bytes) : null }
    seen.push(input)
    if (path === '/api/topics' && request.method === 'GET') return json(response, [{ id: 17 }])
    if (request.method === 'DELETE') return response.writeHead(204).end()
    if (path === '/api/auth/status') return json(response, masked)
    return json(response, input)
  })
  const definitions = tools({ url: await listen(server) })
  t.after(() => new Promise(resolve => server.close(resolve)))
  assert.equal(name, 'dsh-ai-topic-radar')
  assert.deepEqual(inject, ['tools', 'skills'])
  assert.deepEqual([...definitions.keys()], ['radar_traffic_summary', 'radar_agent_summary', 'radar_platform_trends', 'radar_event_history', 'radar_topic_curves', 'radar_topic_boards', 'radar_board_clusters', 'radar_chart_samples', 'radar_section_rankings', 'radar_section_curves', 'radar_topic_clusters',
    'radar_cluster_works', 'radar_work_history', 'radar_manage_topic', 'radar_ingest_metrics', 'radar_run_sample',
    'radar_schedule_status', 'radar_auth_status'])
  for (const definition of definitions.values()) {
    assert.equal(definition.parameters.type, 'object')
    assert.equal(definition.parameters.additionalProperties, false)
    assert.equal(definition.output.schema.type, 'object')
    assert.deepEqual(definition.output.render({}, { ok: true }),
      [{ type: 'text', text: '{"ok":true}' }])
  }
  const call = (tool, args) => definitions.get('radar_' + tool).execute(args)
  assert.deepEqual(await call('platform_trends', { platform: 'B站', topic_id: 17 }),
    { method: 'GET', path: '/api/agent/platform-trends', query: { platform: 'B站', topic_id: '17', hours: '3', limit: '5', sort_by: 'heat' }, body: null })
  for (const sort_by of ['revisit_rate', 'accelerating_authors', 'rate_gain']) {
    assert.equal((await call('platform_trends', { platform: 'B站', topic_id: 17, sort_by })).query.sort_by, sort_by)
  }
  assert.deepEqual(await call('event_history', {topic_id: 17, event_id: 11}),
    {method:'GET', path:'/api/topics/17/events',query:{event_id:'11'},body:null})
  assert.equal((await call('topic_boards', { topic_id: 17, platform: '微博' })).path, '/api/topics/17/boards')
  assert.equal((await call('board_clusters', {})).path, '/api/sections/clusters')
  assert.equal((await call('chart_samples', { platform: 'B站', board: '分区榜·游戏' })).path, '/api/sections/samples')
  assert.deepEqual(await call('section_rankings', { platform: '微博', refresh: false }),
    { method: 'GET', path: '/api/sections', query: { platform: '微博', limit: '10', examples: '3', refresh: 'false' }, body: null })
  assert.deepEqual((await call('section_curves', { section: '游戏' })).query, { section: '游戏', platform: '', range: '24h' })
  assert.deepEqual((await call('traffic_summary', {})).query, { range: '24h', top_works: '5' })
  assert.deepEqual((await call('traffic_summary', { topic_id: 17, period: '7d', top_works: 0 })).query,
    { topic_id: '17', range: '7d', top_works: '0' })
  assert.deepEqual(await call('agent_summary', { topic_id: 17 }),
    { method: 'GET', path: '/api/agent/summary', query: { topic_id: '17', range: '24h', top_works: '5' }, body: null })
  assert.deepEqual(await call('topic_curves', { topic_id: 17, platforms: ['B站', '微博'] }),
    { method: 'GET', path: '/api/topics/17/curves',
      query: { range: '24h', granularity: 'hour', metric: 'normalized_index', platforms: 'B站,微博' }, body: null })
  assert.deepEqual(await call('topic_clusters', { topic_id: 17, period: '7d', limit: 2 }),
    { method: 'GET', path: '/api/topics/17/clusters', query: { range: '7d', limit: '2' }, body: null })
  assert.deepEqual((await call('topic_clusters', { topic_id: 17, platform: '微博', sort: 'cross_platform',
    drive_type: 'group_resonance' })).query,
  { range: '24h', limit: '20', platform: '微博', sort: 'cross_platform', drive_type: 'group_resonance' })
  assert.deepEqual(await call('manage_topic', { action: 'list' }), { topics: [{ id: 17 }] })
  const created = await call('manage_topic', { action: 'create', name: 'AI', keywords: ['AI'], extra: 'ignored' })
  assert.deepEqual(created, { method: 'POST', path: '/api/topics', query: {}, body: { name: 'AI', keywords: ['AI'] } })
  assert.deepEqual(await call('manage_topic', { action: 'update', topic_id: 17, exclude: [], interval_minutes: 45 }),
    { method: 'PATCH', path: '/api/topics/17', query: {}, body: { exclude: [], interval_minutes: 45 } })
  assert.deepEqual(await call('manage_topic', { action: 'delete', topic_id: 17 }), { ok: true })
  assert.equal(seen.at(-1).path, '/api/topics/17')
  assert.equal((await call('run_sample', {})).path, '/api/topics/sample')
  assert.deepEqual(await call('run_sample', { topic_id: 17 }),
    { method: 'POST', path: '/api/topics/17/sample', query: {}, body: null })
  assert.deepEqual(await call('schedule_status', { limit_runs: 3 }),
    { method: 'GET', path: '/api/schedule', query: { limit_runs: '3' }, body: null })
  assert.deepEqual(await call('auth_status', {}), masked)
  await assert.rejects(call('topic_curves', { topic_id: '../auth' }), /positive integer/)
})

test('drills into platform-filtered cluster members and follows a work into its hourly history', async t => {
  const cluster = { cluster_id: 8, drive_label: '单作驱动', top1_work_share: .993,
    platform_breakdown: { 'B站': { works: 5 } }, items: [{ platform: 'B站', work_id: 'video#42',
      share_of_cluster_delta: .993 }] }
  const history = { work: { platform: 'B站', work_id: 'video#42' },
    points: [{ ts: 3600, likes: 9930, deltas: { engagement: 9930 } }],
    hourly_deltas: [{ ts: 0, delta_engagement: 9930 }] }
  const seen = []
  const server = createServer((request, response) => {
    if (request.url === '/ping') return json(response, ping)
    const url = new URL(request.url, 'http://127.0.0.1')
    seen.push([decodeURIComponent(url.pathname), Object.fromEntries(url.searchParams)])
    return json(response, url.pathname.endsWith('/works') ? cluster : history)
  })
  const definitions = tools({ url: await listen(server) })
  t.after(() => new Promise(resolve => server.close(resolve)))
  const worksTool = definitions.get('radar_cluster_works')
  const historyTool = definitions.get('radar_work_history')
  assert.deepEqual(worksTool.parameters.required, ['topic_id', 'cluster_id'])
  assert.deepEqual(historyTool.parameters.required, ['platform', 'work_id'])
  const works = await worksTool.execute({ topic_id: 17, cluster_id: 8, range: '7d', platform: 'B站', limit: 5, offset: 1 })
  assert.deepEqual(works, cluster)
  const [{ platform, work_id }] = works.items
  assert.deepEqual(await historyTool.execute({ platform, work_id }), history)
  assert.deepEqual(seen, [['/api/topics/17/clusters/8/works', { range: '7d', platform: 'B站', limit: '5', offset: '1' }],
    ['/api/works/B站/video#42/history', { range: '24h' }]])
  await assert.rejects(worksTool.execute({ topic_id: 17, cluster_id: -1 }), /Invalid cluster_id/)
  await assert.rejects(historyTool.execute({ platform, work_id: '..' }), /Invalid work address/)
})

test('preserves all creator metrics and renders the Chinese traffic briefing', async t => {
  const metrics = { new_works_velocity: 2, views_growth_rate: null, views_per_hour: null,
    views_growth_ratio: null, traffic_acceleration: 3, acceleration_ratio: .6, new_authors_growth: 4,
    author_growth_rate: 2, cross_platform_spread: .5, active_platforms: ['微博', '小红书'],
    active_platforms_count: 2, enabled_platforms_count: 4, small_creator_outperformance: 2.1,
    outperformance_basis: 'engagement', supply_growth_rate: 1.2, supply_saturation_index: -.1,
    lifecycle_stage: 'exploding', lifecycle_label: '爆发期', lifecycle_reason: '作者扩散', window_end: 3600 }
  const topic = { topic_id: 17, lifecycle_label: '爆发期', metrics,
    clusters: [{ cluster_id: 4, lifecycle_label: '爆发期', metrics }] }
  const markdown = '# 热点雷达\n- 爆发期 · 小作者超额倍数 2.1×（互动） · 饱和指数 -0.1'
  const summary = { topics: [{ ...topic, semantic_clusters: topic }], markdown }
  const server = createServer((request, response) => {
    if (request.url === '/ping') return json(response, ping)
    const path = new URL(request.url, 'http://127.0.0.1').pathname
    return json(response, path === '/api/agent/summary' ? summary : topic)
  })
  const definitions = tools({ url: await listen(server) })
  t.after(() => new Promise(resolve => server.close(resolve)))
  const clusters = definitions.get('radar_topic_clusters')
  const clusterData = await clusters.execute({ topic_id: 17 })
  assert.deepEqual(clusterData, topic)
  assert.deepEqual(JSON.parse(clusters.output.render({}, clusterData)[0].text), topic)
  const traffic = definitions.get('radar_traffic_summary')
  const trafficData = await traffic.execute({ topic_id: 17 })
  assert.deepEqual(trafficData, summary)
  const [briefing, raw] = traffic.output.render({}, trafficData)
  assert.equal(briefing.text, markdown)
  assert.deepEqual(JSON.parse(raw.text).topics[0].semantic_clusters.clusters[0].metrics, metrics)
})

test('forwards BYOD work observations and board snapshots as JSON', async t => {
  const requests = []
  const result = { topic_id: 17, source: 'agent-collector', works_ingested: 1,
    metrics_written: 1, boards_ingested: 1, timeseries_updated: 2 }
  const server = createServer(async (request, response) => {
    if (request.url === '/ping') return json(response, ping)
    assert.equal(request.headers['content-type'], 'application/json')
    assert.equal(request.headers.authorization, undefined)
    let bytes = ''
    for await (const chunk of request) bytes += chunk
    requests.push({ method: request.method, path: request.url, body: JSON.parse(bytes) })
    json(response, result)
  })
  const tool = tools({ url: await listen(server) }).get('radar_ingest_metrics')
  t.after(() => new Promise(resolve => server.close(resolve)))
  const schema = tool.parameters
  assert.deepEqual(schema.required, ['topic_id'])
  assert.doesNotMatch(JSON.stringify(schema), /anyOf|minimum|maximum|maxItems|minItems|minLength|maxLength/)
  assert.equal(schema.properties.works.items.additionalProperties, false)
  assert.equal(schema.properties.boards.items.additionalProperties, false)
  const works = [{ platform: 'B站', url: 'https://www.bilibili.com/video/BV1Ab411c7ZZ',
    title: 'AI 作品', ts: 1750000000, views: 120, pin: false }]
  const boards = [{ platform: '微博', title: 'AI 榜单', rank: 2, heat: 80 }]
  for (const invalid of [{}, { works: [] }, { works, source: 'a'.repeat(65) },
    { works: Array(201).fill(works[0]) }, { boards: Array(201).fill(boards[0]) },
    { works: [{ ...works[0], url: undefined }] }, { works: [{ ...works[0], likes: -1 }] },
    { boards: [{ ...boards[0], rank: 0 }] }]) {
    await assert.rejects(tool.execute({ topic_id: 17, ...invalid }), /Invalid arguments/)
  }
  assert.deepEqual(await tool.execute({ topic_id: 17, works, boards, source: result.source }), result)
  await tool.execute({ topic_id: 17, boards })
  assert.deepEqual(requests, [
    { method: 'POST', path: '/api/topics/17/ingest', body: { source: result.source, works, boards } },
    { method: 'POST', path: '/api/topics/17/ingest', body: { boards } },
  ])
  await assert.rejects(tool.execute({ topic_id: '../auth', works }), /positive integer/)
})

test('parallel calls start a missing dashboard once and wait for its ping', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'radar-dsh-'))
  const marker = join(directory, 'starts.txt')
  const reservation = createServer()
  const url = await listen(reservation)
  await new Promise(resolve => reservation.close(resolve))
  const code = `
    const fs = require('node:fs');
    fs.appendFileSync('starts.txt', process.pid + '\\n');
    setTimeout(() => require('node:http').createServer((req, res) => {
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify(req.url === '/ping'
        ? ${JSON.stringify(ping)} : { served: req.url }));
    }).listen(${new URL(url).port}, '127.0.0.1'), 200);
    setTimeout(() => process.exit(0), 8000);
  `
  t.after(async () => {
    const pids = await readFile(marker, 'utf8').catch(() => '')
    for (const pid of pids.trim().split(/\s+/).filter(Boolean)) {
      try { process.kill(Number(pid)) } catch (error) { if (error.code !== 'ESRCH') throw error }
    }
    await rm(directory, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 })
  })
  const definitions = tools({ url, startCommand: [process.execPath, '-e', code],
    startCwd: directory, startSeconds: 5, defaultRange: '30d' })
  const summary = definitions.get('radar_traffic_summary')
  const schedule = definitions.get('radar_schedule_status')
  const cancelled = new AbortController()
  const cancelledCall = summary.execute({}, { signal: cancelled.signal })
  setTimeout(() => cancelled.abort(), 75).unref()
  const [brief, status] = await Promise.all([summary.execute({}), schedule.execute({}),
    assert.rejects(cancelledCall, { name: 'AbortError' })])
  assert.equal(brief.served, '/api/agent/summary?range=30d&top_works=5')
  assert.equal(status.served, '/api/schedule?limit_runs=10')
  assert.equal((await readFile(marker, 'utf8')).trim().split('\n').length, 1)
})

test('offline and wrong-service probes fail clearly and never call API routes', async t => {
  const server = createServer((request, response) => {
    assert.equal(request.url, '/ping')
    json(response, { ok: true, service: 'other' })
  })
  const url = await listen(server)
  const auth = tools({ url }).get('radar_auth_status')
  await assert.rejects(auth.execute({}), /different service/)
  await new Promise(resolve => server.close(resolve))
  await assert.rejects(auth.execute({}), /offline/)
  assert.throws(() => tools({ url: 'http://external.example' }), /loopback/)
})
