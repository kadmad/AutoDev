import axios from 'axios'

const BACKEND = import.meta.env.VITE_BACKEND_URL || ''
const BASE = BACKEND ? `${BACKEND}/api/v1` : '/api/v1'

/** Build a WebSocket URL, using the configured backend if set. */
export function makeWsUrl(path: string, token?: string): string {
  let base: string
  if (BACKEND) {
    base = BACKEND.replace(/^http/, 'ws')
  } else {
    const proto = window.location.protocol === 'https:' ? 'wss' : 'ws'
    base = `${proto}://${window.location.host}`
  }
  return token ? `${base}${path}?token=${encodeURIComponent(token)}` : `${base}${path}`
}

// ---------- Axios instance ----------

const api = axios.create({ baseURL: BASE })

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('autodev_token')
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

// Endpoints where a 401 means "wrong credentials", not "session expired" — the page must stay
// put so the error message can be shown (a redirect/reload would wipe it).
const AUTH_ENDPOINTS = ['/login', '/setup']

api.interceptors.response.use(
  (r) => r,
  (err) => {
    const url: string = err.config?.url ?? ''
    const isAuthCall = AUTH_ENDPOINTS.some((p) => url === p || url.endsWith(p))
    if (err.response?.status === 401 && !isAuthCall) {
      localStorage.removeItem('autodev_token')
      if (window.location.pathname !== '/login') window.location.href = '/login'
    }
    return Promise.reject(err)
  }
)

/** Turn an axios/FastAPI error into a string that is always safe to render. */
export function apiErrorMessage(err: any, fallback: string): string {
  const detail = err?.response?.data?.detail
  if (typeof detail === 'string' && detail) return detail
  if (Array.isArray(detail) && detail.length) {
    // FastAPI validation errors: [{ loc: [...], msg: '...' }]
    return detail
      .map((d: any) => {
        const field = Array.isArray(d?.loc) ? d.loc[d.loc.length - 1] : ''
        return field ? `${field}: ${d?.msg ?? 'invalid'}` : String(d?.msg ?? 'invalid')
      })
      .join('; ')
  }
  return fallback
}

// ---------- Types ----------

export interface User {
  id: string
  name: string
  email: string
  created_at: string
}

export interface WorkspaceService {
  name: string
  repo?: string
  command: string
  port?: number | null
  cwd?: string
}

export interface Project {
  id: string
  user_id: string
  name: string
  description?: string
  monolithic_dir?: string | null
  workspace_file?: string | null
  frontend_dir?: string
  backend_dir?: string
  frontend_tech?: string
  backend_tech?: string
  test_command?: string
  gitlab_repo_url?: string
  gitlab_project_id?: string
  base_branch: string
  pr_checklist?: string[]
  test_instructions?: string | null
  git_provider?: string | null
  repo_full_name?: string | null
  frontend_repo_full_name?: string | null
  backend_repo_full_name?: string | null
  frontend_base_branch?: string | null
  backend_base_branch?: string | null
  zoho_portal_name?: string | null
  zoho_project_id?: string | null
  zoho_project_name?: string | null
  server_start_command?: string | null
  server_port?: number | null
  workspace_services?: WorkspaceService[] | null
  human_intervention?: boolean
  import_open_tasks?: boolean
  zoho_import_statuses?: string | null
  create_feature_branch?: boolean
  auto_create_pr?: boolean
  created_at: string
  updated_at: string
}

export interface WorkspaceRepo {
  name: string
  path: string
  folders: string[]
  remote_url?: string | null
  https_url?: string | null
  provider?: string | null
  repo_full_name?: string | null
  default_branch?: string | null
}

export interface WorkspacePreview {
  root: string | null
  warnings: string[]
  repos: WorkspaceRepo[]
}

export interface GitConfig {
  id: string
  provider: string
  username: string | null
  email: string | null
  avatar_url: string | null
  token_expired: boolean
  is_connected: boolean
}

export interface PipelineRun {
  id: string
  project_id: string
  zoho_task_id?: string
  zoho_task_number?: string
  zoho_task_title?: string
  zoho_task_description?: string
  zoho_status?: string | null
  zoho_priority?: string | null
  zoho_synced_at?: string | null
  status: string
  current_stage?: string
  feature_branch?: string
  error_message?: string
  archived?: boolean
  human_intervention?: boolean
  browser_headless?: boolean
  server_port?: number | null
  test_server_url?: string | null
  create_feature_branch?: boolean | null
  created_at: string
  updated_at: string
  plans?: Plan[]
  agent_runs?: AgentRun[]
  test_results?: TestResult[]
  merge_requests?: MergeRequest[]
}

export interface Plan {
  id: string
  pipeline_run_id: string
  content: string
  version: number
  approved_by?: string
  approved_at?: string
  user_edits?: string
  created_at: string
}

export interface TestScenario {
  id: string
  name: string
  steps?: string
  expected?: string
  status: 'pending' | 'passed' | 'failed' | 'skipped'
  type?: 'playwright' | 'manual' | 'api'
  result?: string | null  // what the browser test observed — the failure reason when failed
  // API test specific (type === 'api')
  method?: string
  url?: string
  body?: string
  expected_status?: number
  db_database?: string
  db_collection?: string
  db_query?: string
  db_expected_fields?: string
  actual_status?: number
  actual_response?: string
  db_actual?: string
}

export interface TestResult {
  id: string
  total: number
  passed: number
  failed: number
  skipped: number
  raw_output?: string
  scenarios?: string  // JSON-encoded TestScenario[]
  browser_test_output?: string
  browser_test_status?: 'passed' | 'failed' | 'error' | 'skipped'
  approved_by?: string
  approved_at?: string
  created_at: string
}

export interface MergeRequest {
  id: string
  gitlab_mr_id?: string
  mr_url?: string
  title?: string
  source_branch?: string
  target_branch?: string
  status: string
  repo_type?: 'monolithic' | 'frontend' | 'backend' | 'workspace'
  repo_name?: string | null
  created_at: string
}

export interface AgentRun {
  id: string
  agent_type: string
  status: string
  started_at?: string
  completed_at?: string
  exit_code?: number
  error?: string
  claude_session_id?: string
}

// ---------- API calls ----------

export interface ZohoStatus {
  id: string
  user_id: string
  zoho_email: string | null
  portal_name: string
  project_id: string
  token_expired: boolean
  is_connected: boolean
  poll_interval_seconds: number
  created_at: string
}

export const authApi = {
  setup: (data: object) => api.post('/setup', data),
  login: (email: string, password: string) => api.post('/login', { email, password }),
  setupStatus: () => api.get('/setup/status'),
}

export const zohoAuthApi = {
  getAuthUrl: () => api.get<{ url: string }>('/zoho/auth/url'),
  exchangeCode: (code: string, state?: string | null, accountsServer?: string | null) =>
    api.post<{ status: string; zoho: ZohoStatus }>('/zoho/auth/callback', {
      code,
      state: state ?? undefined,
      accounts_server: accountsServer ?? undefined,
    }),
  getStatus: () => api.get<ZohoStatus>('/zoho/auth/status'),
  listPortals: () => api.get<{ id: string; name: string; display: string }[]>('/zoho/portals'),
  listProjects: (portal: string) => api.get<{ id: string; name: string }[]>(`/zoho/portals/${portal}/projects`),
  resolveProjectUrl: (url: string) =>
    api.post<{ portal: string; project_id: string; project_name: string | null; url: string }>(
      '/zoho/resolve-project-url',
      { url },
    ),
}

export const githubAuthApi = {
  getAuthUrl: () => api.get<{ url: string }>('/github/auth/url'),
  exchangeCode: (code: string, state?: string | null) =>
    api.post<{ status: string; git: GitConfig }>('/github/auth/callback', { code, state: state ?? undefined }),
  getStatus: () => api.get<GitConfig>('/github/auth/status'),
  listRepos: () => api.get<{ full_name: string; name: string; private: boolean; default_branch: string }[]>('/github/repos'),
}

export const userApi = {
  me: () => api.get<User>('/users/me'),
  updateMe: (data: object) => api.put<User>('/users/me', data),
  zohoConfig: () => api.get('/users/me/zoho'),
  updateZoho: (data: object) => api.put('/users/me/zoho', data),
}

export const projectApi = {
  list: () => api.get<Project[]>('/projects'),
  get: (id: string) => api.get<Project>(`/projects/${id}`),
  create: (data: object) => api.post<Project>('/projects', data),
  update: (id: string, data: object) => api.put<Project>(`/projects/${id}`, data),
  delete: (id: string) => api.delete(`/projects/${id}`),
  techStacks: () => api.get('/projects/tech-stacks'),
  previewWorkspace: (path: string) => api.post<WorkspacePreview>('/projects/workspace/preview', { path }),
  getWorkspace: (id: string) => api.get<WorkspacePreview>(`/projects/${id}/workspace`),
  detectServices: (path: string) =>
    api.post<{ services: WorkspaceService[]; warnings: string[] }>('/projects/workspace/detect-services', { path }),
}

export interface ImportOpenResult {
  found: number
  imported: number
  skipped_existing: number
  warnings: string[]
}

export const pipelineApi = {
  list: (archived = false) => api.get<PipelineRun[]>('/pipelines', { params: { archived } }),
  get: (runId: string) => api.get<PipelineRun>(`/pipelines/${runId}`),
  trigger: (data: object) => api.post<PipelineRun>('/pipelines/trigger', data),
  importOpen: (projectId: string, statuses?: string | null) =>
    api.post<ImportOpenResult>(
      '/pipelines/import-open',
      { project_id: projectId, statuses: statuses ?? null },
      { timeout: 60_000 },
    ),
  importUrl: (projectId: string, url: string) =>
    api.post<PipelineRun>('/pipelines/import-url', { project_id: projectId, url }),
  start: (runId: string) => api.post<PipelineRun>(`/pipelines/${runId}/start`),
  createPrs: (runId: string) => api.post<PipelineRun>(`/pipelines/${runId}/create-prs`),
  cancel: (runId: string) => api.post(`/pipelines/${runId}/cancel`),
  resume: (runId: string, fromState?: string) =>
    api.post(`/pipelines/${runId}/resume`, { from_state: fromState || 'planning' }),
  continuePipeline: (runId: string) =>
    api.post<{ status: string; stage: string }>(`/pipelines/${runId}/continue`),
  logs: (runId: string) => api.get(`/pipelines/${runId}/logs`),

  getPlan: (runId: string) => api.get<Plan>(`/pipelines/${runId}/plan`),
  approvePlan: (runId: string, data?: object) => api.post(`/pipelines/${runId}/plan/approve`, data || {}),
  replan: (runId: string, feedback: string) => api.post(`/pipelines/${runId}/plan/replan`, { feedback }),
  refinePlan: (runId: string, instructions: string) => api.post<Plan>(`/pipelines/${runId}/plan/refine`, { instructions }),

  getTests: (runId: string) => api.get<TestResult>(`/pipelines/${runId}/tests`),
  updateScenarios: (runId: string, scenarios: TestScenario[]) =>
    api.put(`/pipelines/${runId}/tests/scenarios`, { scenarios }),
  approveTests: (runId: string, scenarios: TestScenario[]) =>
    api.post(`/pipelines/${runId}/tests/approve`, { scenarios }),
  skipTests: (runId: string) => api.post(`/pipelines/${runId}/tests/skip`),
  reworkTests: (runId: string, feedback: string) => api.post(`/pipelines/${runId}/tests/rework`, { feedback }),
  retryPlaywright: (runId: string, scenarioIds: string[]) =>
    api.post<{ scenarios: string; browser_test_status: string }>(
      `/pipelines/${runId}/tests/retry-playwright`,
      { scenario_ids: scenarioIds },
      { timeout: 660_000 },  // 11 min — server start (5s) + 10 min test timeout
    ),
  stopPlaywright: (runId: string) =>
    api.post<{ stopped: boolean; pid: number | null }>(`/pipelines/${runId}/tests/stop-playwright`),

  testServerStatus: (runId: string) =>
    api.get<{ running: boolean; url: string | null; configured: boolean }>(`/pipelines/${runId}/test-server/status`),
  startTestServer: (runId: string) =>
    api.post<{ running: boolean; url: string; error?: string; log_tail?: string }>(`/pipelines/${runId}/test-server/start`),
  stopTestServer: (runId: string) =>
    api.post<{ running: boolean }>(`/pipelines/${runId}/test-server/stop`),

  getMR: (runId: string) => api.get<MergeRequest>(`/pipelines/${runId}/mr`),
  confirmMerge: (runId: string, mrId?: string) =>
    api.post<{ status: string; all_merged: boolean; remaining?: number }>(
      `/pipelines/${runId}/mr/confirm-merge`,
      mrId ? { mr_id: mrId } : {},
    ),
  deletePipeline: (runId: string) => api.delete(`/pipelines/${runId}`),
  bulkDelete: (opts: { run_ids?: string[]; statuses?: string[] }) =>
    api.post<{ deleted: number }>('/pipelines/bulk-delete', opts),
  toggleHumanIntervention: (runId: string) => api.patch<{ human_intervention: boolean }>(`/pipelines/${runId}/human-intervention`),
  syncZoho: (runId: string) =>
    api.post<{ zoho_status: string | null; zoho_priority: string | null; zoho_synced_at: string | null; warnings: string[] }>(`/pipelines/${runId}/zoho-sync`),
  getBrowserSettings: (runId: string) => api.get<BrowserSettings>(`/pipelines/${runId}/browser-settings`),
  setBrowserHeadless: (runId: string, headless: boolean) =>
    api.patch<BrowserSettings>(`/pipelines/${runId}/browser-settings`, { headless }),
  captureBrowserSession: (runId: string) => api.post<BrowserSettings>(`/pipelines/${runId}/browser-session/capture`),
  clearBrowserSession: (runId: string) => api.delete<BrowserSettings>(`/pipelines/${runId}/browser-session`),
  archivePipeline: (runId: string) => api.post(`/pipelines/${runId}/archive`),
  unarchivePipeline: (runId: string) => api.post(`/pipelines/${runId}/unarchive`),
  bulkArchive: (run_ids?: string[]) =>
    api.post<{ archived: number }>('/pipelines/bulk-archive', { run_ids }),
  bulkUnarchive: () => api.post<{ unarchived: number }>('/pipelines/bulk-unarchive'),
  getDiff: (runId: string) => api.get<{ files: DiffFile[]; summary: string }>(`/pipelines/${runId}/diff`),
}

export interface DiffFile {
  path: string
  additions: number
  deletions: number
}

export interface ClaudeFile {
  path: string
  content: string
  type: string
  description: string
}

export const claudeSetupApi = {
  listFiles: (projectId: string, repoDir: string) =>
    api.get<ClaudeFile[]>(`/projects/${projectId}/claude-setup/files`, { params: { repo_dir: repoDir } }),
  generate: (projectId: string, repoDir: string, tech: string) =>
    api.post<{ status: string }>(`/projects/${projectId}/claude-setup/generate`, { repo_dir: repoDir, tech }),
  getStatus: (projectId: string, repoDir: string) =>
    api.get<{ status: string; error: string | null; files: ClaudeFile[] }>(
      `/projects/${projectId}/claude-setup/status`,
      { params: { repo_dir: repoDir } },
    ),
  updateFile: (projectId: string, repoDir: string, path: string, content: string) =>
    api.put<ClaudeFile>(`/projects/${projectId}/claude-setup/file`, { repo_dir: repoDir, path, content }),
  deleteFile: (projectId: string, repoDir: string, path: string) =>
    api.delete<{ deleted: string }>(`/projects/${projectId}/claude-setup/file`, { params: { repo_dir: repoDir, path } }),
  refineFile: (projectId: string, repoDir: string, path: string, currentContent: string, instructions: string, tech: string) =>
    api.post<ClaudeFile>(`/projects/${projectId}/claude-setup/refine`, {
      repo_dir: repoDir, path, current_content: currentContent, instructions, tech,
    }, { timeout: 90_000 }),
  push: (projectId: string, repoDir: string, paths: string[]) =>
    api.post<{ branch: string; message: string; pr_url: string | null }>(`/projects/${projectId}/claude-setup/push`, { repo_dir: repoDir, paths }),
}

export default api

export interface BrowserSettings {
  headless: boolean
  login_url: string | null
  session: { saved: boolean; saved_at: string | null; capturing: boolean }
}

/** Live progress of one Playwright scenario, built from __SCENARIO_PROGRESS__ log markers. */
export interface ScenarioProgress {
  state: 'running' | 'passed' | 'failed'
  step: number          // planned steps finished
  total: number         // planned steps in the scenario
  actions: number       // browser actions so far
  stepActions: number   // browser actions since the last finished step
  action: string        // latest browser action (or the failure reason once failed)
  startedAt: number     // ms epoch
  updatedAt: number
}
