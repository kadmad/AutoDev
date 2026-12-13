import { useCallback, useEffect, useState } from 'react'
import { pipelineApi, apiErrorMessage, BrowserSettings } from '../services/api'

interface Props {
  runId: string
}

function timeAgo(iso: string): string {
  const mins = Math.round((Date.now() - new Date(iso).getTime()) / 60000)
  if (mins < 1) return 'just now'
  if (mins < 60) return `${mins}m ago`
  const hrs = Math.round(mins / 60)
  return hrs < 24 ? `${hrs}h ago` : `${Math.round(hrs / 24)}d ago`
}

/**
 * Per-run Playwright options shown in the pipeline header:
 *  - visible browser window vs headless (this run only; used by the testing stage and Retry)
 *  - the project's saved login session (capture once in a real Chrome window, reused by tests)
 */
export default function BrowserTestControls({ runId }: Props) {
  const [settings, setSettings] = useState<BrowserSettings | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const r = await pipelineApi.getBrowserSettings(runId)
      setSettings(r.data)
    } catch {
      // controls stay hidden if the endpoint is unavailable
    }
  }, [runId])

  useEffect(() => {
    load()
  }, [load])

  // While the login window is open, poll until the user closes it and the session is saved
  useEffect(() => {
    if (!settings?.session.capturing) return
    const t = setInterval(load, 3000)
    return () => clearInterval(t)
  }, [settings?.session.capturing, load])

  const act = async (fn: () => Promise<{ data: BrowserSettings }>) => {
    setBusy(true)
    setError(null)
    try {
      const r = await fn()
      setSettings(r.data)
    } catch (e) {
      setError(apiErrorMessage(e, 'Could not update browser test settings'))
    } finally {
      setBusy(false)
    }
  }

  if (!settings) return null
  const { headless, session } = settings

  return (
    <>
      <button
        onClick={() => act(() => pipelineApi.setBrowserHeadless(runId, !headless))}
        disabled={busy}
        title={
          headless
            ? 'Playwright runs headless (no window) — click to watch tests in a visible browser'
            : 'Playwright opens a visible browser window — click to run headless'
        }
        className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-xs font-medium transition-colors disabled:opacity-40 ${
          headless
            ? 'border-gray-200 bg-gray-50 text-gray-600 hover:bg-gray-100'
            : 'border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100'
        }`}
      >
        {headless ? '👻 Headless' : '🖥️ Visible browser'}
      </button>

      {session.capturing ? (
        <span
          className="inline-flex items-center gap-1.5 rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-xs font-medium text-amber-700"
          title="Log in inside the Chrome window AutoDev opened, then close that window to save the session"
        >
          🔑 Log in, then close the window…
        </span>
      ) : (
        <span className="inline-flex items-center gap-1">
          <button
            onClick={() => act(() => pipelineApi.captureBrowserSession(runId))}
            disabled={busy || !settings.login_url}
            title={
              settings.login_url
                ? `Opens Chrome at ${settings.login_url}. Log in (Google sign-in works), then close the window — Playwright tests of this project reuse that login.`
                : "Set the project's Server Port first"
            }
            className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-xs font-medium transition-colors disabled:opacity-40 ${
              session.saved
                ? 'border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100'
                : 'border-orange-200 bg-orange-50 text-orange-700 hover:bg-orange-100'
            }`}
          >
            {session.saved && session.saved_at
              ? `🔑 Login saved ${timeAgo(session.saved_at)} · re-capture`
              : '🔑 Save login for tests'}
          </button>
          {session.saved && (
            <button
              onClick={() => act(() => pipelineApi.clearBrowserSession(runId))}
              disabled={busy}
              title="Forget the saved login session for this project"
              className="rounded-full px-1.5 text-xs text-gray-400 hover:text-red-600 disabled:opacity-40"
            >
              ✕
            </button>
          )}
        </span>
      )}

      {error && <span className="text-xs text-red-600">{error}</span>}
    </>
  )
}
