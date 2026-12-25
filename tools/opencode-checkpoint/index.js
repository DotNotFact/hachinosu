// Hachinosu OpenCode V2 compaction hook.
// Writes a deterministic checkpoint outside the chat and adds its exact identifiers
// to the compaction request. Any failure leaves OpenCode's built-in compaction untouched.
import { spawnSync } from "node:child_process"
import fs from "node:fs"
import path from "node:path"

function safeName(value) {
  const cleaned = String(value ?? "session").replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 64)
  return cleaned || "session"
}

function checkpointDir(root, sessionID) {
  const stamp = new Date().toISOString().replace(/[-:]/g, "").replace(/\.\d+Z$/, "Z")
  const suffix = `${process.pid}-${Math.random().toString(36).slice(2, 8)}`
  return path.join(root, "state", "checkpoints", "opencode", `${safeName(sessionID)}-${stamp}-${suffix}`)
}

function resolveRoot(ctx) {
  const configured = ctx?.options?.root
  if (typeof configured === "string" && configured) return path.resolve(configured)
  if (ctx?.location?.directory) return path.resolve(ctx.location.directory)
  return process.cwd()
}

function resolveScript(ctx, root) {
  const configured = ctx?.options?.compactionScript
  if (typeof configured === "string" && configured) return path.resolve(root, configured)
  return path.join(root, "tools", "compaction.py")
}

function resolvePython(ctx) {
  const configured = ctx?.options?.python
  if (typeof configured === "string" && configured) return configured
  return process.env.HACHINOSU_PYTHON || "python"
}

function removeEmptyParents(start, root) {
  const stop = path.resolve(root)
  let current = path.resolve(start)
  while (current !== stop && current.startsWith(stop + path.sep)) {
    try {
      if (!fs.statSync(current).isDirectory()) return
      if (fs.readdirSync(current).length > 0) return
      fs.rmdirSync(current)
    } catch {
      return
    }
    current = path.dirname(current)
  }
}

function cleanupOutput(output, root) {
  try {
    fs.rmSync(output, { recursive: true, force: true })
  } catch {
    // Best effort only: a leftover path must never break OpenCode compaction.
  }
  removeEmptyParents(path.dirname(output), root)
}

function failureReason(proc, timeout) {
  const parts = []
  if (proc.error) {
    if (proc.error.code === "ETIMEDOUT") parts.push(`timeout after ${timeout}ms (ETIMEDOUT)`)
    else parts.push(proc.error.code || proc.error.message || "process error")
  }
  if (proc.signal) parts.push(`signal ${proc.signal}`)
  if (proc.status !== null && proc.status !== undefined) parts.push(`exit ${proc.status}`)
  const stderr = String(proc.stderr || "").trim().replace(/\s+/g, " ").slice(0, 500)
  if (stderr) parts.push(stderr)
  return parts.join(": ") || "unknown error"
}

export function buildCompactionArgs(root, script, output) {
  return ["-X", "utf8", "-B", script, "hook", "--root", root, "--input", "-", "--output", output]
}

export default {
  id: "hachinosu-checkpoint",
  async setup(ctx) {
    const root = resolveRoot(ctx)
    const script = resolveScript(ctx, root)
    const python = resolvePython(ctx)
    const configuredTimeout = Number(ctx?.options?.timeoutMs)
    const timeout = Number.isFinite(configuredTimeout)
      ? Math.max(1000, Math.min(configuredTimeout, 120000))
      : 30000
    const warn = (message) => {
      console.warn(`[hachinosu-checkpoint] checkpoint skipped: ${message}`)
    }
    await ctx.session.hook("compaction", async (event) => {
      let output = null
      try {
        if (!fs.existsSync(script)) return
        const messages = Array.isArray(event?.messages) ? event.messages : null
        if (!messages || messages.length === 0) return
        output = checkpointDir(root, event.sessionID)
        const proc = spawnSync(python, buildCompactionArgs(root, script, output), {
          cwd: root,
          input: JSON.stringify({ messages }),
          encoding: "utf-8",
          timeout,
          maxBuffer: 32 * 1024 * 1024,
          env: { ...process.env, PYTHONUTF8: "1" },
          windowsHide: true,
        })
        if (proc.error || proc.status !== 0) {
          warn(failureReason(proc, timeout))
          cleanupOutput(output, root)
          return
        }
        let result
        try {
          result = JSON.parse(proc.stdout)
        } catch (err) {
          warn(`invalid JSON from compaction.py: ${err?.message || "parse error"}`)
          cleanupOutput(output, root)
          return
        }
        if (typeof result?.summary !== "string" || !result.summary.trim()) {
          warn("empty summary from compaction.py")
          cleanupOutput(output, root)
          return
        }
        if (!Array.isArray(event.system)) {
          warn("event.system is not an array; summary not added")
          return
        }
        event.system.push({ type: "text", text: result.summary })
      } catch (err) {
        warn(err?.message || "error")
        if (output) cleanupOutput(output, root)
      }
    })
  },
}
