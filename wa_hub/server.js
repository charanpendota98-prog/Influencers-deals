// server.js — entry point for the WhatsApp hub HTTP API + SSE.
//
// Endpoints are defined in app.js (see the README table). This file only
// validates configuration, wires the real WhatsApp hub, starts the listener,
// resumes saved sessions and installs process-level handling.
//
// Auth: all routes require `Authorization: Bearer <token>` when configured;
// production requires a strong token and loopback-only binding.

import { createApp } from './app.js'
import { logger, hub } from './wa_manager.js'
import { installProcessHandlers } from './runtime.js'
import { validateServerConfig } from './server_security.js'

let serverConfig
try {
  serverConfig = validateServerConfig(process.env)
} catch (error) {
  console.error(`[wa-hub] ${error.message}`)
  process.exit(1)
}

const { token: TOKEN, port: PORT, host: HOST } = serverConfig
const app = createApp({ hub, token: TOKEN, logger })

const server = app.listen(PORT, HOST, () => {
  // Plain console line on purpose: the startup banner must show even at WA_LOG_LEVEL=silent.
  console.log(`[wa-hub] listening on ${HOST}:${PORT}`)
  // Auto-resume any previously paired sessions.
  for (const s of hub.list()) {
    const saved = hub.get(s.key)
    hub.start(s.key, saved?.meta || {}).catch((error) => logger.error({ err: error, key: s.key }, 'session resume failed'))
  }
})

installProcessHandlers({ logger, server, hub })
