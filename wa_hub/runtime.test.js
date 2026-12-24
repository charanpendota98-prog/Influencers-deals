import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { test } from 'node:test'

import { installProcessHandlers } from './runtime.js'

function fakeProcess() {
  const proc = new EventEmitter()
  proc.exitCodes = []
  proc.exit = (code) => { proc.exitCodes.push(code) }
  return proc
}

function recorder() {
  const entries = []
  const record = (level) => (fields, msg) => entries.push({ level, fields, msg })
  return { entries, info: record('info'), warn: record('warn'), error: record('error'), fatal: record('fatal') }
}

test('an unhandled promise rejection is logged and the hub keeps running', () => {
  const proc = fakeProcess()
  const logger = recorder()
  installProcessHandlers({ logger, hub: {}, proc })

  proc.emit('unhandledRejection', new Error('baileys internal'))
  assert.deepEqual(proc.exitCodes, [])
  assert.equal(logger.entries[0].level, 'error')
  assert.match(logger.entries[0].msg, /keeps running/)
})

test('an uncaught exception is logged fatally and exits so the supervisor restarts', () => {
  const proc = fakeProcess()
  const logger = recorder()
  installProcessHandlers({ logger, hub: {}, proc })

  proc.emit('uncaughtException', new Error('corrupt state'))
  assert.deepEqual(proc.exitCodes, [1])
  assert.equal(logger.entries[0].level, 'fatal')
})

test('SIGTERM closes sockets via hub.shutdown and exits 0 without calling stop (no logout)', async () => {
  const proc = fakeProcess()
  const calls = []
  const server = {
    close() { calls.push('server.close') },
    closeAllConnections() { calls.push('closeAllConnections') },
  }
  const hub = {
    shutdown: async () => { calls.push('hub.shutdown') },
    stop: async () => { calls.push('hub.stop') },
  }
  installProcessHandlers({ logger: recorder(), server, hub, proc })

  proc.emit('SIGTERM')
  // Let the async shutdown chain finish.
  await new Promise((resolve) => setImmediate(resolve))
  await new Promise((resolve) => setImmediate(resolve))

  assert.deepEqual(calls, ['server.close', 'closeAllConnections', 'hub.shutdown'])
  assert.deepEqual(proc.exitCodes, [0])
})

test('a second signal during shutdown does not start a second shutdown', async () => {
  const proc = fakeProcess()
  let shutdowns = 0
  const hub = { shutdown: async () => { shutdowns += 1 } }
  installProcessHandlers({ logger: recorder(), server: null, hub, proc })
  proc.emit('SIGINT')
  proc.emit('SIGINT')
  await new Promise((resolve) => setImmediate(resolve))
  assert.equal(shutdowns, 1)
})
