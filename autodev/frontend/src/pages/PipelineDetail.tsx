import { useState, useEffect, useCallback, useRef } from 'react'
import { useParams, Link } from 'react-router-dom'
import { ArrowLeft, ExternalLink, Square, RefreshCw, ChevronDown, ChevronUp, X, GitMerge, ChevronRight, Zap } from 'lucide-react'
import { pipelineApi, apiErrorMessage, PipelineRun, Plan, TestResult as TR, MergeRequest, DiffFile, ScenarioProgress } from '../services/api'
import { fmtTime } from '../utils/time'
import PipelineStages from '../components/PipelineStages'
import StatusBadge from '../components/StatusBadge'
import TaskNumberBadge from '../components/TaskNumberBadge'
import LogStream from '../components/LogStream'
import PlanReview from './PlanReview'
import TestResults from './TestResults'
import PlanContent from '../components/PlanContent'
import BrowserTestControls from '../components/BrowserTestControls'
import ZohoTaskBadges from '../components/ZohoTaskBadges'

const STAGE_LABELS: Record<string, string> = {
  task_received: 'Task Received',
  planning: 'Planning',
  plan_review: 'Plan Review',
  developing: 'Developing',
  testing: 'Testing',
  creating_mr: 'Creating MR',
  pr_open: 'PR Open',
  completed: 'Completed',
  local_ready: 'Local ready',
}

// Stage ordering — used to determine which restart options are valid
const STAGE_ORDER = [
  'task_received', 'planning', 'plan_review',
  'developing', 'testing', 'test_review',
  'creating_mr', 'pr_open', 'mr_open', 'completed',
]
function stageIdx(s: string) { return STAGE_ORDER.indexOf(s) }
const PLAN_STAGES = ['planning', 'plan_review']
const TEST_STAGES = ['testing']
const MR_STAGES = ['creating_mr', 'pr_open']

// Stages where the pipeline is actively processing (show Stop button)
const ACTIVE_STATUSES = ['task_received', 'planning', 'developing', 'creating_mr']
// Stages where a human must take action (gate stages)
const GATE_STATUSES = ['plan_review', 'testing', 'pr_open', 'mr_open']
const TERMINAL_STATUSES = ['completed', 'failed', 'closed', 'local_ready']

function parseTokenExhaustion(errorMessage?: string | null): { stage: string; retryHint: string | null } | null {
  if (!errorMessage) return null
  const m = errorMessage.match(/\[TOKEN_EXHAUSTED:([^\]]+)\]/)
  if (!m) return null
  const retryMatch = errorMessage.match(/Try again in ([^.]+)\./i)
  return { stage: m[1], retryHint: retryMatch ? retryMatch[1] : null }
}

export default function PipelineDetail() {
  const { runId } = useParams<{ runId: string }>()
  const [run, setRun] = useState<PipelineRun | null>(null)
  const [plan, setPlan] = useState<Plan | null>(null)
  const [testResult, setTestResult] = useState<TR | null>(null)
  const [mr, setMR] = useState<MergeRequest | null>(null)
  const [loading, setLoading] = useState(true)
  const [stopping, setStopping] = useState(false)
  const [starting, setStarting] = useState(false)
  const [resuming, setResuming] = useState(false)
  const [continuing, setContinuing] = useState(false)
  const [resumeDropdownOpen, setResumeDropdownOpen] = useState(false)
  const [resumeError, setResumeError] = useState<string | null>(null)
  const [confirming, setConfirming] = useState(false)
  const [confirmingMrId, setConfirmingMrId] = useState<string | null>(null)
  const resumeDropdownRef = useRef<HTMLDivElement>(null)
  const [togglingHI, setTogglingHI] = useState(false)
  const [planExpanded, setPlanExpanded] = useState(false)
  const [selectedStage, setSelectedStage] = useState<string | null>(null)
  const [descExpanded, setDescExpanded] = useState(false)
  const [diffFiles, setDiffFiles] = useState<DiffFile[]>([])
  const [diffSummary, setDiffSummary] = useState('')
  const [diffExpanded, setDiffExpanded] = useState(true)
  // Real-time per-scenario Playwright status overrides (from WebSocket stream)
  const [scenarioOverrides, setScenarioOverrides] = useState<Record<string, string>>({})
  const [scenarioProgress, setScenarioProgress] = useState<Record<string, ScenarioProgress>>({})
  const [syncingZoho, setSyncingZoho] = useState(false)
  const [zohoSyncError, setZohoSyncError] = useState<string | null>(null)
  const [stoppingPlaywright, setStoppingPlaywright] = useState(false)

  const fetchRun = useCallback(async () => {
    if (!runId) return
    try {
      const resp = await pipelineApi.get(runId)
      const r = resp.data
      setRun(r)
      if (r.plans?.length) setPlan(r.plans.sort((a, b) => b.version - a.version)[0])
      if (r.test_results?.length) setTestResult(r.test_results[r.test_results.length - 1])
      if (r.merge_requests?.length) setMR(r.merge_requests[r.merge_requests.length - 1])
    } catch (e) {
      console.error(e)
    } finally {
      setLoading(false)
    }
  }, [runId])

  // Parse real-time scenario status updates from the WebSocket log stream
  const handleLogMessage = useCallback((data: { type: string; line?: string; ts?: string }) => {
    if (data.type === 'log' && data.line?.startsWith('__SCENARIO_PROGRESS__ ')) {
      const rest = data.line.slice('__SCENARIO_PROGRESS__ '.length)
      const sp = rest.indexOf(' ')
      if (sp > 0) {
        const id = rest.slice(0, sp)
        try {
          const ev = JSON.parse(rest.slice(sp + 1))
          // Server timestamps keep elapsed time right when the log buffer is replayed after a refresh
          const at = data.ts ? new Date(data.ts.endsWith('Z') ? data.ts : `${data.ts}Z`).getTime() : Date.now()
          setScenarioProgress((prev) => {
            const old = prev[id]
            const restarted = !old || (ev.state === 'running' && ev.step === 0 && ev.actions === 0)
            const stepChanged = !restarted && ev.step !== old.step
            // browser actions since the last finished step — drives the partial fill within a step
            const stepActions = restarted ? ev.actions : stepChanged ? 0 : old.stepActions + Math.max(0, ev.actions - old.actions)
            return {
              ...prev,
              [id]: {
                state: ev.state,
                step: ev.step,
                total: Math.max(1, ev.total),
                actions: ev.actions,
                stepActions,
                action: ev.action || (restarted ? '' : old?.action ?? ''),
                startedAt: restarted ? at : old!.startedAt,
                updatedAt: at,
              },
            }
          })
        } catch {
          // ignore malformed progress lines
        }
      }
      return
    }
    if (data.type === 'log' && data.line?.startsWith('__SCENARIO_STATUS__ ')) {
      const parts = data.line.split(' ')
      if (parts.length === 3) {
        const [, id, status] = parts
        setScenarioOverrides((prev) => ({ ...prev, [id]: status }))
      }
    }
  }, [])

  const handleSyncZoho = async () => {
    if (!runId) return
    setSyncingZoho(true)
    setZohoSyncError(null)
    try {
      const r = await pipelineApi.syncZoho(runId)
      setRun((prev) => prev ? { ...prev, zoho_status: r.data.zoho_status, zoho_priority: r.data.zoho_priority, zoho_synced_at: r.data.zoho_synced_at } : prev)
    } catch (e) {
      setZohoSyncError(apiErrorMessage(e, 'Could not refresh from Zoho'))
    } finally {
      setSyncingZoho(false)
    }
  }

  const handleStopPlaywright = useCallback(async () => {
    if (!runId) return
    setStoppingPlaywright(true)
    try {
      await pipelineApi.stopPlaywright(runId)
    } catch { /* ignore — process may have already ended */ }
    finally { setStoppingPlaywright(false) }
  }, [runId])

  useEffect(() => {
    fetchRun()
    const interval = setInterval(() => {
      // Stop polling once terminal — no more state changes expected
      if (run && TERMINAL_STATUSES.includes(run.status)) return
      fetchRun()
    }, 6000)
    return () => clearInterval(interval)
  }, [fetchRun, run?.status])

  useEffect(() => {
    if (run?.status === 'testing') {
      pipelineApi.getDiff(run.id).then(r => {
        setDiffFiles(r.data.files)
        setDiffSummary(r.data.summary)
      }).catch(() => {})
    }
  }, [run?.status, run?.id])

  const [creatingPrs, setCreatingPrs] = useState(false)
  const handleCreatePrs = async () => {
    if (!runId) return
    setCreatingPrs(true)
    try {
      await pipelineApi.createPrs(runId)
      await fetchRun()
    } finally {
      setCreatingPrs(false)
    }
  }

  const handleStart = async () => {
    if (!runId) return
    setStarting(true)
    try {
      await pipelineApi.start(runId)
      await fetchRun()
    } finally {
      setStarting(false)
    }
  }

  const handleStop = async () => {
    if (!runId) return
    setStopping(true)
    try {
      await pipelineApi.cancel(runId)
      await fetchRun()
    } finally {
      setStopping(false)
    }
  }

  // Close dropdown on outside click
  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (resumeDropdownRef.current && !resumeDropdownRef.current.contains(e.target as Node)) {
        setResumeDropdownOpen(false)
      }
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [])

  const handleResume = async (fromState: string) => {
    if (!runId) return
    setResuming(true)
    setResumeDropdownOpen(false)
    setResumeError(null)
    try {
      await pipelineApi.resume(runId, fromState)
      await fetchRun()
    } catch (e: any) {
      const msg = e?.response?.data?.detail || 'Failed to restart pipeline'
      setResumeError(msg)
    } finally {
      setResuming(false)
    }
  }

  const handleContinue = async () => {
    if (!runId) return
    setContinuing(true)
    setResumeError(null)
    try {
      await pipelineApi.continuePipeline(runId)
      await fetchRun()
    } catch (e: any) {
      const msg = e?.response?.data?.detail || 'Failed to resume pipeline'
      setResumeError(msg)
    } finally {
      setContinuing(false)
    }
  }

  const handleConfirmMerge = async (mrId?: string) => {
    if (!runId) return
    if (mrId) setConfirmingMrId(mrId)
    else setConfirming(true)
    try {
      await pipelineApi.confirmMerge(runId, mrId)
      await fetchRun()
    } finally {
      setConfirming(false)
      setConfirmingMrId(null)
    }
  }

  const handleToggleHI = async () => {
    if (!runId) return
    setTogglingHI(true)
    try {
      const resp = await pipelineApi.toggleHumanIntervention(runId)
      setRun((prev) => prev ? { ...prev, human_intervention: resp.data.human_intervention } : prev)
    } finally {
      setTogglingHI(false)
    }
  }

  if (loading) return <div className="text-gray-400">Loading pipeline...</div>
  if (!run || !runId) return <div className="text-gray-400">Pipeline not found.</div>

  const isActive = ACTIVE_STATUSES.includes(run.status)
  const isGate = GATE_STATUSES.includes(run.status)
  const isTerminal = TERMINAL_STATUSES.includes(run.status)

  // Determine which "Restart from" options are valid based on how far the pipeline progressed.
  // Only show stages the pipeline has actually REACHED — never show future stages.
  const hasCompletedPlan = run.plans?.some(p => p.content && p.content.trim().length > 50) ?? false
  const hasDeveloperAgent = run.agent_runs?.some(a =>
    ['backend_dev', 'frontend_dev', 'monolithic_dev'].includes(a.agent_type)
  ) ?? false
  // Also check stage index as a fallback (covers cases where agent_runs were cleared)
  const currentStageIdx = stageIdx(run.current_stage || run.status)
  const canRedevelop = hasCompletedPlan || currentStageIdx >= stageIdx('developing')
  const canRetest = (hasDeveloperAgent || currentStageIdx >= stageIdx('testing')) && canRedevelop

  return (
    <div className="max-w-4xl">
      {/* Header */}
      <div className="flex items-start justify-between gap-4 mb-6">
        <div className="flex items-center gap-3">
          <Link to="/" className="text-gray-400 hover:text-gray-600">
            <ArrowLeft className="h-5 w-5" />
          </Link>
          <div>
            <h1 className="text-xl font-bold text-gray-900">
              {run.zoho_task_title || `Pipeline ${run.id.slice(0, 8)}`}
            </h1>
            <div className="flex items-center gap-2 mt-1 flex-wrap">
              <StatusBadge status={run.status} />
              {/* Human Intervention toggle */}
              {!isTerminal && (
                <button
                  onClick={handleToggleHI}
                  disabled={togglingHI}
                  title={run.human_intervention !== false ? 'Human intervention ON — click to switch to auto mode' : 'Auto mode — click to require human approval'}
                  className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-xs font-medium transition-colors disabled:opacity-40 ${
                    run.human_intervention !== false
                      ? 'border-blue-200 bg-blue-50 text-blue-700 hover:bg-blue-100'
                      : 'border-indigo-200 bg-indigo-50 text-indigo-700 hover:bg-indigo-100'
                  }`}
                >
                  {run.human_intervention !== false ? '👤 Manual' : '⚡ Auto'}
                </button>
              )}
              {/* Playwright browser options: visible/headless (this run) + saved login (project) */}
              {!isTerminal && <BrowserTestControls runId={runId} />}
              {run.zoho_task_number && (
                <TaskNumberBadge number={run.zoho_task_number} />
              )}
              {run.zoho_task_id && (
                <span className="text-xs text-gray-400">ID: {run.zoho_task_id}</span>
              )}
              {run.zoho_task_id && (
                <>
                  <ZohoTaskBadges priority={run.zoho_priority} status={run.zoho_status} syncedAt={run.zoho_synced_at} />
                  <button
                    onClick={handleSyncZoho}
                    disabled={syncingZoho}
                    title="Refresh status & priority from Zoho now"
                    className="rounded-full p-1 text-gray-400 hover:bg-sky-50 hover:text-sky-700 disabled:opacity-40"
                  >
                    <RefreshCw className={`h-3.5 w-3.5 ${syncingZoho ? 'animate-spin' : ''}`} />
                  </button>
                  {zohoSyncError && <span className="text-xs text-red-600">{zohoSyncError}</span>}
                </>
              )}
              {run.feature_branch && (
                <code className="text-xs bg-gray-100 px-1.5 py-0.5 rounded text-gray-600">
                  {run.feature_branch}
                </code>
              )}
            </div>
            {run.zoho_task_description && (
              <div className="mt-2 max-w-2xl">
                <p className={`text-xs text-gray-500 leading-relaxed whitespace-pre-wrap ${descExpanded ? '' : 'line-clamp-2'}`}>
                  {run.zoho_task_description}
                </p>
                {run.zoho_task_description.length > 120 && (
                  <button
                    onClick={() => setDescExpanded(e => !e)}
                    className="text-xs text-indigo-500 hover:text-indigo-700 mt-0.5"
                  >
                    {descExpanded ? 'Show less' : 'Show more'}
                  </button>
                )}
              </div>
            )}
          </div>
        </div>

        {/* Control buttons */}
        <div className="flex gap-2 shrink-0">
          {(isActive || isGate) && (
            <button
              onClick={handleStop}
              disabled={stopping}
              className="flex items-center gap-1.5 rounded-lg border border-red-200 bg-red-50 px-3 py-1.5 text-sm text-red-700 hover:bg-red-100 disabled:opacity-50"
            >
              <Square className="h-3.5 w-3.5 fill-current" />
              {stopping ? 'Stopping...' : 'Stop'}
            </button>
          )}
          {run.status === 'failed' && (
            <>
              {/* Resume — re-enqueue from current stage without clearing any data */}
              <button
                onClick={handleContinue}
                disabled={continuing}
                title="Resume from where it stopped — keeps all existing plan, code and test data"
                className="flex items-center gap-1.5 rounded-lg border border-green-200 bg-green-50 px-3 py-1.5 text-sm text-green-700 hover:bg-green-100 disabled:opacity-50"
              >
                <RefreshCw className={`h-3.5 w-3.5 ${continuing ? 'animate-spin' : ''}`} />
                {continuing ? 'Resuming...' : 'Resume'}
              </button>

              {/* Restart ▼ — choose a stage to restart from (clears data from that point) */}
              <div className="relative" ref={resumeDropdownRef}>
                <button
                  onClick={() => { setResumeDropdownOpen(o => !o); setResumeError(null) }}
                  disabled={resuming}
                  className="flex items-center gap-1.5 rounded-lg border border-blue-200 bg-blue-50 px-3 py-1.5 text-sm text-blue-700 hover:bg-blue-100 disabled:opacity-50"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${resuming ? 'animate-spin' : ''}`} />
                  {resuming ? 'Restarting...' : 'Restart'}
                  <ChevronRight className={`h-3 w-3 transition-transform ${resumeDropdownOpen ? 'rotate-90' : ''}`} />
                </button>
                {resumeDropdownOpen && (
                  <div className="absolute right-0 top-full mt-1 w-80 rounded-xl border border-gray-200 bg-white shadow-lg z-50 overflow-hidden">
                    <div className="px-4 py-2.5 bg-gray-50 border-b border-gray-100">
                      <p className="text-xs font-semibold text-gray-600 uppercase tracking-wide">Restart from stage</p>
                      <p className="text-xs text-gray-400 mt-0.5">Clears data from the chosen stage onward</p>
                    </div>

                    {/* Option 1: Re-plan — always available */}
                    <button
                      onClick={() => handleResume('planning')}
                      className="w-full text-left px-4 py-3 hover:bg-blue-50 border-b border-gray-100 group"
                    >
                      <div className="flex items-start gap-2">
                        <span className="mt-0.5 h-5 w-5 rounded-full bg-gray-200 text-gray-600 text-xs font-bold flex items-center justify-center shrink-0 group-hover:bg-blue-200 group-hover:text-blue-700">1</span>
                        <div>
                          <p className="text-sm font-medium text-gray-800">Re-plan</p>
                          <p className="text-xs text-gray-500 mt-0.5">Start fresh — clears plan, code, tests and MR</p>
                        </div>
                      </div>
                    </button>

                    {/* Option 2: Re-develop — only if planning was completed */}
                    {canRedevelop ? (
                      <button
                        onClick={() => handleResume('developing')}
                        className="w-full text-left px-4 py-3 hover:bg-blue-50 border-b border-gray-100 group"
                      >
                        <div className="flex items-start gap-2">
                          <span className="mt-0.5 h-5 w-5 rounded-full bg-gray-200 text-gray-600 text-xs font-bold flex items-center justify-center shrink-0 group-hover:bg-blue-200 group-hover:text-blue-700">2</span>
                          <div>
                            <p className="text-sm font-medium text-gray-800">Re-develop</p>
                            <p className="text-xs text-gray-500 mt-0.5">Keep the plan — re-run code, tests and MR</p>
                          </div>
                        </div>
                      </button>
                    ) : (
                      <div className="px-4 py-3 border-b border-gray-100 opacity-35 cursor-not-allowed" title="Planning hasn't completed yet">
                        <div className="flex items-start gap-2">
                          <span className="mt-0.5 h-5 w-5 rounded-full bg-gray-100 text-gray-400 text-xs font-bold flex items-center justify-center shrink-0">2</span>
                          <div>
                            <p className="text-sm font-medium text-gray-400">Re-develop</p>
                            <p className="text-xs text-gray-400 mt-0.5">Planning hasn't completed — no plan to use</p>
                          </div>
                        </div>
                      </div>
                    )}

                    {/* Option 3: Re-test — only if development was completed */}
                    {canRetest ? (
                      <button
                        onClick={() => handleResume('testing')}
                        className="w-full text-left px-4 py-3 hover:bg-blue-50 group"
                      >
                        <div className="flex items-start gap-2">
                          <span className="mt-0.5 h-5 w-5 rounded-full bg-gray-200 text-gray-600 text-xs font-bold flex items-center justify-center shrink-0 group-hover:bg-blue-200 group-hover:text-blue-700">3</span>
                          <div>
                            <p className="text-sm font-medium text-gray-800">Re-test</p>
                            <p className="text-xs text-gray-500 mt-0.5">Keep plan + code — re-run tests and MR only</p>
                          </div>
                        </div>
                      </button>
                    ) : (
                      <div className="px-4 py-3 opacity-35 cursor-not-allowed" title="Development hasn't completed yet">
                        <div className="flex items-start gap-2">
                          <span className="mt-0.5 h-5 w-5 rounded-full bg-gray-100 text-gray-400 text-xs font-bold flex items-center justify-center shrink-0">3</span>
                          <div>
                            <p className="text-sm font-medium text-gray-400">Re-test</p>
                            <p className="text-xs text-gray-400 mt-0.5">Development hasn't completed — no code to test</p>
                          </div>
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </div>

      
      {run.status === 'local_ready' && (
        <div className="rounded-xl border border-teal-200 bg-teal-50 p-4 mb-4 flex items-center justify-between gap-4">
          <div className="text-sm text-teal-900">
            <div className="font-medium">Changes are ready locally — no PR was opened</div>
            <div className="text-xs text-teal-700 mt-0.5">
              {run.create_feature_branch === false
                ? <>Wrote on the current branch{run.feature_branch ? <> (<code className="font-mono">{run.feature_branch}</code>)</> : null}. Review and commit/push yourself — PRs are disabled for this mode.</>
                : <>Auto-create PR is off for this project. Review the branch{run.feature_branch ? <> (<code className="font-mono">{run.feature_branch}</code>)</> : null} and open PRs yourself, or create them from here.</>}
            </div>
          </div>
          {run.create_feature_branch !== false && (
            <button
              onClick={handleCreatePrs}
              disabled={creatingPrs}
              className="shrink-0 rounded-lg bg-teal-600 px-4 py-2 text-sm font-medium text-white hover:bg-teal-700 disabled:opacity-50"
            >
              {creatingPrs ? 'Starting…' : 'Create PRs now'}
            </button>
          )}
        </div>
      )}

      {run.status === 'imported' && (
        <div className="rounded-xl border border-violet-200 bg-violet-50 p-4 mb-4 flex items-center justify-between gap-4">
          <div className="text-sm text-violet-900">
            <div className="font-medium">Imported from Zoho — not started</div>
            <div className="text-xs text-violet-700 mt-0.5">
              Read the task below. Nothing runs until you start it; planning begins first and pauses for your approval.
            </div>
          </div>
          <button
            onClick={handleStart}
            disabled={starting}
            className="shrink-0 rounded-lg bg-violet-600 px-4 py-2 text-sm font-medium text-white hover:bg-violet-700 disabled:opacity-50"
          >
            {starting ? 'Starting…' : 'Start pipeline'}
          </button>
        </div>
      )}

      {/* Stage tracker */}
      <div className="rounded-xl border bg-white p-5 mb-4">
        <PipelineStages
          currentStatus={run.status}
          currentStage={run.current_stage}
          onStageClick={(id) => setSelectedStage(prev => prev === id ? null : id)}
          selectedStage={selectedStage}
        />
        {selectedStage && (
          <p className="mt-2 text-xs text-indigo-500 text-center">
            Viewing history for <strong>{STAGE_LABELS[selectedStage]}</strong> — click again to dismiss
          </p>
        )}
      </div>

      {/* History panel for clicked past stage */}
      {selectedStage && (
        <div className="rounded-xl border border-indigo-200 bg-indigo-50 overflow-hidden mb-4">
          <div className="flex items-center justify-between px-5 py-3 border-b border-indigo-200">
            <span className="text-sm font-semibold text-indigo-800">
              {STAGE_LABELS[selectedStage]} — History
            </span>
            <button onClick={() => setSelectedStage(null)} className="text-indigo-400 hover:text-indigo-600">
              <X className="h-4 w-4" />
            </button>
          </div>
          <div className="p-4">
            {PLAN_STAGES.includes(selectedStage) && plan ? (
              <PlanContent content={plan.content} />
            ) : PLAN_STAGES.includes(selectedStage) && !plan ? (
              <p className="text-sm text-gray-500">No plan available for this stage.</p>
            ) : TEST_STAGES.includes(selectedStage) && testResult ? (
              <TestResults runId={runId} result={testResult} onAction={fetchRun} readOnly
                appBaseUrl={run.server_port ? `http://localhost:${run.server_port}` : undefined}
                testServerUrl={run.test_server_url ?? undefined}
                pipelineStatus={run.status}
                scenarioOverrides={scenarioOverrides}
              scenarioProgress={scenarioProgress} />
            ) : TEST_STAGES.includes(selectedStage) && !testResult ? (
              <p className="text-sm text-gray-500">No test results available for this stage.</p>
            ) : MR_STAGES.includes(selectedStage) && mr ? (
              <div className="space-y-2 text-sm">
                <p><span className="text-gray-500">Title:</span> <span className="font-medium">{mr.title}</span></p>
                <p>
                  <span className="text-gray-500">Branch:</span>{' '}
                  <code className="text-xs bg-white px-1.5 py-0.5 rounded border">{mr.source_branch}</code>
                  {' → '}
                  <code className="text-xs bg-white px-1.5 py-0.5 rounded border">{mr.target_branch}</code>
                </p>
                <StatusBadge status={mr.status} />
                {mr.mr_url && (
                  <a href={mr.mr_url} target="_blank" rel="noreferrer"
                    className="flex items-center gap-1 text-blue-600 hover:underline">
                    <ExternalLink className="h-3.5 w-3.5" />
                    Open Pull Request
                  </a>
                )}
              </div>
            ) : MR_STAGES.includes(selectedStage) && !mr ? (
              <p className="text-sm text-gray-500">No merge request created yet.</p>
            ) : (
              <p className="text-sm text-gray-500">No detailed history available for this stage.</p>
            )}
          </div>
        </div>
      )}

      {/* Token exhaustion banner */}
      {run.status === 'failed' && (() => {
        const te = parseTokenExhaustion(run.error_message)
        if (!te) return null
        const stageLabel = STAGE_LABELS[te.stage] || te.stage
        const restartLabel = te.stage === 'planning' ? 'Re-plan' : 'Re-develop'
        // Find the latest agent run with a session_id
        const lastSessionRun = run.agent_runs
          ?.filter(a => a.claude_session_id)
          .sort((a, b) => (b.started_at || '').localeCompare(a.started_at || ''))
          [0]
        return (
          <div className="rounded-xl border border-amber-300 bg-amber-50 p-4 mb-4">
            <div className="flex items-start gap-3">
              <Zap className="h-5 w-5 text-amber-500 mt-0.5 shrink-0" />
              <div className="flex-1">
                <p className="text-sm font-semibold text-amber-800">
                  Claude token / rate limit reached
                </p>
                <p className="text-sm text-amber-700 mt-1">
                  The pipeline paused during <strong>{stageLabel}</strong> because Claude hit a token or rate limit.
                </p>
                {te.retryHint ? (
                  <div className="mt-2 inline-flex items-center gap-1.5 rounded-lg bg-amber-100 border border-amber-300 px-3 py-1.5">
                    <span className="text-sm font-semibold text-amber-900">⏱ Try again in {te.retryHint}</span>
                  </div>
                ) : (
                  <p className="text-sm text-amber-700 mt-1">
                    Wait a few minutes for your token budget to reset, then click <strong>Resume</strong> to continue from where it left off
                    {lastSessionRun ? ' (session saved — Claude will pick up where it stopped)' : ''}.
                    Or use <strong>Restart → {restartLabel}</strong> to start that stage fresh.
                  </p>
                )}
                {te.retryHint && (
                  <p className="text-xs text-amber-700 mt-2">
                    After waiting, click <strong>Resume</strong> to continue from where it stopped
                    {lastSessionRun ? ' (session saved)' : ''}, or <strong>Restart → {restartLabel}</strong> to start fresh.
                  </p>
                )}
                {lastSessionRun && (
                  <p className="text-xs text-amber-600 mt-2 font-mono">
                    Session: {lastSessionRun.claude_session_id}
                    <span className="ml-2 text-amber-500 font-sans">(saved — will be resumed automatically)</span>
                  </p>
                )}
              </div>
            </div>
          </div>
        )
      })()}

      {/* Generic error */}
      {run.status === 'failed' && run.error_message && !parseTokenExhaustion(run.error_message) && (
        <div className="rounded-xl border border-red-200 bg-red-50 p-4 mb-4 text-sm text-red-700">
          <strong>Failed:</strong> {run.error_message}
        </div>
      )}
      {resumeError && (
        <div className="rounded-xl border border-orange-200 bg-orange-50 p-4 mb-4 text-sm text-orange-700 flex items-center justify-between">
          <span><strong>Error:</strong> {resumeError}</span>
          <button onClick={() => setResumeError(null)} className="ml-3 text-orange-400 hover:text-orange-600">
            <X className="h-4 w-4" />
          </button>
        </div>
      )}

      {/* Action panels */}
      {run.status === 'plan_review' && plan && (
        <div className="mb-4">
          <PlanReview runId={runId} plan={plan} onAction={fetchRun} />
        </div>
      )}

      {/* Read-only plan for post-approval stages */}
      {!['plan_review', 'planning', 'task_received'].includes(run.status) && plan && (
        <div className="rounded-xl border bg-white overflow-hidden mb-4">
          <button
            onClick={() => setPlanExpanded(e => !e)}
            className="flex w-full items-center justify-between px-5 py-3 text-sm font-medium text-gray-700 hover:bg-gray-50"
          >
            <span>Implementation Plan · v{plan.version}</span>
            {planExpanded ? <ChevronUp className="h-4 w-4 text-gray-400" /> : <ChevronDown className="h-4 w-4 text-gray-400" />}
          </button>
          {planExpanded && (
            <div className="px-5 pb-5 border-t">
              <PlanContent content={plan.content} />
            </div>
          )}
        </div>
      )}

      {/* Code Changes panel — shows uncommitted working-dir diff during testing */}
      {run.status === 'testing' && (
        <div className="rounded-xl border bg-white overflow-hidden mb-4">
          <button
            onClick={() => setDiffExpanded(e => !e)}
            className="flex w-full items-center justify-between px-5 py-3 text-sm font-medium text-gray-700 hover:bg-gray-50"
          >
            <span className="flex items-center gap-2">
              <span>Code Changes</span>
              {diffSummary && <span className="text-xs text-gray-400 font-normal">{diffSummary}</span>}
            </span>
            {diffExpanded ? <ChevronUp className="h-4 w-4 text-gray-400" /> : <ChevronDown className="h-4 w-4 text-gray-400" />}
          </button>
          {diffExpanded && (
            <div className="border-t px-5 py-3">
              {diffFiles.length === 0 ? (
                <p className="text-xs text-gray-400">No changed files found.</p>
              ) : (
                <div className="space-y-1">
                  {diffFiles.map((f, i) => (
                    <div key={i} className="flex items-center justify-between text-xs font-mono">
                      <span className="text-gray-700 truncate flex-1">{f.path}</span>
                      <span className="ml-3 shrink-0">
                        {f.additions > 0 && <span className="text-green-600">+{f.additions}</span>}
                        {f.additions > 0 && f.deletions > 0 && <span className="text-gray-300 mx-1">/</span>}
                        {f.deletions > 0 && <span className="text-red-500">−{f.deletions}</span>}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* Manual Testing gate — shown whenever run is in the testing stage */}
      {run.status === 'testing' && (
        <div className="mb-4">
          {testResult ? (
            <TestResults runId={runId} result={testResult} onAction={fetchRun}
              appBaseUrl={run.server_port ? `http://localhost:${run.server_port}` : undefined}
              testServerUrl={run.test_server_url ?? undefined}
              pipelineStatus={run.status}
              scenarioOverrides={scenarioOverrides}
              scenarioProgress={scenarioProgress}
              onStopPlaywright={handleStopPlaywright}
              stoppingPlaywright={stoppingPlaywright} />
          ) : (
            <div className="rounded-xl border bg-white p-5">
              <div className="flex items-center gap-3">
                <div className="h-4 w-4 rounded-full border-2 border-blue-500 border-t-transparent animate-spin shrink-0" />
                <div>
                  <p className="font-medium text-gray-700">Setting up test scenarios…</p>
                  <p className="text-sm text-gray-500 mt-0.5">Extracting test cases from the plan, just a moment.</p>
                </div>
              </div>
            </div>
          )}
        </div>
      )}


      {/* PR Open gate — waiting for merge confirmation (single or dual repo) */}
      {(run.status === 'pr_open' || run.status === 'mr_open') && run.merge_requests && run.merge_requests.length > 0 && (
        <div className="mb-4 space-y-3">
          {/* Header */}
          <div className="flex items-center gap-2 px-1">
            <GitMerge className="h-4 w-4 text-indigo-500" />
            <span className="text-sm font-semibold text-indigo-900">
              {run.merge_requests.length > 1
                ? `${run.merge_requests.length} Pull Requests Open`
                : 'Pull Request Open'}
            </span>
            <span className="text-xs text-indigo-500">
              — Once merged on GitHub/GitLab, click <strong>Mark as Merged</strong>
            </span>
          </div>

          {run.merge_requests.map((mr) => {
            const isMerged = mr.status === 'merged' || mr.status === 'closed'
            const isConfirming = confirmingMrId === mr.id
            const repoLabel = mr.repo_type === 'workspace' ? `📦 ${mr.repo_name ?? 'Repository'}`
              : mr.repo_type === 'backend' ? '⚙ Backend'
              : mr.repo_type === 'frontend' ? '⬡ Frontend'
              : null
            return (
              <div
                key={mr.id}
                className={`rounded-xl border p-4 ${
                  isMerged
                    ? 'border-green-200 bg-green-50'
                    : 'border-indigo-200 bg-indigo-50'
                }`}
              >
                <div className="flex items-start justify-between gap-4">
                  <div className="flex items-start gap-3 min-w-0">
                    <GitMerge className={`h-4 w-4 mt-0.5 shrink-0 ${isMerged ? 'text-green-500' : 'text-indigo-500'}`} />
                    <div className="min-w-0">
                      <div className="flex items-center gap-2 flex-wrap">
                        {repoLabel && (
                          <span className={`text-xs font-semibold px-1.5 py-0.5 rounded border ${
                            mr.repo_type === 'backend'
                              ? 'bg-orange-50 border-orange-200 text-orange-700'
                              : mr.repo_type === 'workspace'
                              ? 'bg-violet-50 border-violet-200 text-violet-700'
                              : 'bg-blue-50 border-blue-200 text-blue-700'
                          }`}>{repoLabel}</span>
                        )}
                        {mr.title && (
                          <span className="text-sm font-medium text-gray-800 truncate">{mr.title}</span>
                        )}
                        {isMerged && (
                          <span className="text-xs bg-green-100 text-green-700 border border-green-200 rounded-full px-2 py-0.5 font-medium">
                            ✓ Merged
                          </span>
                        )}
                      </div>
                      {mr.source_branch && (
                        <p className="text-xs text-indigo-500 mt-1">
                          <code className="bg-white border border-indigo-100 px-1.5 py-0.5 rounded">{mr.source_branch}</code>
                          {mr.target_branch && <> → <code className="bg-white border border-indigo-100 px-1.5 py-0.5 rounded">{mr.target_branch}</code></>}
                        </p>
                      )}
                    </div>
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    {mr.mr_url && (
                      <a
                        href={mr.mr_url}
                        target="_blank"
                        rel="noreferrer"
                        className="flex items-center gap-1.5 rounded-lg border border-indigo-300 px-3 py-1.5 text-sm text-indigo-700 hover:bg-indigo-100"
                      >
                        <ExternalLink className="h-3.5 w-3.5" />
                        Open PR
                      </a>
                    )}
                    {!isMerged && (
                      <button
                        onClick={() => handleConfirmMerge(mr.id)}
                        disabled={isConfirming || confirming}
                        className="flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-indigo-700 disabled:opacity-50"
                      >
                        <GitMerge className="h-3.5 w-3.5" />
                        {isConfirming ? 'Confirming…' : 'Mark as Merged'}
                      </button>
                    )}
                  </div>
                </div>
              </div>
            )
          })}
        </div>
      )}

      {/* PR links — shown once PRs exist (creating_mr, completed, closed states) */}
      {!(run.status === 'pr_open' || run.status === 'mr_open') &&
        run.merge_requests && run.merge_requests.some(m => m.mr_url) && (
        <div className="rounded-xl border border-indigo-200 bg-indigo-50 p-4 mb-4 space-y-2">
          {run.merge_requests.filter(m => m.mr_url).map((m) => {
            const repoLabel = m.repo_type === 'workspace' ? `${m.repo_name ?? 'Repository'} PR`
              : m.repo_type === 'backend' ? 'Backend PR'
              : m.repo_type === 'frontend' ? 'Frontend PR'
              : 'Pull Request'
            return (
              <div key={m.id} className="flex items-center justify-between gap-3">
                <div className="text-sm">
                  <span className="font-medium text-indigo-800">{repoLabel}</span>
                  {m.source_branch && (
                    <span className="ml-2 text-xs text-indigo-500">
                      <code className="bg-white px-1.5 py-0.5 rounded border border-indigo-100">{m.source_branch}</code>
                      {m.target_branch && <> → <code className="bg-white px-1.5 py-0.5 rounded border border-indigo-100">{m.target_branch}</code></>}
                    </span>
                  )}
                </div>
                <a
                  href={m.mr_url}
                  target="_blank"
                  rel="noreferrer"
                  className="flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-700 shrink-0"
                >
                  <ExternalLink className="h-3.5 w-3.5" />
                  Open PR
                </a>
              </div>
            )
          })}
        </div>
      )}

      {run.status === 'completed' && (
        <div className="rounded-xl border border-green-200 bg-green-50 p-4 mb-4 text-sm text-green-700 font-medium">
          Pipeline completed successfully!
        </div>
      )}

      {run.status === 'closed' && (
        <div className="rounded-xl border border-gray-200 bg-gray-50 p-4 mb-4 text-sm text-gray-600">
          <strong>PR Closed.</strong> The pull request was closed without merging.
        </div>
      )}

      {/* Logs */}
      <div className="rounded-xl border bg-white p-5">
        <LogStream runId={runId} isActive={isActive} onMessage={handleLogMessage} />
      </div>

      {/* Agent history */}
      {run.agent_runs && run.agent_runs.length > 0 && (
        <div className="rounded-xl border bg-white p-5 mt-4">
          <h3 className="font-semibold mb-3 text-sm">Agent History</h3>
          <div className="space-y-2">
            {run.agent_runs.map((a) => (
              <div key={a.id} className="flex items-start justify-between text-sm gap-2">
                <div className="min-w-0">
                  <span className="font-mono text-gray-700">{a.agent_type}</span>
                  {a.claude_session_id && (
                    <span
                      className="ml-2 text-xs text-gray-400 font-mono truncate"
                      title={`Claude session: ${a.claude_session_id}`}
                    >
                      session:{a.claude_session_id.slice(0, 8)}…
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-3 shrink-0">
                  {a.started_at && (
                    <span className="text-xs text-gray-400">
                      {fmtTime(a.started_at)}
                    </span>
                  )}
                  <StatusBadge status={a.status} />
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}
