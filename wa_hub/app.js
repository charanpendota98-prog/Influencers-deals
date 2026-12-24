// app.js — HTTP API for the WhatsApp hub, built from an injected hub.
//
// Routes live here, not in server.js, so the complete request pipeline (auth,
// input bounds, error containment) can be exercised with a fake hub and no
// live WhatsApp connection. server.js only wires the real hub and the listener.
import express from 'express'
import QRCode from 'qrcode'
import { bearerTokenMatches, isValidSessionKey } from './server_security.js'

const NO_LOGGER = Object.freeze({ info() {}, warn() {}, error() {}, fatal() {} })

/**
 * Express 4 does not forward a rejected promise from an async handler to the
 * error middleware. Without this wrapper one failing route becomes an unhandled
 * rejection, which used to terminate the whole hub (every paired session).
 */
export function asyncRoute(handler) {
  return (req, res, next) => {
    Promise.resolve()
      .then(() => handler(req, res, next))
      .catch(next)
  }
}

export function createApp({ hub, token = '', logger = NO_LOGGER }) {
  const log = logger
  const app = express()
  app.disable('x-powered-by')
  app.use(express.json({ limit: '64kb', strict: true }))
  app.use((_req, res, next) => {
    // QR codes and WhatsApp phone-link codes are short-lived login credentials.
    res.set('Cache-Control', 'no-store, private')
    res.set('X-Content-Type-Options', 'nosniff')
    next()
  })
  app.use((req, res, next) => {
    // An empty token is permitted only on a loopback binding; server.js enforces that.
    if (!token || bearerTokenMatches(req.headers.authorization || '', token)) return next()
    return res.status(401).json({ ok: false, error: 'unauthorized' })
  })
  app.param('key', (req, res, next, key) => {
    if (!isValidSessionKey(key)) {
      return res.status(400).json({ ok: false, error: 'invalid session key' })
    }
    return next()
  })

  const qrDataUrl = (qr) => QRCode.toDataURL(qr, { width: 320 })

  app.get('/health', (_req, res) => res.json({ ok: true, sessions: hub.list().length }))

  app.get('/sessions', (_req, res) => res.json({ sessions: hub.list() }))

  app.post('/sessions', asyncRoute(async (req, res) => {
    const { key, influencer_id, label } = req.body || {}
    if (!isValidSessionKey(key)) {
      return res.status(400).json({ ok: false, error: 'key must be a non-empty string of at most 128 characters' })
    }
    if (influencer_id !== undefined && (!Number.isSafeInteger(Number(influencer_id)) || Number(influencer_id) < 1)) {
      return res.status(400).json({ ok: false, error: 'influencer_id must be a positive integer' })
    }
    if (label !== undefined && (typeof label !== 'string' || label.length > 120)) {
      return res.status(400).json({ ok: false, error: 'label must be a string of at most 120 characters' })
    }
    try {
      const sess = await hub.start(key, { influencer_id, label })
      return res.json({ ok: true, key, status: sess.status })
    } catch (error) {
      log.error({ err: error, key }, 'session start failed')
      return res.status(500).json({ ok: false, error: String(error) })
    }
  }))

  app.get('/sessions/:key', (req, res) => {
    const s = hub.get(req.params.key)
    if (!s) return res.status(404).json({ ok: false, error: 'no such session' })
    return res.json({ ok: true, status: s.status, phone: s.phone, hasQR: !!s.qr })
  })

  app.get('/sessions/:key/qr', asyncRoute(async (req, res) => {
    const s = hub.get(req.params.key)
    if (!s) return res.status(404).json({ ok: false, error: 'no such session' })
    const qr = s.qr
    if (!qr) return res.json({ ok: true, qr: null, status: s.status, phone: s.phone })
    try {
      return res.json({ ok: true, qr: await qrDataUrl(qr), status: s.status, phone: s.phone })
    } catch (error) {
      log.warn({ err: error, key: req.params.key }, 'QR render failed')
      return res.status(500).json({ ok: false, error: 'QR render failed' })
    }
  }))

  // Server-Sent Events: live QR + status for the dashboard. Once the stream has
  // started, a failure can only be logged, so each render is contained.
  app.get('/sessions/:key/qr/stream', asyncRoute(async (req, res) => {
    const s = hub.get(req.params.key)
    if (!s) return res.status(404).end()
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
      Connection: 'keep-alive',
    })
    const open = () => !res.destroyed && !res.writableEnded
    const send = (obj) => { if (open()) res.write(`data: ${JSON.stringify(obj)}\n\n`) }
    const sendQr = (qr) => qrDataUrl(qr).then(
      (dataUrl) => send({ type: 'qr', qr: dataUrl }),
      (error) => log.warn({ err: error, key: req.params.key }, 'QR stream render failed'),
    )
    if (s.qr) await sendQr(s.qr)
    send({ type: 'status', status: s.status, phone: s.phone })
    const unsubscribe = s.addListener((ev) => {
      if (ev.type === 'qr') {
        void sendQr(ev.qr)
      } else {
        send(ev)
      }
    })
    req.on('close', unsubscribe)
  }))

  // Phone-number linking: same result as scanning the QR, but the operator reads
  // an 8-character code on the influencer's phone (Linked devices -> Link with
  // phone number).
  app.post('/sessions/:key/pairing-code', asyncRoute(async (req, res) => {
    const { phone, influencer_id, label } = req.body || {}
    if (!phone) return res.status(400).json({ ok: false, error: 'phone required' })
    try {
      const result = await hub.requestPairingCode(req.params.key, phone, { influencer_id, label })
      return res.json(result)
    } catch (error) {
      const status = Number.isInteger(error?.status) ? error.status : 422
      return res.status(status).json({ ok: false, error: String(error?.message || error), code: '' })
    }
  }))

  app.get('/sessions/:key/pairing', (req, res) => {
    res.json(hub.pairingState(req.params.key))
  })

  app.post('/sessions/:key/resolve-invite', asyncRoute(async (req, res) => {
    const { invite } = req.body || {}
    if (!invite) return res.status(400).json({ ok: false, error: 'invite required' })
    try {
      const r = await hub.resolveInviteCode(req.params.key, invite)
      if (!r?.ok || !r?.jid) return res.status(422).json(r)
      return res.json(r)
    } catch (error) {
      return res.status(422).json({ ok: false, error: String(error) })
    }
  }))

  app.post('/sessions/:key/resolve-newsletter', asyncRoute(async (req, res) => {
    const { invite } = req.body || {}
    if (!invite) return res.status(400).json({ ok: false, error: 'invite required' })
    try {
      const r = await hub.resolveNewsletterInvite(req.params.key, invite)
      if (!r?.ok || !r?.jid) return res.status(422).json(r)
      return res.json(r)
    } catch (error) {
      return res.status(422).json({ ok: false, error: String(error) })
    }
  }))

  app.get('/sessions/:key/chats', asyncRoute(async (req, res) => {
    try {
      return res.json({ ok: true, chats: hub.listChats(req.params.key) })
    } catch (error) {
      return res.status(500).json({ ok: false, error: String(error) })
    }
  }))

  app.get('/sessions/:key/admin-chats', asyncRoute(async (req, res) => {
    try {
      return res.json({ ok: true, chats: await hub.listAdminChats(req.params.key) })
    } catch (error) {
      return res.status(500).json({ ok: false, error: String(error) })
    }
  }))

  app.post('/sessions/:key/send', asyncRoute(async (req, res) => {
    const { to, text } = req.body || {}
    if (!to || !text) return res.status(400).json({ ok: false, error: 'to+text required' })
    try {
      const r = await hub.sendText(req.params.key, to, text)
      return res.json({ ok: true, ...r })
    } catch (error) {
      return res.status(500).json({ ok: false, error: String(error) })
    }
  }))

  app.post('/sessions/:key/poll', asyncRoute(async (req, res) => {
    const { to, question, options, allow_multiple } = req.body || {}
    if (!to || !question || !Array.isArray(options)) {
      return res.status(400).json({ ok: false, error: 'to, question, and options are required' })
    }
    if (typeof to !== 'string' || !to.endsWith('@g.us')) {
      return res.status(422).json({ ok: false, error: 'WhatsApp polls are supported only in groups' })
    }
    try {
      const r = await hub.sendPoll(req.params.key, to, question, options, allow_multiple)
      if (!r?.ok) return res.status(422).json(r || { ok: false, error: 'WhatsApp rejected the poll' })
      return res.json(r)
    } catch (error) {
      return res.status(500).json({ ok: false, error: String(error) })
    }
  }))

  app.post('/sessions/:key/group', asyncRoute(async (req, res) => {
    const { subject, participant } = req.body || {}
    if (!subject || !participant) return res.status(400).json({ ok: false, error: 'subject+participant required' })
    try {
      const r = await hub.createGroup(req.params.key, subject, participant)
      return res.json({ ok: true, ...r })
    } catch (error) {
      return res.status(500).json({ ok: false, error: String(error) })
    }
  }))

  app.post('/sessions/:key/newsletter', asyncRoute(async (req, res) => {
    const { name, description } = req.body || {}
    if (!name) return res.status(400).json({ ok: false, error: 'name required' })
    try {
      const r = await hub.createNewsletter(req.params.key, name, description || '')
      return res.json({ ok: true, ...r })
    } catch (error) {
      return res.status(500).json({ ok: false, error: String(error) })
    }
  }))

  app.post('/sessions/:key/stop', asyncRoute(async (req, res) => {
    try {
      await hub.stop(req.params.key)
      return res.json({ ok: true })
    } catch (error) {
      log.error({ err: error, key: req.params.key }, 'session stop failed')
      return res.status(500).json({ ok: false, error: String(error) })
    }
  }))

  // Unknown paths get the same JSON shape as every other error, not Express's HTML page.
  app.use((_req, res) => res.status(404).json({ ok: false, error: 'not found' }))

  // Last line of defence: body-parser errors keep their 4xx; anything else is a 500
  // with no internal detail in the body (the detail goes to the log).
  app.use((error, req, res, _next) => {
    if (res.headersSent) {
      if (!res.writableEnded) res.end()
      return undefined
    }
    if (error?.type === 'entity.too.large') {
      return res.status(413).json({ ok: false, error: 'request body too large' })
    }
    const status = Number.isInteger(error?.status) && error.status >= 400 && error.status < 500 ? error.status : 0
    if (status) {
      log.warn({ method: req.method, path: req.path, type: error?.type }, 'rejected malformed request')
      return res.status(status).json({ ok: false, error: 'invalid request body' })
    }
    log.error({ err: error, method: req.method, path: req.path }, 'request failed')
    return res.status(500).json({ ok: false, error: 'internal error' })
  })

  return app
}
