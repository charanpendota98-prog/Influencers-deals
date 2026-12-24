// runtime.js — process-level policy for the WhatsApp hub.
//
// Baileys and the HTTP layer can reject a promise that nothing awaits. Node 20
// terminates the process on such a rejection by default, which would disconnect
// every paired WhatsApp session. The hub therefore logs the rejection and keeps
// serving. A real uncaught exception leaves state unknown, so that one still
// exits and lets the supervisor restart the service.
//
// A deliberate stop (SIGTERM/SIGINT) closes sockets WITHOUT logging the phone
// out: the saved credentials stay on disk and the next boot resumes them.

export const SHUTDOWN_SIGNALS = Object.freeze(['SIGTERM', 'SIGINT'])

export function installProcessHandlers({
  logger,
  server,
  hub,
  proc = process,
  shutdownTimeoutMs = 5000,
} = {}) {
  let closing = null

  proc.on('unhandledRejection', (reason) => {
    logger.error({ err: reason }, 'unhandled promise rejection; the hub keeps running')
  })

  proc.on('uncaughtException', (error) => {
    logger.fatal({ err: error }, 'uncaught exception; exiting so the supervisor restarts the hub')
    proc.exit(1)
  })

  const shutdown = (signal) => {
    if (closing) return closing
    closing = (async () => {
      logger.info({ signal }, 'shutting down the WhatsApp hub (sessions stay paired)')
      const timer = setTimeout(() => proc.exit(0), shutdownTimeoutMs)
      timer.unref?.()
      if (server) {
        server.close()
        // Server-Sent Event streams never end on their own; drop them so close can finish.
        server.closeAllConnections?.()
      }
      try {
        await hub?.shutdown?.()
      } catch (error) {
        logger.warn({ err: error }, 'error while closing WhatsApp sockets')
      }
      clearTimeout(timer)
      proc.exit(0)
    })()
    return closing
  }

  for (const signal of SHUTDOWN_SIGNALS) {
    proc.once(signal, () => { void shutdown(signal) })
  }

  return { shutdown }
}
