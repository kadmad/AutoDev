import { useState, useEffect } from 'react'
import ReactMarkdown from 'react-markdown'
import { TestResult, TestScenario, ScenarioProgress, pipelineApi } from '../services/api'
import { Plus, Pencil, Trash2, Check, X, SkipForward, ChevronDown, ChevronUp, Monitor, RefreshCw, Zap, Database, ExternalLink, Clipboard, Square } from 'lucide-react'

interface Props {
  runId: string
  result: TestResult
  onAction: () => void
  readOnly?: boolean
  appBaseUrl?: string      // e.g. "http://localhost:3000" — used to build clickable links
  testServerUrl?: string   // active server URL kept alive by the pipeline during test_review
  pipelineStatus?: string  // current pipeline status — "testing" means Playwright is running
  scenarioOverrides?: Record<string, string>  // real-time status updates from WebSocket
  scenarioProgress?: Record<string, ScenarioProgress>  // live per-scenario progress from WebSocket
  onStopPlaywright?: () => Promise<void>
  stoppingPlaywright?: boolean
}

// ── URL helpers ───────────────────────────────────────────────────────────────

/** Extract the first URL or relative path from a scenario's text. */
function extractFirstUrl(text: string, baseUrl?: string): string | null {
  if (!text) return null
  // Absolute URL
  const absMatch = text.match(/https?:\/\/[^\s"'<>`\)]+/)
  if (absMatch) return absMatch[0]
  // Relative path like /websites/ or /api/items (needs baseUrl to be useful)
  const relMatch = text.match(/(?:^|[\s→"'`])(\/[a-zA-Z0-9_][a-zA-Z0-9/_\-.?=&#%]*)/)
  if (relMatch) {
    const path = relMatch[1]
    return baseUrl ? `${baseUrl}${path}` : null  // skip relative-only if no baseUrl
  }
  return null
}

/** True when the scenario text describes an HTTP API call (not a browser navigation). */
function looksLikeApiCall(text: string): boolean {
  const lower = text.toLowerCase()
  return /\b(post|put|delete|patch)\b/.test(lower) && /\b(endpoint|api|curl|request|body|payload|json)\b/.test(lower)
}

/** Build a Postman deeplink to import a single request collection via the desktop app. */
function buildPostmanLink(url: string, method = 'GET', body?: string): string {
  const collection = {
    info: { name: 'AutoDev Test', schema: 'https://schema.getpostman.com/json/collection/v2.1.0/collection.json' },
    item: [{
      name: `${method} ${url}`,
      request: {
        method,
        header: [],
        url: { raw: url, host: [url] },
        ...(body && body !== 'none' ? { body: { mode: 'raw', raw: body, options: { raw: { language: 'json' } } } } : {}),
      },
    }],
  }
  try { return `postman://app/collections/import?data=${btoa(JSON.stringify(collection))}` } catch { return '' }
}

/** Build a curl command string for an API scenario. */
function buildCurlCmd(url: string, method = 'GET', body?: string): string {
  let cmd = `curl -X ${method} "${url}"`
  if (body && body !== 'none') cmd += ` -H "Content-Type: application/json" -d '${body}'`
  return cmd
}

function newScenario(type: 'playwright' | 'manual' | 'api' = 'manual'): TestScenario {
  return {
    id: `s-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
    name: '',
    steps: '',
    expected: '',
    status: 'pending',
    type,
  }
}

function buildFailedSummary(
  playwrightScenarios: TestScenario[],
  manualScenarios: TestScenario[],
  result?: TestResult,
  apiScenarios: TestScenario[] = [],
): string {
  const parts: string[] = []

  const failedPlaywright = playwrightScenarios.filter((s) => s.status === 'failed')
  if (failedPlaywright.length > 0) {
    const lines = failedPlaywright.map((s, i) => {
      let text = `${i + 1}. ${s.name}`
      if (s.steps) text += `\n   Steps: ${s.steps}`
      if (s.expected) text += `\n   Expected: ${s.expected}`
      return text
    })
    parts.push(`The following automated Playwright tests FAILED and need code fixes:\n\n${lines.join('\n\n')}`)
  }

  if (result?.browser_test_status === 'failed' && result.browser_test_output) {
    parts.push(`Full automated browser test report:\n\n${result.browser_test_output}`)
  }

  const failedApi = apiScenarios.filter((s) => s.status === 'failed')
  if (failedApi.length > 0) {
    const lines = failedApi.map((s, i) => {
      let text = `${i + 1}. [API] ${s.method} ${s.url} — ${s.name}`
      if (s.actual_status !== undefined) text += `\n   HTTP: got ${s.actual_status}, expected ${s.expected_status}`
      if (s.db_collection && s.db_actual) text += `\n   DB (${s.db_collection}): ${s.db_actual}`
      return text
    })
    parts.push(`The following API tests FAILED (curl + MongoDB check):\n\n${lines.join('\n\n')}`)
  }

  const failedManual = manualScenarios.filter((s) => s.status === 'failed')
  if (failedManual.length > 0) {
    const lines = failedManual.map((s, i) => {
      let text = `${i + 1}. ${s.name}`
      if (s.steps) text += `\n   Steps: ${s.steps}`
      if (s.expected) text += `\n   Expected: ${s.expected}`
      return text
    })
    parts.push(`The following manual test cases FAILED:\n\n${lines.join('\n\n')}`)
  }

  return parts.join('\n\n---\n\n')
}

// ── Brewing bubbles animation (shown while playwright tests are running) ─────
function BrewingBubbles() {
  const dots = [
    { sz: 7,  l: 0,  delay: '0s',    dur: '1.9s', color: '#6366f1' },
    { sz: 5,  l: 11, delay: '0.45s', dur: '2.2s', color: '#818cf8' },
    { sz: 9,  l: 21, delay: '0.85s', dur: '1.7s', color: '#a78bfa' },
    { sz: 5,  l: 32, delay: '0.25s', dur: '2.4s', color: '#6366f1' },
    { sz: 7,  l: 6,  delay: '1.15s', dur: '2.0s', color: '#c084fc' },
    { sz: 4,  l: 27, delay: '0.65s', dur: '1.6s', color: '#818cf8' },
  ]
  return (
    <span style={{ position: 'relative', display: 'inline-block', width: 44, height: 20, verticalAlign: 'middle' }}>
      <style>{`
        @keyframes brew-float {
          0%   { transform: translateY(2px) scale(1);    opacity: 0.9; }
          60%  { opacity: 0.75; }
          100% { transform: translateY(-20px) scale(0.15); opacity: 0; }
        }
      `}</style>
      {dots.map((d, i) => (
        <span
          key={i}
          style={{
            position: 'absolute',
            bottom: 0,
            left: d.l,
            width: d.sz,
            height: d.sz,
            borderRadius: '50%',
            background: d.color,
            animation: `brew-float ${d.dur} ${d.delay} ease-out infinite`,
            display: 'inline-block',
          }}
        />
      ))}
    </span>
  )
}

// ── API Test card ──────────────────────────────────────────────────────────────
function APITestCard({ scenario, idx }: { scenario: TestScenario; idx: number }) {
  const [expanded, setExpanded] = useState(false)
  const status = scenario.status

  const methodColors: Record<string, string> = {
    GET: 'bg-blue-100 text-blue-700',
    POST: 'bg-green-100 text-green-700',
    PUT: 'bg-yellow-100 text-yellow-700',
    PATCH: 'bg-orange-100 text-orange-700',
    DELETE: 'bg-red-100 text-red-700',
  }
  const methodCls = methodColors[scenario.method ?? 'GET'] ?? 'bg-gray-100 text-gray-700'

  const statusCls =
    status === 'passed'
      ? 'bg-green-100 text-green-700 border-green-200'
      : status === 'failed'
      ? 'bg-red-100 text-red-600 border-red-200'
      : status === 'skipped'
      ? 'bg-gray-100 text-gray-400 border-gray-200'
      : 'bg-gray-100 text-gray-500 border-gray-200'

  const cardBorder =
    status === 'passed'
      ? 'border-green-200 bg-green-50'
      : status === 'failed'
      ? 'border-red-200 bg-red-50'
      : 'border-gray-200 bg-white'

  const httpOk = scenario.actual_status === scenario.expected_status
  const dbOk = !scenario.db_collection || scenario.db_collection === ''
    || (scenario.db_actual && scenario.db_actual !== 'null' && scenario.db_actual !== 'timeout')

  return (
    <div className={`rounded-lg border p-3.5 transition-colors ${cardBorder}`}>
      <div className="flex items-start justify-between gap-2">
        <div className="flex items-start gap-2 min-w-0 flex-1">
          <span className="text-xs text-gray-400 font-mono mt-0.5 shrink-0">{idx + 1}</span>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-1.5 flex-wrap">
              {scenario.method && (
                <span className={`rounded px-1.5 py-0.5 text-xs font-bold font-mono ${methodCls}`}>
                  {scenario.method}
                </span>
              )}
              <span className="text-xs font-mono text-gray-500 truncate">{scenario.url}</span>
            </div>
            <p className={`text-sm font-medium mt-0.5 ${status === 'passed' ? 'text-green-800' : status === 'failed' ? 'text-red-800' : 'text-gray-800'}`}>
              {scenario.name}
            </p>
          </div>
        </div>
        <span className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-semibold shrink-0 ${statusCls}`}>
          {status === 'passed' ? 'PASSED' : status === 'failed' ? 'FAILED' : status === 'skipped' ? 'SKIPPED' : 'PENDING'}
        </span>
      </div>

      {/* Result summary row */}
      {(scenario.actual_status !== undefined || scenario.db_collection) && (
        <div className="flex items-center gap-3 mt-2 text-xs">
          {scenario.actual_status !== undefined && (
            <span className={`flex items-center gap-1 ${httpOk ? 'text-green-600' : 'text-red-600'}`}>
              <Zap className="h-3 w-3" />
              HTTP {scenario.actual_status} {httpOk ? '✓' : `(expected ${scenario.expected_status})`}
            </span>
          )}
          {scenario.db_collection && scenario.db_collection !== '' && (
            <span className={`flex items-center gap-1 ${dbOk ? 'text-green-600' : 'text-red-600'}`}>
              <Database className="h-3 w-3" />
              {scenario.db_collection} {dbOk ? '✓' : '✗'}
            </span>
          )}
        </div>
      )}

      {/* Expand for full details */}
      <button
        onClick={() => setExpanded((v) => !v)}
        className="flex items-center gap-1 text-xs text-gray-400 hover:text-gray-600 mt-2 self-start"
      >
        {expanded ? <ChevronUp className="h-3 w-3" /> : <ChevronDown className="h-3 w-3" />}
        {expanded ? 'Hide details' : 'Show details'}
      </button>

      {expanded && (
        <div className="mt-2 rounded bg-white border border-gray-100 p-2.5 space-y-2 text-xs font-mono">
          {scenario.body && scenario.body !== 'none' && (
            <div>
              <p className="font-semibold text-gray-500 mb-0.5 font-sans">Request Body</p>
              <pre className="text-gray-700 whitespace-pre-wrap break-all">{scenario.body}</pre>
            </div>
          )}
          {scenario.actual_response && (
            <div>
              <p className="font-semibold text-gray-500 mb-0.5 font-sans">Response</p>
              <pre className="text-gray-700 whitespace-pre-wrap break-all max-h-32 overflow-auto">{scenario.actual_response}</pre>
            </div>
          )}
          {scenario.db_query && scenario.db_query !== 'skip' && (
            <div>
              <p className="font-semibold text-gray-500 mb-0.5 font-sans">DB Query ({scenario.db_database}.{scenario.db_collection})</p>
              <pre className="text-gray-600">{scenario.db_query}</pre>
            </div>
          )}
          {scenario.db_actual && (
            <div>
              <p className="font-semibold text-gray-500 mb-0.5 font-sans">DB Result</p>
              <pre className={`whitespace-pre-wrap break-all max-h-40 overflow-auto ${scenario.db_actual === 'null' || scenario.db_actual === 'timeout' ? 'text-red-500' : 'text-green-700'}`}>
                {scenario.db_actual}
              </pre>
            </div>
          )}
          {scenario.db_expected_fields && scenario.db_expected_fields !== 'skip' && (
            <div>
              <p className="font-semibold text-gray-500 mb-0.5 font-sans">Expected DB Fields</p>
              <pre className="text-gray-600">{scenario.db_expected_fields}</pre>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// ── Live progress bar ────────────────────────────────────────────────────────
/** Fill fraction: finished planned steps, plus a partial fill within the current step that grows with
 *  each browser action (never reaching the next step), capped below 100% until the scenario ends. */
function progressFraction(p: ScenarioProgress): number {
  if (p.state !== 'running') return 1
  const done = p.step / p.total
  const withinStep = (1 - Math.pow(0.75, p.stepActions)) * 0.9 / p.total
  return Math.min(0.97, done + withinStep)
}

function fmtElapsed(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

function ScenarioProgressBar({ progress, queued }: { progress?: ScenarioProgress; queued: boolean }) {
  const running = progress?.state === 'running'
  const [now, setNow] = useState(Date.now())
  useEffect(() => {
    if (!running) return
    const t = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(t)
  }, [running])

  if (!progress) {
    if (!queued) return null
    return (
      <div className="space-y-1">
        <div className="h-1.5 w-full rounded-full bg-gray-200" />
        <p className="text-[11px] text-gray-400">Queued — waiting for earlier scenarios</p>
      </div>
    )
  }
  const pct = Math.round(progressFraction(progress) * 100)
  const barCls = progress.state === 'passed' ? 'bg-green-500' : progress.state === 'failed' ? 'bg-red-500' : 'bg-blue-500'
  const elapsed = fmtElapsed((running ? now : progress.updatedAt) - progress.startedAt)
  return (
    <div className="space-y-1">
      <div className="h-1.5 w-full overflow-hidden rounded-full bg-gray-200">
        <div
          className={`h-full rounded-full transition-all duration-500 ${barCls} ${running ? 'animate-pulse' : ''}`}
          style={{ width: `${pct}%` }}
        />
      </div>
      <div className="flex items-center justify-between gap-2 text-[11px]">
        <span className={`truncate ${running ? 'text-blue-700' : 'text-gray-500'}`} title={progress.action}>
          {running
            ? `Step ${Math.min(progress.step + 1, progress.total)}/${progress.total}${progress.action ? ` · ${progress.action}` : ''}`
            : `${progress.total}/${progress.total} steps · ${progress.actions} browser actions`}
        </span>
        <span className="shrink-0 font-mono text-gray-400">{pct}% · {elapsed}</span>
      </div>
    </div>
  )
}

// ── Playwright scenario card ──────────────────────────────────────────────────
function PlaywrightCard({
  scenario,
  idx,
  readOnly,
  retrying,
  progress,
  onEdit,
  onDelete,
  onRetry,
}: {
  scenario: TestScenario
  idx: number
  readOnly?: boolean
  retrying?: boolean
  progress?: ScenarioProgress
  onEdit: (s: TestScenario) => void
  onDelete: (id: string) => void
  onRetry: (id: string) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const status = retrying ? 'running' : scenario.status

  const statusCls =
    retrying
      ? 'bg-blue-100 text-blue-600 border-blue-200'
      : status === 'passed'
      ? 'bg-green-100 text-green-700 border-green-200'
      : status === 'failed'
      ? 'bg-red-100 text-red-600 border-red-200'
      : 'bg-gray-100 text-gray-500 border-gray-200'

  const cardBorder =
    retrying
      ? 'border-blue-200 bg-blue-50'
      : status === 'passed'
      ? 'border-green-200 bg-green-50'
      : status === 'failed'
      ? 'border-red-200 bg-red-50'
      : 'border-gray-200 bg-white'

  return (
    <div className={`rounded-lg border p-3.5 flex flex-col gap-2 transition-colors ${cardBorder}`}>
      <div className="flex items-start justify-between gap-2">
        <div className="flex items-start gap-2 min-w-0 flex-1">
          <span className="text-xs text-gray-400 font-mono mt-0.5 shrink-0">{idx + 1}</span>
          <span
            className={`font-medium text-sm leading-snug ${
              retrying
                ? 'text-blue-700'
                : status === 'passed'
                ? 'text-green-800'
                : status === 'failed'
                ? 'text-red-800'
                : 'text-gray-800'
            }`}
          >
            {scenario.name}
          </span>
        </div>
        <div className="flex items-center gap-1 shrink-0">
          <span className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-semibold ${statusCls}`}>
            {retrying && <RefreshCw className="h-3 w-3 animate-spin" />}
            {retrying ? 'RUNNING…' : status === 'passed' ? 'PASSED' : status === 'failed' ? 'FAILED' : 'PENDING'}
          </span>
          {!readOnly && !retrying && (
            <>
              {(scenario.status === 'failed' || scenario.status === 'pending') && (
                <button
                  onClick={() => onRetry(scenario.id)}
                  className="rounded p-1 text-gray-300 hover:text-blue-600 hover:bg-blue-50"
                  title="Retry this test"
                >
                  <RefreshCw className="h-3.5 w-3.5" />
                </button>
              )}
              <button
                onClick={() => onEdit(scenario)}
                className="rounded p-1 text-gray-300 hover:text-blue-600 hover:bg-blue-50"
                title="Edit"
              >
                <Pencil className="h-3.5 w-3.5" />
              </button>
              <button
                onClick={() => onDelete(scenario.id)}
                className="rounded p-1 text-gray-300 hover:text-red-500 hover:bg-red-50"
                title="Delete"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </>
          )}
        </div>
      </div>

      {/* Live progress: shown while this scenario runs / is queued, and kept after it finishes */}
      {(retrying || progress) && (() => {
        // A retry that hasn't started yet must not show the previous attempt's finished bar
        const live = retrying && progress?.state !== 'running' ? undefined : progress
        return <ScenarioProgressBar progress={live} queued={!!retrying && !live} />
      })()}

      {/* Why it failed — from the report's Result line, or the live END marker reason */}
      {!retrying && status === 'failed' && (scenario.result || (progress?.state === 'failed' && progress.action)) && (
        <div className="rounded border border-red-200 bg-white px-2.5 py-2 text-xs">
          <p className="font-semibold text-red-700 mb-0.5">Why it failed</p>
          <p className="text-red-900 whitespace-pre-line">{scenario.result || progress?.action}</p>
        </div>
      )}

      {(scenario.steps || scenario.expected || (scenario.result && status !== 'failed')) && (
        <button
          onClick={() => setExpanded((v) => !v)}
          className="flex items-center gap-1 text-xs text-gray-400 hover:text-gray-600 self-start"
        >
          {expanded ? <ChevronUp className="h-3 w-3" /> : <ChevronDown className="h-3 w-3" />}
          {expanded ? 'Hide details' : 'Show details'}
        </button>
      )}

      {expanded && (
        <div className="rounded bg-white border border-gray-100 p-2.5 space-y-1.5 text-xs">
          {scenario.steps && (
            <div>
              <p className="font-semibold text-gray-500 mb-0.5">Steps</p>
              <p className="text-gray-700 whitespace-pre-line">{scenario.steps}</p>
            </div>
          )}
          {scenario.expected && (
            <div>
              <p className="font-semibold text-gray-500 mb-0.5">Expected</p>
              <p className="text-gray-700 whitespace-pre-line">{scenario.expected}</p>
            </div>
          )}
          {scenario.result && status !== 'failed' && (
            <div>
              <p className="font-semibold text-gray-500 mb-0.5">Observed</p>
              <p className="text-gray-700 whitespace-pre-line">{scenario.result}</p>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// ── Edit modal/inline ─────────────────────────────────────────────────────────
function EditModal({
  draft,
  onChange,
  onSave,
  onCancel,
}: {
  draft: Partial<TestScenario>
  onChange: (patch: Partial<TestScenario>) => void
  onSave: () => void
  onCancel: () => void
}) {
  return (
    <div className="rounded-lg border border-blue-200 bg-blue-50 p-3 space-y-2">
      <input
        autoFocus
        className="w-full rounded border px-2 py-1.5 text-sm font-medium focus:outline-none focus:ring-2 focus:ring-blue-300"
        value={draft.name ?? ''}
        onChange={(e) => onChange({ name: e.target.value })}
        placeholder="Test case name *"
      />
      <textarea
        className="w-full rounded border px-2 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-blue-300"
        rows={2}
        value={draft.steps ?? ''}
        onChange={(e) => onChange({ steps: e.target.value })}
        placeholder="Steps to reproduce (optional)"
      />
      <input
        className="w-full rounded border px-2 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-blue-300"
        value={draft.expected ?? ''}
        onChange={(e) => onChange({ expected: e.target.value })}
        placeholder="Expected result (optional)"
      />
      <div className="flex gap-2">
        <button
          onClick={onSave}
          disabled={!draft.name?.trim()}
          className="rounded bg-green-600 px-3 py-1.5 text-xs text-white hover:bg-green-700 disabled:opacity-40"
        >
          Save
        </button>
        <button onClick={onCancel} className="rounded border px-3 py-1.5 text-xs text-gray-500 hover:bg-gray-50">
          Cancel
        </button>
      </div>
    </div>
  )
}

// ── Main component ────────────────────────────────────────────────────────────
export default function TestResults({ runId, result, onAction, readOnly, appBaseUrl, testServerUrl, pipelineStatus, scenarioOverrides, scenarioProgress, onStopPlaywright, stoppingPlaywright }: Props) {
  const [scenarios, setScenarios] = useState<TestScenario[]>([])
  const [editingId, setEditingId] = useState<string | null>(null)
  const [editDraft, setEditDraft] = useState<Partial<TestScenario>>({})
  const [expandedId, setExpandedId] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [showReworkForm, setShowReworkForm] = useState(false)
  const [reworkFeedback, setReworkFeedback] = useState('')
  const [browserExpanded, setBrowserExpanded] = useState(false)
  const [retryingIds, setRetryingIds] = useState<Set<string>>(new Set())
  const [copiedCurlId, setCopiedCurlId] = useState<string | null>(null)
  const [serverRunning, setServerRunning] = useState(false)
  const [serverStarting, setServerStarting] = useState(false)
  const [serverError, setServerError] = useState<string | null>(null)
  const [liveServerUrl, setLiveServerUrl] = useState<string | null>(testServerUrl ?? null)

  // Editable base URL for manual test links — persists per pipeline run in localStorage
  // testServerUrl (pipeline-managed) takes priority over appBaseUrl (project server_port)
  const lsKey = `autodev:baseUrl:${runId}`
  const [baseUrl, setBaseUrl] = useState<string>(() => {
    const stored = localStorage.getItem(lsKey)
    if (stored) return stored
    return testServerUrl ?? appBaseUrl ?? 'http://localhost:3000'
  })
  // Sync when the pipeline starts its server (testServerUrl becomes available)
  useEffect(() => {
    if (testServerUrl && !localStorage.getItem(lsKey)) {
      setBaseUrl(testServerUrl)
    } else if (appBaseUrl && !localStorage.getItem(lsKey) && !testServerUrl) {
      setBaseUrl(appBaseUrl)
    }
  }, [testServerUrl, appBaseUrl, lsKey])

  // Poll server status once on mount
  useEffect(() => {
    pipelineApi.testServerStatus(runId).then((r) => {
      setServerRunning(r.data.running)
      if (r.data.url) setLiveServerUrl(r.data.url)
    }).catch(() => {})
  }, [runId])

  useEffect(() => {
    if (result.scenarios) {
      try {
        setScenarios(JSON.parse(result.scenarios))
      } catch {
        setScenarios([])
      }
    } else {
      setScenarios([])
    }
  }, [result.scenarios])

  // Split into playwright / api / manual
  const playwrightScenarios = scenarios.filter((s) => s.type === 'playwright')
  const apiScenarios = scenarios.filter((s) => s.type === 'api')
  const manualScenarios = scenarios.filter((s) => s.type !== 'playwright' && s.type !== 'api')

  // True when the pipeline is actively running Playwright tests in the background.
  // "testing" is also the human-review gate, so once the backend has recorded a browser test outcome
  // (passed / failed / skipped — e.g. no server configured) the tests are no longer running.
  const isPlaywrightActivelyRunning =
    pipelineStatus === 'testing' && playwrightScenarios.length > 0 && !result.browser_test_status

  // Merge real-time overrides into playwright scenarios for display
  const playwrightDisplay = playwrightScenarios.map((s) => {
    if (isPlaywrightActivelyRunning && retryingIds.size === 0) {
      // Override status: if we have a real-time update use it, otherwise show "pending" (in progress)
      const liveStatus = scenarioOverrides?.[s.id]
      return { ...s, status: (liveStatus ?? 'pending') as TestScenario['status'] }
    }
    return s
  })

  // Show brewing animation while playwright tests are still running / being retried
  const isPlaywrightRunning =
    isPlaywrightActivelyRunning ||
    (playwrightScenarios.length > 0 && !result.browser_test_status) ||
    retryingIds.size > 0

  // ── Row / card actions ─────────────────────────────────────────────────────
  const markPass = (id: string) =>
    setScenarios((prev) =>
      prev.map((s) => (s.id === id ? { ...s, status: s.status === 'passed' ? 'pending' : 'passed' } : s)),
    )

  const markFail = (id: string) =>
    setScenarios((prev) =>
      prev.map((s) => (s.id === id ? { ...s, status: s.status === 'failed' ? 'pending' : 'failed' } : s)),
    )

  const startEdit = (s: TestScenario) => {
    setEditingId(s.id)
    setEditDraft({ name: s.name, steps: s.steps ?? '', expected: s.expected ?? '' })
  }

  const commitEdit = () => {
    if (!editingId) return
    setScenarios((prev) => prev.map((s) => (s.id === editingId ? { ...s, ...editDraft } : s)))
    setEditingId(null)
    setEditDraft({})
  }

  const cancelEdit = () => {
    setEditingId(null)
    setEditDraft({})
  }

  const deleteScenario = (id: string) => setScenarios((prev) => prev.filter((s) => s.id !== id))

  const addManualRow = () => {
    const s = newScenario('manual')
    setScenarios((prev) => [...prev, s])
    setEditingId(s.id)
    setEditDraft({ name: '', steps: '', expected: '' })
  }

  const retryScenario = async (id: string) => {
    setRetryingIds((prev) => new Set([...prev, id]))
    try {
      const resp = await pipelineApi.retryPlaywright(runId, [id])
      const updated: TestScenario[] = JSON.parse(resp.data.scenarios)
      setScenarios(updated)
    } catch {
      // Keep existing status on error — user can try again
    } finally {
      setRetryingIds((prev) => {
        const next = new Set(prev)
        next.delete(id)
        return next
      })
    }
  }

  const retryAllFailed = async () => {
    const failedIds = playwrightScenarios.filter((s) => s.status === 'failed').map((s) => s.id)
    if (!failedIds.length) return
    setRetryingIds(new Set(failedIds))
    try {
      const resp = await pipelineApi.retryPlaywright(runId, failedIds)
      const updated: TestScenario[] = JSON.parse(resp.data.scenarios)
      setScenarios(updated)
    } catch {
      // keep existing on error
    } finally {
      setRetryingIds(new Set())
    }
  }

  const openReworkForm = () => {
    setReworkFeedback(buildFailedSummary(playwrightScenarios, manualScenarios, result, apiScenarios))
    setShowReworkForm(true)
  }

  // ── API calls ───────────────────────────────────────────────────────────────
  const saveScenarios = async () => {
    setSaving(true)
    try {
      await pipelineApi.updateScenarios(runId, scenarios)
    } finally {
      setSaving(false)
    }
  }

  const handleApprove = async () => {
    setLoading(true)
    try {
      const final = scenarios.map((s) => (s.status === 'pending' ? { ...s, status: 'failed' as const } : s))
      await pipelineApi.approveTests(runId, final)
      onAction()
    } finally {
      setLoading(false)
    }
  }

  const handleSkip = async () => {
    setLoading(true)
    try {
      await pipelineApi.skipTests(runId)
      onAction()
    } finally {
      setLoading(false)
    }
  }

  const handleRework = async () => {
    if (!reworkFeedback.trim()) return
    setLoading(true)
    try {
      await pipelineApi.reworkTests(runId, reworkFeedback)
      onAction()
    } finally {
      setLoading(false)
    }
  }

  // ── Derived ─────────────────────────────────────────────────────────────────
  const manualPassed = manualScenarios.filter((s) => s.status === 'passed').length
  const manualFailed = manualScenarios.filter((s) => s.status === 'failed').length
  const manualTotal = manualScenarios.length

  const playwrightPassed = playwrightDisplay.filter((s) => s.status === 'passed').length
  const playwrightFailed = playwrightDisplay.filter((s) => s.status === 'failed').length
  const playwrightPending = playwrightDisplay.filter((s) => s.status === 'pending').length

  const apiPassed = apiScenarios.filter((s) => s.status === 'passed').length
  const apiFailed = apiScenarios.filter((s) => s.status === 'failed').length

  const hasFailed = manualFailed > 0 || playwrightFailed > 0 || apiFailed > 0
  const allManualPassed = manualTotal > 0 && manualPassed === manualTotal
  const allPassed =
    (manualTotal === 0 || allManualPassed) &&
    (playwrightScenarios.length === 0 || playwrightFailed === 0) &&
    (apiScenarios.length === 0 || apiFailed === 0)

  return (
    <div className="rounded-xl border bg-white p-5 space-y-5">

      {/* ── Playwright Automated Tests ── */}
      {playwrightScenarios.length > 0 && (
        <div>
          <div className="flex items-center justify-between mb-3">
            <div className="flex items-center gap-2 flex-wrap">
              <Monitor className="h-4 w-4 text-indigo-500" />
              <h3 className="font-semibold text-gray-900">Playwright Automated Tests</h3>
              {isPlaywrightRunning && <BrewingBubbles />}
              <span className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-semibold ${
                isPlaywrightActivelyRunning
                  ? 'bg-blue-100 text-blue-700'
                  : playwrightFailed > 0
                  ? 'bg-red-100 text-red-600'
                  : playwrightPassed === playwrightScenarios.length
                  ? 'bg-green-100 text-green-700'
                  : 'bg-gray-100 text-gray-500'
              }`}>
                {isPlaywrightActivelyRunning
                  ? `${playwrightPassed} passed · ${playwrightPending} pending`
                  : `${playwrightPassed}/${playwrightScenarios.length} passed`}
              </span>
              {/* Stop button — shown while pipeline is actively running tests */}
              {isPlaywrightActivelyRunning && onStopPlaywright && (
                <button
                  onClick={onStopPlaywright}
                  disabled={stoppingPlaywright}
                  className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs font-medium bg-red-100 text-red-700 hover:bg-red-200 disabled:opacity-50"
                >
                  {stoppingPlaywright
                    ? <RefreshCw className="h-3 w-3 animate-spin" />
                    : <Square className="h-3 w-3" />}
                  {stoppingPlaywright ? 'Stopping…' : 'Stop Tests'}
                </button>
              )}
              {!readOnly && !isPlaywrightActivelyRunning && playwrightFailed > 0 && retryingIds.size === 0 && (
                <button
                  onClick={retryAllFailed}
                  className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs font-medium bg-amber-100 text-amber-700 hover:bg-amber-200"
                >
                  <RefreshCw className="h-3 w-3" />
                  Retry {playwrightFailed} failed
                </button>
              )}
              {retryingIds.size > 1 && (
                <span className="inline-flex items-center gap-1 text-xs text-indigo-600">
                  <RefreshCw className="h-3 w-3 animate-spin" />
                  Running {retryingIds.size} tests…
                </span>
              )}
            </div>
            {/* Full report toggle */}
            {result.browser_test_output && (
              <button
                onClick={() => setBrowserExpanded((v) => !v)}
                className="flex items-center gap-1 text-xs text-gray-400 hover:text-gray-600"
              >
                {browserExpanded ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
                {browserExpanded ? 'Hide full report' : 'Full report'}
              </button>
            )}
          </div>

          {/* Overall progress while tests run */}
          {isPlaywrightRunning && playwrightDisplay.length > 0 && (() => {
            const total = playwrightDisplay.length
            const done = playwrightDisplay.filter((s) => s.status === 'passed' || s.status === 'failed').length
            const runningFrac = playwrightDisplay.reduce((acc, s) => {
              const p = scenarioProgress?.[s.id]
              return acc + (p && p.state === 'running' && s.status !== 'passed' && s.status !== 'failed' ? progressFraction(p) : 0)
            }, 0)
            const pct = Math.round(((done + runningFrac) / total) * 100)
            return (
              <div className="mb-3 space-y-1">
                <div className="h-2 w-full overflow-hidden rounded-full bg-gray-200">
                  <div className="h-full rounded-full bg-blue-500 transition-all duration-500" style={{ width: `${pct}%` }} />
                </div>
                <p className="text-xs text-gray-500">{done} of {total} scenarios done · {pct}%</p>
              </div>
            )
          })()}

          {/* Per-scenario cards */}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 mb-3">
            {playwrightDisplay.map((s, idx) =>
              editingId === s.id ? (
                <div key={s.id} className="sm:col-span-2">
                  <EditModal
                    draft={editDraft}
                    onChange={(patch) => setEditDraft((d) => ({ ...d, ...patch }))}
                    onSave={commitEdit}
                    onCancel={cancelEdit}
                  />
                </div>
              ) : (
                <PlaywrightCard
                  key={s.id}
                  scenario={s}
                  idx={idx}
                  readOnly={readOnly}
                  retrying={retryingIds.has(s.id) || (isPlaywrightActivelyRunning && s.status === 'pending')}
                  progress={scenarioProgress?.[s.id]}
                  onEdit={startEdit}
                  onDelete={deleteScenario}
                  onRetry={retryScenario}
                />
              ),
            )}
          </div>

          {/* Full browser test report (collapsible) */}
          {browserExpanded && result.browser_test_output && (
            <div className="rounded-lg border border-gray-200 px-4 py-3 prose prose-sm max-w-none text-gray-700 bg-gray-50">
              <ReactMarkdown>{result.browser_test_output}</ReactMarkdown>
            </div>
          )}
        </div>
      )}

      {/* ── API Tests (curl + MongoDB) ── */}
      {apiScenarios.length > 0 && (
        <div>
          <div className="flex items-center gap-2 mb-3">
            <Zap className="h-4 w-4 text-emerald-500" />
            <h3 className="font-semibold text-gray-900">API Tests</h3>
            <Database className="h-3.5 w-3.5 text-emerald-400" />
            <span className="text-xs text-gray-400">curl + MongoDB</span>
            <span className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-semibold ${
              apiFailed > 0
                ? 'bg-red-100 text-red-600'
                : apiPassed === apiScenarios.length
                ? 'bg-green-100 text-green-700'
                : 'bg-gray-100 text-gray-500'
            }`}>
              {apiPassed}/{apiScenarios.length} passed
            </span>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            {apiScenarios.map((s, idx) => (
              <APITestCard key={s.id} scenario={s} idx={idx} />
            ))}
          </div>
        </div>
      )}

      {/* Legacy "Automated Browser Tests" bar — shown only when no per-scenario playwright cards */}
      {playwrightScenarios.length === 0 &&
        result.browser_test_status &&
        result.browser_test_status !== 'skipped' && (
          <div className="rounded-lg border border-gray-200 overflow-hidden">
            <button
              onClick={() => setBrowserExpanded((v) => !v)}
              className="w-full flex items-center justify-between px-4 py-3 bg-gray-50 hover:bg-gray-100 transition-colors"
            >
              <div className="flex items-center gap-2">
                <Monitor className="h-4 w-4 text-gray-500" />
                <span className="font-medium text-gray-800 text-sm">Automated Browser Tests</span>
                <span
                  className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-semibold ${
                    result.browser_test_status === 'passed'
                      ? 'bg-green-100 text-green-700'
                      : result.browser_test_status === 'failed'
                      ? 'bg-red-100 text-red-600'
                      : 'bg-yellow-100 text-yellow-700'
                  }`}
                >
                  {result.browser_test_status.toUpperCase()}
                </span>
              </div>
              {browserExpanded ? (
                <ChevronUp className="h-4 w-4 text-gray-400" />
              ) : (
                <ChevronDown className="h-4 w-4 text-gray-400" />
              )}
            </button>
            {browserExpanded && result.browser_test_output && (
              <div className="px-4 py-3 prose prose-sm max-w-none text-gray-700">
                <ReactMarkdown>{result.browser_test_output}</ReactMarkdown>
              </div>
            )}
            {browserExpanded && !result.browser_test_output && (
              <div className="px-4 py-3 text-sm text-gray-400">No report output available.</div>
            )}
          </div>
        )}

      {/* ── Manual Testing ── */}
      <div>
        <div className="flex items-center justify-between mb-3">
          <div>
            <h3 className="font-semibold text-gray-900">Manual Testing</h3>
            <p className="text-xs text-gray-500 mt-0.5">
              Mark each scenario as passed or failed. Add extra rows for edge cases.
            </p>
          </div>
          {manualTotal > 0 && (
            <div className="text-right shrink-0 space-y-0.5">
              <div>
                <span className="text-sm font-semibold text-green-700">{manualPassed}</span>
                <span className="text-xs text-gray-400 ml-1">passed</span>
                {manualFailed > 0 && (
                  <>
                    <span className="text-sm font-semibold text-red-600 ml-2">{manualFailed}</span>
                    <span className="text-xs text-gray-400 ml-1">failed</span>
                  </>
                )}
                <span className="text-xs text-gray-400 ml-2">/ {manualTotal}</span>
              </div>
            </div>
          )}
        </div>

        {manualTotal > 0 && (
          <div className="mb-3">
            <div className="h-2 rounded-full bg-gray-100 overflow-hidden flex">
              <div
                className="h-2 bg-green-500 transition-all"
                style={{ width: `${(manualPassed / manualTotal) * 100}%` }}
              />
              <div
                className="h-2 bg-red-400 transition-all"
                style={{ width: `${(manualFailed / manualTotal) * 100}%` }}
              />
            </div>
          </div>
        )}

        {/* Test server start/stop toggle */}
        {(testServerUrl || liveServerUrl) && (
          <div className={`mb-3 flex items-center gap-3 rounded-lg border px-3 py-2 ${
            serverRunning ? 'border-green-200 bg-green-50' : 'border-gray-200 bg-gray-50'
          }`}>
            <span className={`h-2 w-2 rounded-full shrink-0 ${
              serverRunning ? 'bg-green-500 animate-pulse' : 'bg-gray-400'
            }`} />
            <span className={`text-xs font-medium ${serverRunning ? 'text-green-800' : 'text-gray-600'}`}>
              {serverRunning ? 'Server running' : 'Server stopped'}
            </span>
            {serverRunning && liveServerUrl && (
              <a href={liveServerUrl} target="_blank" rel="noopener noreferrer"
                className="text-xs font-mono text-green-700 hover:underline truncate">
                {liveServerUrl}
              </a>
            )}
            {serverError && (
              <span className="text-xs text-red-600 truncate">{serverError}</span>
            )}
            <div className="ml-auto flex items-center gap-2">
              {serverRunning && liveServerUrl && (
                <a href={liveServerUrl} target="_blank" rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 rounded bg-green-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-green-700">
                  <ExternalLink className="h-3 w-3" />
                  Open App
                </a>
              )}
              <button
                disabled={serverStarting}
                onClick={async () => {
                  setServerError(null)
                  if (serverRunning) {
                    // Optimistic stop — update UI immediately, fire request in background
                    setServerRunning(false)
                    pipelineApi.stopTestServer(runId).catch(() => {})
                  } else {
                    setServerStarting(true)
                    try {
                      const r = await pipelineApi.startTestServer(runId)
                      // Backend returns immediately (fire-and-forget). Poll /status until running.
                      if (r.data.url) {
                        setLiveServerUrl(r.data.url)
                        setBaseUrl(r.data.url)
                        localStorage.setItem(lsKey, r.data.url)
                      }
                      // Poll up to 60s for the server to become ready
                      let ready = false
                      for (let i = 0; i < 60; i++) {
                        await new Promise(res => setTimeout(res, 1000))
                        try {
                          const s = await pipelineApi.testServerStatus(runId)
                          if (s.data.running) { ready = true; break }
                        } catch { /* keep polling */ }
                      }
                      if (ready) {
                        setServerRunning(true)
                      } else {
                        setServerError('Server did not start in time. Check logs.')
                      }
                    } catch (e: any) {
                      setServerError(e?.response?.data?.detail ?? 'Failed to start server')
                    } finally { setServerStarting(false) }
                  }
                }}
                className={`inline-flex items-center gap-1.5 rounded px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50 ${
                  serverRunning ? 'bg-red-500 hover:bg-red-600' : 'bg-blue-600 hover:bg-blue-700'
                }`}
              >
                {serverStarting ? (
                  <RefreshCw className="h-3 w-3 animate-spin" />
                ) : serverRunning ? (
                  <Square className="h-3 w-3" />
                ) : (
                  <Zap className="h-3 w-3" />
                )}
                {serverStarting ? (serverRunning ? 'Stopping…' : 'Starting…') : serverRunning ? 'Stop Server' : 'Start Server'}
              </button>
            </div>
          </div>
        )}

        {/* Editable base URL — used to build "Open in Browser" links */}
        <div className="mb-2 flex items-center gap-2">
          <span className="text-xs text-gray-500 shrink-0">App URL:</span>
          <input
            type="text"
            value={baseUrl}
            onChange={(e) => {
              setBaseUrl(e.target.value)
              localStorage.setItem(lsKey, e.target.value)
            }}
            className="flex-1 rounded border border-gray-200 px-2 py-1 text-xs font-mono text-gray-700 focus:outline-none focus:ring-1 focus:ring-blue-300 bg-gray-50"
            placeholder="http://localhost:3000"
          />
        </div>

        <div className="overflow-x-auto rounded-lg border border-gray-200 mb-3">
          <table className="w-full text-sm">
            <thead className="bg-gray-50 border-b">
              <tr>
                <th className="px-3 py-2 text-left font-medium text-gray-600 w-6 text-xs">#</th>
                <th className="px-3 py-2 text-left font-medium text-gray-600">Test Case</th>
                <th className="px-3 py-2 text-left font-medium text-gray-600 w-24 text-xs">Status</th>
                {!readOnly && (
                  <th className="px-3 py-2 w-28 text-xs font-medium text-gray-600 text-center">Result</th>
                )}
                {!readOnly && <th className="px-3 py-2 w-16"></th>}
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {manualScenarios.length === 0 && (
                <tr>
                  <td colSpan={readOnly ? 3 : 5} className="px-4 py-8 text-center text-gray-400 text-sm">
                    No manual test scenarios.{!readOnly && ' Click "Add Test Case" to add one.'}
                  </td>
                </tr>
              )}
              {manualScenarios.map((s, idx) =>
                editingId === s.id ? (
                  <tr key={s.id} className="bg-blue-50">
                    <td className="px-3 py-2 text-gray-400 text-xs">{idx + 1}</td>
                    <td className="px-3 py-2" colSpan={readOnly ? 2 : 1}>
                      <div className="space-y-2">
                        <input
                          autoFocus
                          className="w-full rounded border px-2 py-1.5 text-sm font-medium focus:outline-none focus:ring-2 focus:ring-blue-300"
                          value={editDraft.name ?? ''}
                          onChange={(e) => setEditDraft((d) => ({ ...d, name: e.target.value }))}
                          placeholder="Test case name *"
                        />
                        <textarea
                          className="w-full rounded border px-2 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-blue-300"
                          rows={2}
                          value={editDraft.steps ?? ''}
                          onChange={(e) => setEditDraft((d) => ({ ...d, steps: e.target.value }))}
                          placeholder="Steps to reproduce (optional)"
                        />
                        <input
                          className="w-full rounded border px-2 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-blue-300"
                          value={editDraft.expected ?? ''}
                          onChange={(e) => setEditDraft((d) => ({ ...d, expected: e.target.value }))}
                          placeholder="Expected result (optional)"
                        />
                      </div>
                    </td>
                    <td className="px-3 py-2"></td>
                    {!readOnly && (
                      <td className="px-3 py-2" colSpan={2}>
                        <div className="flex gap-1">
                          <button
                            onClick={commitEdit}
                            disabled={!editDraft.name?.trim()}
                            className="rounded bg-green-600 p-1.5 text-white hover:bg-green-700 disabled:opacity-40"
                            title="Save"
                          >
                            <Check className="h-3.5 w-3.5" />
                          </button>
                          <button
                            onClick={cancelEdit}
                            className="rounded border p-1.5 text-gray-500 hover:bg-gray-50"
                            title="Cancel"
                          >
                            <X className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      </td>
                    )}
                  </tr>
                ) : (
                  <>
                    <tr
                      key={s.id}
                      className={`transition-colors ${
                        s.status === 'passed'
                          ? 'bg-green-50'
                          : s.status === 'failed'
                          ? 'bg-red-50'
                          : 'hover:bg-gray-50'
                      }`}
                    >
                      <td className="px-3 py-2.5 text-gray-400 text-xs">{idx + 1}</td>
                      <td className="px-3 py-2.5">
                        {(() => {
                          const combinedText = `${s.name} ${s.steps ?? ''} ${s.expected ?? ''}`
                          const isApi = looksLikeApiCall(combinedText)
                          const actionUrl = extractFirstUrl(combinedText, baseUrl)
                          // For API scenarios, detect method from text
                          const methodMatch = combinedText.match(/\b(POST|PUT|DELETE|PATCH|GET)\b/i)
                          const method = methodMatch ? methodMatch[1].toUpperCase() : 'GET'
                          const postmanLink = actionUrl ? buildPostmanLink(actionUrl, method) : ''
                          const curlCmd = actionUrl ? buildCurlCmd(actionUrl, method) : ''
                          return (
                            <div className="flex items-start gap-1.5 min-w-0">
                              <div className="min-w-0 flex-1">
                                <div className="flex items-center gap-1 flex-wrap">
                                  <span
                                    className={`font-medium ${
                                      s.status === 'passed'
                                        ? 'line-through text-gray-400'
                                        : s.status === 'failed'
                                        ? 'text-red-700'
                                        : 'text-gray-800'
                                    }`}
                                  >
                                    {s.name}
                                  </span>
                                  {(s.steps || s.expected) && (
                                    <button
                                      onClick={() => setExpandedId(expandedId === s.id ? null : s.id)}
                                      className="shrink-0 text-gray-300 hover:text-gray-500"
                                      title="Show full details"
                                    >
                                      {expandedId === s.id ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
                                    </button>
                                  )}
                                  {/* Action buttons */}
                                  {actionUrl && !isApi && (
                                    <a
                                      href={actionUrl}
                                      target="_blank"
                                      rel="noopener noreferrer"
                                      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-xs bg-blue-50 text-blue-600 hover:bg-blue-100 border border-blue-200 font-medium"
                                      title={`Open ${actionUrl}`}
                                    >
                                      <ExternalLink className="h-3 w-3" />
                                      Open
                                    </a>
                                  )}
                                  {actionUrl && isApi && (
                                    <>
                                      {postmanLink && (
                                        <a
                                          href={postmanLink}
                                          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-xs bg-orange-50 text-orange-600 hover:bg-orange-100 border border-orange-200 font-medium"
                                          title="Open in Postman desktop"
                                        >
                                          <ExternalLink className="h-3 w-3" />
                                          Postman
                                        </a>
                                      )}
                                      {curlCmd && (
                                        <button
                                          onClick={() => {
                                            navigator.clipboard.writeText(curlCmd)
                                            setCopiedCurlId(s.id)
                                            setTimeout(() => setCopiedCurlId(null), 2000)
                                          }}
                                          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-xs bg-gray-50 text-gray-600 hover:bg-gray-100 border border-gray-200 font-medium"
                                          title="Copy cURL command (paste into Postman Import)"
                                        >
                                          {copiedCurlId === s.id ? <Check className="h-3 w-3 text-green-600" /> : <Clipboard className="h-3 w-3" />}
                                          {copiedCurlId === s.id ? 'Copied!' : 'cURL'}
                                        </button>
                                      )}
                                    </>
                                  )}
                                </div>
                                {s.steps && (
                                  <p className="text-xs text-gray-400 mt-0.5 truncate max-w-xs" title={s.steps}>
                                    {s.steps}
                                  </p>
                                )}
                              </div>
                            </div>
                          )
                        })()}
                      </td>
                      <td className="px-3 py-2.5">
                        <span
                          className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium ${
                            s.status === 'passed'
                              ? 'bg-green-100 text-green-700'
                              : s.status === 'failed'
                              ? 'bg-red-100 text-red-600'
                              : 'bg-gray-100 text-gray-500'
                          }`}
                        >
                          {s.status === 'passed' ? 'Passed' : s.status === 'failed' ? 'Failed' : 'Pending'}
                        </span>
                      </td>
                      {!readOnly && (
                        <td className="px-3 py-2.5">
                          <div className="flex items-center gap-1.5 justify-center">
                            <button
                              onClick={() => markPass(s.id)}
                              title={s.status === 'passed' ? 'Undo pass' : 'Mark as passed'}
                              className={`flex items-center justify-center h-7 w-7 rounded-full border-2 transition-all ${
                                s.status === 'passed'
                                  ? 'border-green-500 bg-green-500 text-white'
                                  : 'border-gray-300 bg-white text-gray-400 hover:border-green-400 hover:text-green-500'
                              }`}
                            >
                              <Check className="h-3.5 w-3.5" strokeWidth={2.5} />
                            </button>
                            <button
                              onClick={() => markFail(s.id)}
                              title={s.status === 'failed' ? 'Undo fail' : 'Mark as failed'}
                              className={`flex items-center justify-center h-7 w-7 rounded-full border-2 transition-all ${
                                s.status === 'failed'
                                  ? 'border-red-500 bg-red-500 text-white'
                                  : 'border-gray-300 bg-white text-gray-400 hover:border-red-400 hover:text-red-500'
                              }`}
                            >
                              <X className="h-3.5 w-3.5" strokeWidth={2.5} />
                            </button>
                          </div>
                        </td>
                      )}
                      {!readOnly && (
                        <td className="px-3 py-2.5">
                          <div className="flex items-center gap-1 justify-end">
                            <button
                              onClick={() => startEdit(s)}
                              className="rounded p-1 text-gray-300 hover:text-blue-600 hover:bg-blue-50"
                              title="Edit"
                            >
                              <Pencil className="h-3.5 w-3.5" />
                            </button>
                            <button
                              onClick={() => deleteScenario(s.id)}
                              className="rounded p-1 text-gray-300 hover:text-red-500 hover:bg-red-50"
                              title="Delete row"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        </td>
                      )}
                    </tr>
                    {expandedId === s.id && (s.steps || s.expected) && (
                      <tr
                        key={`${s.id}-detail`}
                        className={
                          s.status === 'passed' ? 'bg-green-50' : s.status === 'failed' ? 'bg-red-50' : 'bg-gray-50'
                        }
                      >
                        <td />
                        <td colSpan={readOnly ? 2 : 4} className="px-3 pb-3 pt-0">
                          <div className="rounded-lg bg-white border border-gray-100 p-3 space-y-2 text-xs">
                            {s.steps && (
                              <div>
                                <p className="font-semibold text-gray-500 mb-0.5">Steps</p>
                                <p className="text-gray-700 whitespace-pre-line">{s.steps}</p>
                              </div>
                            )}
                            {s.expected && (
                              <div>
                                <p className="font-semibold text-gray-500 mb-0.5">Expected Result</p>
                                <p className="text-gray-700 whitespace-pre-line">{s.expected}</p>
                              </div>
                            )}
                            {(() => {
                              const combinedText = `${s.name} ${s.steps ?? ''} ${s.expected ?? ''}`
                              const actionUrl = extractFirstUrl(combinedText, baseUrl)
                              if (!actionUrl) return null
                              return (
                                <div className="pt-1 border-t border-gray-100">
                                  <a
                                    href={actionUrl}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                    className="inline-flex items-center gap-1.5 text-blue-600 hover:text-blue-700 font-mono text-xs hover:underline"
                                  >
                                    <ExternalLink className="h-3 w-3 shrink-0" />
                                    {actionUrl}
                                  </a>
                                </div>
                              )
                            })()}
                          </div>
                        </td>
                      </tr>
                    )}
                  </>
                ),
              )}
            </tbody>
          </table>
        </div>

        {!readOnly && (
          <button
            onClick={addManualRow}
            disabled={editingId !== null}
            className="mb-1 flex items-center gap-1.5 text-sm text-blue-600 hover:text-blue-700 disabled:opacity-40"
          >
            <Plus className="h-4 w-4" />
            Add Test Case
          </button>
        )}
      </div>

      {/* ── Rework form ── */}
      {!readOnly && showReworkForm && (
        <div className="rounded-lg bg-orange-50 border border-orange-200 p-4">
          <label className="block text-sm font-medium text-orange-800 mb-1">
            Code Change Request
            {(manualFailed > 0 || playwrightFailed > 0 || apiFailed > 0) && (
              <span className="ml-2 text-xs font-normal text-orange-600">
                ({playwrightFailed + apiFailed + manualFailed} failed test{playwrightFailed + apiFailed + manualFailed > 1 ? 's' : ''} pre-filled)
              </span>
            )}
          </label>
          <textarea
            className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
            value={reworkFeedback}
            onChange={(e) => setReworkFeedback(e.target.value)}
            rows={6}
            placeholder="Describe what needs to be fixed..."
          />
          <div className="flex gap-2 mt-2">
            <button onClick={() => setShowReworkForm(false)} className="text-sm text-gray-500 hover:text-gray-700">
              Cancel
            </button>
            <button
              onClick={handleRework}
              disabled={!reworkFeedback.trim() || loading}
              className="rounded-lg bg-orange-600 px-4 py-1.5 text-sm text-white font-medium hover:bg-orange-700 disabled:opacity-50"
            >
              {loading ? 'Sending...' : 'Send for Rework'}
            </button>
          </div>
        </div>
      )}

      {/* ── Action buttons ── */}
      {!readOnly && (
        <div className="flex gap-2 flex-wrap items-center">
          {scenarios.length > 0 && (
            <button
              onClick={saveScenarios}
              disabled={saving}
              className="rounded-lg border px-3 py-2 text-sm text-gray-600 hover:bg-gray-50 disabled:opacity-50"
            >
              {saving ? 'Saving…' : 'Save'}
            </button>
          )}

          {!showReworkForm && (
            <button
              onClick={openReworkForm}
              className={`rounded-lg border px-3 py-2 text-sm font-medium transition-colors ${
                hasFailed
                  ? 'border-orange-400 bg-orange-50 text-orange-700 hover:bg-orange-100'
                  : 'border-gray-300 text-gray-600 hover:bg-gray-50'
              }`}
            >
              {hasFailed
                ? `Request Code Changes (${playwrightFailed + apiFailed + manualFailed} failed)`
                : 'Request Code Changes'}
            </button>
          )}

          <button
            onClick={handleSkip}
            disabled={loading}
            className="flex items-center gap-1 rounded-lg border border-gray-300 px-3 py-2 text-sm text-gray-600 hover:bg-gray-50"
          >
            <SkipForward className="h-3.5 w-3.5" />
            Skip Testing
          </button>

          <button
            onClick={handleApprove}
            disabled={loading || scenarios.length === 0 || hasFailed}
            className={`ml-auto rounded-lg px-4 py-2 text-sm text-white font-medium disabled:opacity-50 ${
              allPassed ? 'bg-green-600 hover:bg-green-700' : 'bg-blue-600 hover:bg-blue-700'
            }`}
            title={hasFailed ? 'Resolve failed test cases before creating PR' : ''}
          >
            {loading
              ? 'Processing…'
              : allPassed
              ? '✓ All Passed — Create PR'
              : hasFailed
              ? `Fix ${playwrightFailed + apiFailed + manualFailed} failed case${playwrightFailed + apiFailed + manualFailed > 1 ? 's' : ''} to proceed`
              : `Testing Done — Create PR (${manualPassed}/${manualTotal} manual passed)`}
          </button>
        </div>
      )}
    </div>
  )
}
