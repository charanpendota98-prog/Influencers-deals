import assert from 'node:assert/strict'
import { test } from 'node:test'

import { asyncRoute, createApp } from './app.js'

function fakeHub(overrides = {}) {
  const session = { key: 'inf-1-wa', status: 'connected', phone: '919876543210', qr: null, meta: {}, addListener: () => () => {} }
  return {
    list: () => [],
    get: (key) => (key === 'inf-1-wa' ? session : undefined),
    start: async () => session,
    stop: async () => {},
    pairingState: () => ({ ok: true }),
    sendText: async () => ({ id: 'm1' }),
    ...overrides,
    _session: session,
  }
}

const silentLogger = { info() {}, warn() {}, error() {}, fatal() {} }

async function serve(t, app) {
  const server = app.listen(0, '127.0.0.1')
  await new Promise((resolve) => server.once('listening', resolve))
  t.after(() => new Promise((resolve) => { server.closeAllConnections?.(); server.close(resolve) }))
  return `http://127.0.0.1:${server.address().port}`
}

test('a throwing async route returns a contained JSON 500 and the server keeps answering', async (t) => {
  const hub = fakeHub({
    get: () => { throw new Error('internal state exploded') },
  })
  const base = await serve(t, createApp({ hub, logger: silentLogger }))

  const failed = await fetch(`${base}/sessions/inf-1-wa/qr`)
  assert.equal(failed.status, 500)
  const body = await failed.json()
  assert.deepEqual(body, { ok: false, error: 'internal error' })
  assert.ok(!JSON.stringify(body).includes('exploded'), 'internal detail must not reach the client')

  // The process-level promise that used to crash the hub is now a normal response.
  const alive = await fetch(`${base}/health`)
  assert.equal(alive.status, 200)
})

test('a failed stop reports 500 instead of an unhandled rejection', async (t) => {
  const hub = fakeHub({ stop: async () => { throw new Error('socket busy') } })
  const base = await serve(t, createApp({ hub, logger: silentLogger }))
  const res = await fetch(`${base}/sessions/inf-1-wa/stop`, { method: 'POST' })
  assert.equal(res.status, 500)
  assert.equal((await res.json()).ok, false)
})

test('an unrenderable QR returns 500 with no stack and does not crash', async (t) => {
  // Far beyond QR capacity, so the renderer rejects.
  const hub = fakeHub()
  hub._session.qr = 'x'.repeat(20000)
  const base = await serve(t, createApp({ hub, logger: silentLogger }))
  const res = await fetch(`${base}/sessions/inf-1-wa/qr`)
  assert.equal(res.status, 500)
  assert.deepEqual(await res.json(), { ok: false, error: 'QR render failed' })
  assert.equal((await fetch(`${base}/health`)).status, 200)
})

test('unknown paths and malformed JSON get JSON errors, not HTML', async (t) => {
  const base = await serve(t, createApp({ hub: fakeHub(), logger: silentLogger }))
  const missing = await fetch(`${base}/no-such-route`)
  assert.equal(missing.status, 404)
  assert.deepEqual(await missing.json(), { ok: false, error: 'not found' })

  const malformed = await fetch(`${base}/sessions/inf-1-wa/send`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: '{"to": ',
  })
  assert.equal(malformed.status, 400)
  assert.deepEqual(await malformed.json(), { ok: false, error: 'invalid request body' })
})

test('bearer auth gates every route when a token is configured', async (t) => {
  const token = 'a'.repeat(32)
  const base = await serve(t, createApp({ hub: fakeHub(), token, logger: silentLogger }))
  assert.equal((await fetch(`${base}/sessions`)).status, 401)
  assert.equal((await fetch(`${base}/sessions`, { headers: { Authorization: `Bearer ${token}` } })).status, 200)
})

test('asyncRoute forwards synchronous and asynchronous throws to next(err)', async () => {
  const seen = []
  const next = (error) => seen.push(error.message)
  const sync = asyncRoute(() => { throw new Error('sync boom') })
  const async_ = asyncRoute(async () => { throw new Error('async boom') })
  sync({}, {}, next)
  await async_({}, {}, next)
  await new Promise((resolve) => setImmediate(resolve))
  assert.deepEqual(seen, ['sync boom', 'async boom'])
})
