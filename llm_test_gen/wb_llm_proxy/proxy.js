/**
 * WorkBuddy 积分通道本地转换服务
 * 作用：把实验脚本发出的 OpenAI 兼容请求转发到 WorkBuddy 云服务免密钥 LLM
 *      （费用走 WorkBuddy 积分，无需任何外部 API Key）。
 * 用法：node proxy.js   （监听 127.0.0.1:8756）
 */
const http = require('http')
const fs = require('fs')
const path = require('path')
const { createWorkBuddyCloud } = require('@tencent-ai/workbuddy-cloud-sdk')

// ---- 文件版 localStorage：与 signin.js 共享，承载终端用户登录态 ----
// 云端策略变更后 LLM 能力要求登录；登录态由 signin.js 写入本文件，
// SDK 的 AuthModule 读到这里会自动带 token 并在过期时续期。
const SESSION_STORE_PATH = path.join(__dirname, 'wb_session_storage.json')
function loadSessionMap() {
  try {
    return JSON.parse(fs.readFileSync(SESSION_STORE_PATH, 'utf8'))
  } catch (_) {
    return {}
  }
}
function saveSessionMap(map) {
  fs.writeFileSync(SESSION_STORE_PATH, JSON.stringify(map, null, 2))
}
const sessionStorage = {
  getItem(k) {
    const map = loadSessionMap()
    return Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null
  },
  setItem(k, v) {
    const map = loadSessionMap()
    map[k] = String(v)
    saveSessionMap(map)
  },
  removeItem(k) {
    const map = loadSessionMap()
    delete map[k]
    saveSessionMap(map)
  },
}

// ---- 云服务 publicConfig（应用「测试生成实验」）----
// 可用环境变量覆盖；publishableKey 本身不携带权限（服务端另有 Origin 校验），
// 但仍建议放在本地环境变量或 config.local.json 中，避免提交进仓库。
let localCfg = {}
try {
  localCfg = require('./config.local.json')
} catch (_) {
  // 无本地配置时使用默认值
}
const ENDPOINT =
  process.env.WB_CLOUD_ENDPOINT || localCfg.endpoint || 'https://wbapp-fr10we7ufwroo72t2ungt3.app.workbuddy.host'
const PUBLISHABLE_KEY =
  process.env.WB_CLOUD_PUBLISHABLE_KEY ||
  localCfg.publishableKey ||
  'wbpk_fr10We7uFWrOo72T2uNgt3_ZOSTh8gbAaYwMHjl7FWAHR3gCXdo3JYx'

const cloud = createWorkBuddyCloud({
  endpoint: ENDPOINT,
  publishableKey: PUBLISHABLE_KEY,
  storage: sessionStorage,
})

const PORT = 8756
const DEFAULT_SYSTEM = 'You are a helpful assistant. Be concise and helpful.'

function readBody(req) {
  return new Promise((resolve, reject) => {
    let data = ''
    req.on('data', (c) => (data += c))
    req.on('end', () => resolve(data))
    req.on('error', reject)
  })
}

/** 清洗请求参数：云服务只接受其支持的 OpenAI 字段 */
function cleanParams(body) {
  const messages = Array.isArray(body.messages) ? body.messages : []
  // 云服务要求第一条必须是 system 消息，缺省则补一条兜底
  const msgs = [...messages]
  if (!msgs.length || msgs[0]?.role !== 'system') {
    msgs.unshift({ role: 'system', content: DEFAULT_SYSTEM })
  }
  const p = { model: body.model, messages: msgs, stream: true }
  if (typeof body.temperature === 'number') p.temperature = body.temperature
  if (typeof body.top_p === 'number') p.top_p = body.top_p
  if (typeof body.repetition_penalty === 'number') p.repetition_penalty = body.repetition_penalty
  // 思考档位透传（目录标注 supportedEfforts 的模型支持 low/medium/high/max）
  if (typeof body.reasoning_effort === 'string' && body.reasoning_effort) {
    p.reasoning_effort = body.reasoning_effort
  }
  // response_format / stream_options 原样透传（stream:true 下被支持）
  if (body.response_format) p.response_format = body.response_format
  if (body.conversationId) p.conversationId = body.conversationId
  return p
}

/** SSE 帧解析为 OpenAI 兼容响应（消费完整流后组装 JSON） */
async function completeOnce(params) {
  let content = ''
  let reasoning = ''
  let finishReason = null
  let usage = null
  let id = null
  let model = params.model
  for await (const chunk of cloud.llm.chat.completions.create(params)) {
    if (chunk.id) id = chunk.id
    if (chunk.model) model = chunk.model
    const delta = chunk.choices?.[0]?.delta
    if (delta?.content) content += delta.content
    if (delta?.reasoning_content) reasoning += delta.reasoning_content
    if (chunk.choices?.[0]?.finish_reason) finishReason = chunk.choices[0].finish_reason
    if (chunk.usage) usage = chunk.usage
  }
  return {
    id: id || `wb-${Date.now()}`,
    object: 'chat.completion',
    created: Math.floor(Date.now() / 1000),
    model,
    choices: [
      {
        index: 0,
        message: { role: 'assistant', content, reasoning_content: reasoning || undefined },
        finish_reason: finishReason || 'stop',
      },
    ],
    usage: usage || { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
  }
}

/** SSE 透传：把云服务流帧改写为标准 OpenAI SSE */
async function streamPass(params, res) {
  res.writeHead(200, {
    'Content-Type': 'text/event-stream',
    'Cache-Control': 'no-cache',
    Connection: 'keep-alive',
  })
  let id = `wb-${Date.now()}`
  let sentRole = false
  try {
    for await (const chunk of cloud.llm.chat.completions.create(params)) {
      const delta = chunk.choices?.[0]?.delta
      if (delta?.reasoning_content) continue // 思维链不进 content
      const frame = {
        id: chunk.id || id,
        object: 'chat.completion.chunk',
        created: Math.floor(Date.now() / 1000),
        model: chunk.model || params.model,
        choices: [{ index: 0, delta: {}, finish_reason: null }],
      }
      if (!sentRole && delta?.content) {
        frame.choices[0].delta.role = 'assistant'
        sentRole = true
      }
      if (delta?.content) frame.choices[0].delta.content = delta.content
      if (chunk.usage) frame.usage = chunk.usage
      if (chunk.choices?.[0]?.finish_reason) frame.choices[0].finish_reason = chunk.choices[0].finish_reason
      res.write(`data: ${JSON.stringify(frame)}\n\n`)
    }
    res.write('data: [DONE]\n\n')
  } catch (err) {
    const msg = err?.error?.message || err?.message || String(err)
    console.error('[proxy] stream error:', err?.error?.code || '', msg.slice(0, 300))
    if (!res.headersSent) res.writeHead(500, { 'Content-Type': 'application/json' })
    res.write(`data: ${JSON.stringify({ error: { message: msg, type: 'proxy_error', code: err?.error?.code || null } })}\n\n`)
    res.write('data: [DONE]\n\n')
  } finally {
    res.end()
  }
}

const server = http.createServer(async (req, res) => {
  const url = req.url || ''
  try {
    if (req.method === 'GET' && (url.startsWith('/v1/models') || url === '/models')) {
      const models = await cloud.llm.models.list()
      const usable = (models || []).filter((m) => m.disabled !== true && m.enabled !== false)
      res.writeHead(200, { 'Content-Type': 'application/json' })
      return res.end(JSON.stringify({
        object: 'list',
        data: usable.map((m) => ({ id: m.id, object: 'model', owned_by: 'workbuddy' })),
      }))
    }
    if (req.method === 'POST' && (url.includes('/chat/completions'))) {
      const body = JSON.parse((await readBody(req)) || '{}')
      const params = cleanParams(body)
      console.log(`[proxy] ${new Date().toLocaleTimeString()} model=${params.model} stream=${!!body.stream} msgs=${params.messages.length}`)
      if (body.stream) return await streamPass(params, res)
      const result = await completeOnce(params)
      res.writeHead(200, { 'Content-Type': 'application/json' })
      return res.end(JSON.stringify(result))
    }
    res.writeHead(404, { 'Content-Type': 'application/json' })
    res.end(JSON.stringify({ error: { message: 'not found' } }))
  } catch (err) {
    const msg = err?.error?.message || err?.message || String(err)
    console.error('[proxy] error:', err?.error?.code || err?.name || '', msg.slice(0, 300))
    res.writeHead(err?.status || 500, { 'Content-Type': 'application/json' })
    res.end(JSON.stringify({ error: { message: msg, type: err?.error?.type || 'proxy_error', code: err?.error?.code || null } }))
  }
})

server.requestTimeout = 0
server.headersTimeout = 600000
server.listen(PORT, '127.0.0.1', () => {
  console.log(`[proxy] WorkBuddy 积分通道转换服务已启动: http://127.0.0.1:${PORT}/v1`)
})
