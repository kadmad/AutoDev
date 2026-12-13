import { useState, useEffect } from 'react'
import { useNavigate, useParams, Link } from 'react-router-dom'
import { projectApi, pipelineApi, githubAuthApi, zohoAuthApi, GitConfig, WorkspacePreview, WorkspaceService } from '../services/api'
import GuidanceNote from '../components/GuidanceNote'

const FRONTEND_STACKS = ['react', 'next', 'vue', 'angular']
const BACKEND_STACKS = ['fastapi', 'django', 'express', 'rails']

export default function ProjectForm() {
  const navigate = useNavigate()
  const { id } = useParams()
  const isEdit = Boolean(id)

  const [form, setForm] = useState({
    name: '',
    description: '',
    monolithic_dir: '',
    frontend_dir: '',
    backend_dir: '',
    frontend_tech: 'react',
    backend_tech: 'fastapi',
    test_command: 'npx playwright test',
    gitlab_repo_url: '',
    gitlab_project_id: '',
    gitlab_token: '',
    base_branch: 'develop',
    pr_checklist: ['Code reviewed', 'Tests pass', 'Documentation updated'],
    git_provider: '' as '' | 'github' | 'gitlab',
    repo_full_name: '',
    frontend_repo_full_name: '',
    backend_repo_full_name: '',
    frontend_base_branch: '',
    backend_base_branch: '',
    zoho_portal_name: '',
    zoho_project_id: '',
    zoho_project_name: '',
    server_start_command: '',
    server_port: '',
    test_instructions: '',
    human_intervention: true,
    workspace_file: '',
    import_open_tasks: false,
    zoho_import_statuses: '',
    create_feature_branch: true,
    auto_create_pr: false,
  })
  const [workspaceServices, setWorkspaceServices] = useState<WorkspaceService[]>([])
  const [svcDetecting, setSvcDetecting] = useState(false)
  const [svcError, setSvcError] = useState('')
  const [dirMode, setDirMode] = useState<'dirs' | 'workspace'>('dirs')
  const [wsPreview, setWsPreview] = useState<WorkspacePreview | null>(null)
  const [wsLoading, setWsLoading] = useState(false)
  const [wsError, setWsError] = useState('')
  const [hadImportOn, setHadImportOn] = useState(false)
  const [zohoUrl, setZohoUrl] = useState('')
  const [zohoResolving, setZohoResolving] = useState(false)
  const [zohoResolveError, setZohoResolveError] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [newChecklistItem, setNewChecklistItem] = useState('')
  const [githubStatus, setGithubStatus] = useState<GitConfig | null>(null)
  const [githubRepos, setGithubRepos] = useState<{ full_name: string; name: string; private: boolean; default_branch: string }[]>([])
  const [connectingGitHub, setConnectingGitHub] = useState(false)

  // Load GitHub connection status on mount
  useEffect(() => {
    githubAuthApi.getStatus()
      .then((resp) => setGithubStatus(resp.data))
      .catch(() => setGithubStatus(null))
  }, [])

  // Load repos when GitHub is connected and GitHub provider is selected
  useEffect(() => {
    if (form.git_provider === 'github' && githubStatus?.is_connected) {
      githubAuthApi.listRepos()
        .then((resp) => setGithubRepos(resp.data))
        .catch(() => setGithubRepos([]))
    }
  }, [form.git_provider, githubStatus])

  useEffect(() => {
    if (isEdit && id) {
      projectApi.get(id).then((resp) => {
        const p = resp.data
        setForm({
          name: p.name,
          description: p.description || '',
          monolithic_dir: p.monolithic_dir || '',
          frontend_dir: p.frontend_dir || '',
          backend_dir: p.backend_dir || '',
          frontend_tech: p.frontend_tech || 'react',
          backend_tech: p.backend_tech || 'fastapi',
          test_command: p.test_command || 'npx playwright test',
          gitlab_repo_url: p.gitlab_repo_url || '',
          gitlab_project_id: p.gitlab_project_id || '',
          gitlab_token: '',
          base_branch: p.base_branch || 'develop',
          pr_checklist: p.pr_checklist || [],
          git_provider: (p.git_provider as '' | 'github' | 'gitlab') || '',
          repo_full_name: p.repo_full_name || '',
          frontend_repo_full_name: p.frontend_repo_full_name || '',
          backend_repo_full_name: p.backend_repo_full_name || '',
          frontend_base_branch: p.frontend_base_branch || '',
          backend_base_branch: p.backend_base_branch || '',
          zoho_portal_name: p.zoho_portal_name || '',
          zoho_project_id: p.zoho_project_id || '',
          zoho_project_name: p.zoho_project_name || '',
          server_start_command: p.server_start_command || '',
          server_port: p.server_port ? String(p.server_port) : '',
          test_instructions: p.test_instructions || '',
          human_intervention: p.human_intervention !== false,
          workspace_file: p.workspace_file || '',
          import_open_tasks: p.import_open_tasks === true,
          zoho_import_statuses: p.zoho_import_statuses || '',
          create_feature_branch: p.create_feature_branch !== false,
          auto_create_pr: p.auto_create_pr === true && p.create_feature_branch !== false,
        })
        setWorkspaceServices(
          (p.workspace_services || []).map((s) => ({
            name: s.name || '',
            repo: s.repo || '',
            command: s.command || '',
            port: s.port ?? null,
            cwd: s.cwd || '',
          })),
        )
        setHadImportOn(p.import_open_tasks === true)
        if (p.zoho_portal_name && p.zoho_project_id) {
          setZohoUrl(`https://projects.zoho.com/portal/${p.zoho_portal_name}#zp/projects/${p.zoho_project_id}`)
        }
        if (p.workspace_file) {
          setDirMode('workspace')
          projectApi.getWorkspace(p.id).then((r) => setWsPreview(r.data)).catch(() => {})
        }
      })
    }
  }, [id, isEdit])

  const handleConnectGitHub = async () => {
    setConnectingGitHub(true)
    try {
      const resp = await githubAuthApi.getAuthUrl()
      window.location.href = resp.data.url
    } catch {
      setConnectingGitHub(false)
    }
  }

  const handleResolveZohoUrl = async (url = zohoUrl) => {
    const trimmed = url.trim()
    if (!trimmed) return
    setZohoResolving(true)
    setZohoResolveError('')
    try {
      const { data } = await zohoAuthApi.resolveProjectUrl(trimmed)
      setForm((prev) => ({
        ...prev,
        zoho_portal_name: data.portal,
        zoho_project_id: data.project_id,
        zoho_project_name: data.project_name || prev.zoho_project_name,
      }))
      setZohoUrl(data.url)
    } catch (e: any) {
      setZohoResolveError(e.response?.data?.detail || 'Could not read that Zoho URL')
      setForm((prev) => ({ ...prev, zoho_portal_name: '', zoho_project_id: '', zoho_project_name: '' }))
    } finally {
      setZohoResolving(false)
    }
  }

  const clearZohoLink = () => {
    setZohoUrl('')
    setZohoResolveError('')
    setForm((prev) => ({ ...prev, zoho_portal_name: '', zoho_project_id: '', zoho_project_name: '' }))
  }

  const handleDetectWorkspace = async () => {
    setWsLoading(true); setWsError(''); setWsPreview(null)
    try {
      const r = await projectApi.previewWorkspace(form.workspace_file.trim())
      setWsPreview(r.data)
    } catch (e: any) {
      setWsError(e.response?.data?.detail || 'Could not read the workspace')
    } finally { setWsLoading(false) }
  }

  const handleDetectServices = async () => {
    if (!form.workspace_file.trim()) return
    setSvcDetecting(true); setSvcError('')
    try {
      const r = await projectApi.detectServices(form.workspace_file.trim())
      const next = (r.data.services || []).map((s) => ({
        name: s.name || '',
        repo: s.repo || '',
        command: s.command || '',
        port: s.port ?? null,
        cwd: s.cwd || '',
      }))
      setWorkspaceServices(next)
      if (r.data.warnings?.length) setSvcError(r.data.warnings.join(' · '))
      if (!next.length) setSvcError(r.data.warnings?.join(' · ') || 'No start/dev tasks found in tasks.json')
    } catch (e: any) {
      setSvcError(e.response?.data?.detail || 'Could not read VS Code tasks')
    } finally { setSvcDetecting(false) }
  }

  const updateService = (i: number, patch: Partial<WorkspaceService>) => {
    setWorkspaceServices((prev) => prev.map((s, j) => (j === i ? { ...s, ...patch } : s)))
  }

  const handleSubmit = async () => {
    setLoading(true)
    setError('')
    try {
      const payload = {
        ...form,
        // exactly one way of locating code: a workspace, or directories
        monolithic_dir: dirMode === 'workspace' ? null : (form.monolithic_dir || null),
        frontend_dir: dirMode === 'workspace' ? '' : form.frontend_dir,
        backend_dir: dirMode === 'workspace' ? '' : form.backend_dir,
        workspace_file: dirMode === 'workspace' ? (form.workspace_file.trim() || null) : null,
        import_open_tasks: form.import_open_tasks,
        zoho_import_statuses: form.zoho_import_statuses.trim() || null,
        create_feature_branch: form.create_feature_branch,
        auto_create_pr: form.create_feature_branch ? form.auto_create_pr : false,
        pr_checklist: form.pr_checklist.filter(Boolean),
        git_provider: form.git_provider || null,
        repo_full_name: form.repo_full_name || null,
        frontend_repo_full_name: form.frontend_repo_full_name || null,
        backend_repo_full_name: form.backend_repo_full_name || null,
        frontend_base_branch: form.frontend_base_branch || null,
        backend_base_branch: form.backend_base_branch || null,
        zoho_portal_name: form.zoho_portal_name || null,
        zoho_project_id: form.zoho_project_id || null,
        zoho_project_name: form.zoho_project_name || null,
        server_start_command: dirMode === 'workspace' ? null : (form.server_start_command || null),
        server_port: form.server_port ? parseInt(form.server_port, 10) : null,
        test_instructions: form.test_instructions.trim() || null,
        workspace_services: dirMode === 'workspace'
          ? workspaceServices
              .filter((s) => s.command.trim())
              .map((s) => ({
                name: s.name || s.repo || 'service',
                repo: s.repo || undefined,
                command: s.command.trim(),
                port: s.port != null && String(s.port) !== '' ? Number(s.port) : null,
                cwd: s.cwd || undefined,
              }))
          : null,
        human_intervention: form.human_intervention,
      }
      let projectId = id
      if (isEdit && id) {
        await projectApi.update(id, payload)
      } else {
        projectId = (await projectApi.create(payload)).data.id
      }
      // Auto mode: fetch the developer's open Zoho tasks once (saved as "Imported" — never started).
      // Manual mode fetches nothing. On edit, only when the toggle was just switched on.
      let importNote = ''
      if (form.import_open_tasks && projectId && (!isEdit || !hadImportOn)) {
        try {
          const r = await pipelineApi.importOpen(projectId)
          importNote = `Imported ${r.data.imported} open Zoho task(s) from ${r.data.found} found. Open one and press Start when ready.`
        } catch (ie: any) {
          importNote = `Project saved, but importing Zoho tasks failed: ${ie.response?.data?.detail || 'unknown error'}. Use "Import from Zoho" on the dashboard to retry.`
        }
      }
      navigate(importNote ? '/' : '/projects', { state: importNote ? { importNote } : undefined })
    } catch (e: any) {
      setError(e.response?.data?.detail || 'Failed to save project')
    } finally {
      setLoading(false)
    }
  }

  const set = (key: string, value: string) => setForm((prev) => ({ ...prev, [key]: value }))

  return (
    <div className="max-w-2xl">
      <h1 className="text-2xl font-bold mb-6">{isEdit ? 'Edit Project' : 'New Project'}</h1>

      {error && (
        <div className="mb-4 rounded-lg bg-red-50 border border-red-200 text-red-700 p-3 text-sm">{error}</div>
      )}

      <div className="space-y-6">
        {/* Pipeline Mode */}
        <section className="rounded-xl border bg-white p-5">
          <h2 className="font-semibold mb-1">Pipeline Mode</h2>
          <p className="text-xs text-gray-500 mb-4">
            Controls how much human input is required during the pipeline run.
          </p>

          <div
            className={`relative rounded-xl border-2 p-4 cursor-pointer transition-all select-none ${
              form.human_intervention
                ? 'border-blue-400 bg-blue-50'
                : 'border-indigo-400 bg-indigo-50'
            }`}
            onClick={() => setForm((prev) => ({ ...prev, human_intervention: !prev.human_intervention }))}
          >
            {/* Toggle switch */}
            <div className="flex items-start justify-between gap-4">
              <div className="flex-1">
                <div className="flex items-center gap-2 mb-1">
                  <span className={`text-sm font-semibold ${form.human_intervention ? 'text-blue-800' : 'text-indigo-800'}`}>
                    {form.human_intervention ? 'Human Intervention Required' : 'Fully Automated'}
                  </span>
                  <span className={`text-xs rounded-full px-2 py-0.5 font-medium ${
                    form.human_intervention
                      ? 'bg-blue-100 text-blue-700'
                      : 'bg-indigo-100 text-indigo-700'
                  }`}>
                    {form.human_intervention ? 'ON' : 'OFF'}
                  </span>
                </div>
                <p className="text-xs text-gray-600 leading-relaxed">
                  {form.human_intervention
                    ? 'Pipeline pauses at plan review, manual testing, and PR confirmation. You control each step.'
                    : 'Plan is auto-approved. Manual tests skipped. If all Playwright tests pass → PR created automatically. If any fail → you review and decide.'}
                </p>
              </div>
              {/* Visual toggle */}
              <div className={`shrink-0 mt-0.5 w-11 h-6 rounded-full transition-colors relative ${
                form.human_intervention ? 'bg-blue-500' : 'bg-indigo-500'
              }`}>
                <div className={`absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform ${
                  form.human_intervention ? 'translate-x-0.5' : 'translate-x-5'
                }`} />
              </div>
            </div>

            {/* Step indicators */}
            <div className="mt-3 flex flex-wrap gap-2">
              {[
                { label: 'Plan Review',     auto: !form.human_intervention },
                { label: 'Manual Testing',  auto: !form.human_intervention },
                { label: 'Playwright Tests',auto: false },
                { label: 'Create PR',       auto: form.create_feature_branch && form.auto_create_pr },
              ].map((step) => (
                <span
                  key={step.label}
                  className={`inline-flex items-center gap-1 text-xs rounded-full border px-2 py-0.5 ${
                    step.auto
                      ? 'border-indigo-200 bg-white text-indigo-600'
                      : 'border-blue-200 bg-white text-blue-600'
                  }`}
                >
                  {step.auto ? (
                    <svg className="h-3 w-3" viewBox="0 0 12 12" fill="none">
                      <path d="M2 6.5l2.5 2.5 5.5-5.5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round"/>
                    </svg>
                  ) : (
                    <svg className="h-3 w-3" viewBox="0 0 12 12" fill="none">
                      <circle cx="6" cy="6" r="4" stroke="currentColor" strokeWidth="1.5"/>
                      <path d="M6 4v2.5l1.5 1" stroke="currentColor" strokeWidth="1.2" strokeLinecap="round"/>
                    </svg>
                  )}
                  {step.label}
                  <span className={`font-medium ${step.auto ? 'text-indigo-500' : 'text-blue-500'}`}>
                    {step.auto ? 'auto' : 'manual'}
                  </span>
                </span>
              ))}
            </div>
          </div>
        </section>

        {/* Basic Info */}
        <section className="rounded-xl border bg-white p-5 space-y-4">
          <h2 className="font-semibold">Basic Information</h2>
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">Project Name *</label>
            <input
              className="w-full rounded-lg border px-3 py-2 text-sm"
              value={form.name}
              onChange={(e) => set('name', e.target.value)}
              placeholder="My App"
            />
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">Description</label>
            <textarea
              className="w-full rounded-lg border px-3 py-2 text-sm"
              value={form.description}
              onChange={(e) => set('description', e.target.value)}
              rows={2}
              placeholder="Brief description of the project"
            />
          </div>
        </section>


        {/* Feature branch + Auto-create PRs */}
        <section className="rounded-xl border bg-white p-5 space-y-4">
          <div>
            <h2 className="font-semibold mb-1">Git branch &amp; pull requests</h2>
            <p className="text-xs text-gray-500 mb-3">
              Choose whether AutoDev forks a feature branch from the base branch, or writes on the branch you already have checked out.
              Auto-create PRs is only available when a feature branch is created.
            </p>
          </div>

          <div
            className={`relative rounded-xl border-2 p-4 cursor-pointer transition-all select-none ${
              form.create_feature_branch ? 'border-sky-400 bg-sky-50' : 'border-gray-200 bg-gray-50'
            }`}
            onClick={() => setForm((prev) => {
              const next = !prev.create_feature_branch
              return {
                ...prev,
                create_feature_branch: next,
                auto_create_pr: next ? prev.auto_create_pr : false,
              }
            })}
          >
            <div className="flex items-start justify-between gap-4">
              <div className="flex-1">
                <div className="flex items-center gap-2 mb-1">
                  <span className={`text-sm font-semibold ${form.create_feature_branch ? 'text-sky-800' : 'text-gray-800'}`}>
                    Create feature branch
                  </span>
                  <span className={`text-xs rounded-full px-2 py-0.5 font-medium ${
                    form.create_feature_branch ? 'bg-sky-100 text-sky-700' : 'bg-gray-200 text-gray-600'
                  }`}>
                    {form.create_feature_branch ? 'ON' : 'OFF'}
                  </span>
                </div>
                <p className="text-xs text-gray-600 leading-relaxed">
                  {form.create_feature_branch
                    ? 'Forks a task branch from the base branch (worktree). Changes stay isolated; you can auto-create a PR to base.'
                    : 'Writes on the currently checked-out branch in your project dirs. No new branch, no PR path.'}
                </p>
              </div>
              <div className={`shrink-0 mt-0.5 w-11 h-6 rounded-full transition-colors relative ${
                form.create_feature_branch ? 'bg-sky-500' : 'bg-gray-300'
              }`}>
                <div className={`absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform ${
                  form.create_feature_branch ? 'translate-x-5' : 'translate-x-0.5'
                }`} />
              </div>
            </div>
          </div>

          <div
            className={`relative rounded-xl border-2 p-4 transition-all select-none ${
              !form.create_feature_branch
                ? 'border-gray-100 bg-gray-50 opacity-60 cursor-not-allowed'
                : form.auto_create_pr
                  ? 'border-teal-400 bg-teal-50 cursor-pointer'
                  : 'border-gray-200 bg-gray-50 cursor-pointer'
            }`}
            onClick={() => {
              if (!form.create_feature_branch) return
              setForm((prev) => ({ ...prev, auto_create_pr: !prev.auto_create_pr }))
            }}
            title={!form.create_feature_branch ? 'Turn on “Create feature branch” to enable Auto-create PRs' : undefined}
          >
            <div className="flex items-start justify-between gap-4">
              <div className="flex-1">
                <div className="flex items-center gap-2 mb-1">
                  <span className={`text-sm font-semibold ${form.auto_create_pr && form.create_feature_branch ? 'text-teal-800' : 'text-gray-800'}`}>
                    Auto-create PRs
                  </span>
                  <span className={`text-xs rounded-full px-2 py-0.5 font-medium ${
                    form.auto_create_pr && form.create_feature_branch ? 'bg-teal-100 text-teal-700' : 'bg-gray-200 text-gray-600'
                  }`}>
                    {form.create_feature_branch && form.auto_create_pr ? 'ON' : 'OFF'}
                  </span>
                </div>
                <p className="text-xs text-gray-600 leading-relaxed">
                  {!form.create_feature_branch
                    ? 'Disabled while writing on the current branch. Enable “Create feature branch” first.'
                    : form.auto_create_pr
                      ? 'After tests, AutoDev opens PRs to the base branch for each changed repository.'
                      : 'After tests, the pipeline stops with local branches/worktrees only. Raise PRs yourself when ready.'}
                </p>
              </div>
              <div className={`shrink-0 mt-0.5 w-11 h-6 rounded-full transition-colors relative ${
                form.create_feature_branch && form.auto_create_pr ? 'bg-teal-500' : 'bg-gray-300'
              }`}>
                <div className={`absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform ${
                  form.create_feature_branch && form.auto_create_pr ? 'translate-x-5' : 'translate-x-0.5'
                }`} />
              </div>
            </div>
          </div>
          <p className="text-xs text-gray-500">
            Only one AI stage runs at a time per project (planning / developing / …). Other projects can run in parallel.
            Feature branches are named from the Zoho task number (e.g. <code>autodev/TA1-T24-…</code>) off the base branch.
          </p>
        </section>

        {/* How the code is located */}
        <section className="rounded-xl border bg-white p-5">
          <h2 className="font-semibold mb-1">Code Location</h2>
          <p className="text-xs text-gray-500 mb-3">
            Point the project at plain directories, or at a VS Code workspace that holds many repositories
            (microservices / packages). A task can then change any number of them and gets one PR per changed repository.
          </p>
          <div className="inline-flex rounded-lg border overflow-hidden text-sm">
            {([['dirs', 'Directories'], ['workspace', 'VS Code workspace']] as const).map(([mode, label]) => (
              <button
                key={mode}
                type="button"
                onClick={() => setDirMode(mode)}
                className={`px-4 py-1.5 ${dirMode === mode ? 'bg-blue-600 text-white' : 'bg-white text-gray-600 hover:bg-gray-50'}`}
              >
                {label}
              </button>
            ))}
          </div>
        </section>

        {dirMode === 'workspace' && (
          <section className="rounded-xl border bg-white p-5 space-y-3">
            <h2 className="font-semibold">VS Code Workspace</h2>
            <GuidanceNote title="Absolute path to a .code-workspace file">
              <p>Every folder in the workspace is mapped to the git repository containing it. You can also give a directory that directly contains several repositories.</p>
              <p>Example: <code>/Users/me/work/backend.code-workspace</code></p>
            </GuidanceNote>
            <div className="flex gap-2">
              <input
                className="flex-1 rounded-lg border px-3 py-2 text-sm font-mono"
                value={form.workspace_file}
                onChange={(e) => { set('workspace_file', e.target.value); setWsPreview(null) }}
                placeholder="/absolute/path/to/backend.code-workspace"
              />
              <button
                type="button"
                onClick={handleDetectWorkspace}
                disabled={!form.workspace_file.trim() || wsLoading}
                className="rounded-lg border px-4 py-2 text-sm hover:bg-gray-50 disabled:opacity-50"
              >
                {wsLoading ? 'Reading…' : 'Detect repositories'}
              </button>
            </div>
            {wsError && <p className="text-sm text-red-600">{wsError}</p>}
            {wsPreview && (
              <div className="rounded-lg border bg-gray-50 p-3 text-sm">
                <div className="font-medium mb-2">{wsPreview.repos.length} repositories</div>
                {wsPreview.repos.length === 0 && wsPreview.warnings.length === 0 && (
                  <p className="text-xs text-gray-500">No repositories detected.</p>
                )}
                <ul className="space-y-1">
                  {wsPreview.repos.map((r) => (
                    <li key={r.path} className="flex items-center justify-between gap-3">
                      <span className="font-mono">{r.name}</span>
                      <span className="text-xs text-gray-500 truncate">
                        {r.repo_full_name ? `${r.provider ?? 'git'}: ${r.repo_full_name}` : 'no origin remote'}
                        {r.default_branch ? ` · ${r.default_branch}` : ''}
                      </span>
                    </li>
                  ))}
                </ul>
                {wsPreview.warnings.map((w) => (
                  <p key={w} className="mt-2 text-xs text-amber-700">⚠ {w}</p>
                ))}
              </div>
            )}
            <p className="text-xs text-gray-400">
              The planner reads all repositories and names the ones that must change. Only those get an isolated branch,
              and each repository that actually changed gets its own PR on its own remote. Configure multi-service starts
              under Playwright Testing (from VS Code tasks.json).
            </p>
          </section>
        )}

        {/* Directories */}
        {dirMode === 'dirs' && (
        <section className="rounded-xl border bg-white p-5 space-y-4">
          <h2 className="font-semibold">Project Directories</h2>
          <GuidanceNote title="Absolute Paths Required">
            <p>These must be absolute paths on the machine where AutoDev is running.</p>
            <p>Example: <code>/home/user/projects/myapp</code></p>
          </GuidanceNote>

          {/* Monolithic */}
          <div>
            <div className="flex items-center gap-2 mb-1">
              <label className="block text-sm font-medium text-gray-700">Monolithic Directory</label>
              <span className="text-xs bg-purple-50 text-purple-700 border border-purple-200 rounded px-1.5 py-0.5">
                Django / Rails / full-stack in one dir
              </span>
            </div>
            <input
              className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
              value={form.monolithic_dir}
              onChange={(e) => set('monolithic_dir', e.target.value)}
              placeholder="/absolute/path/to/project"
            />
            <p className="mt-1 text-xs text-gray-400">
              Set this when backend + frontend share one directory. A single agent implements all changes here.
              Leave blank and use the fields below for separate frontend/backend directories.
            </p>
          </div>

          {/* Separator */}
          {!form.monolithic_dir && (
            <>
              <div className="flex items-center gap-3">
                <div className="flex-1 border-t border-gray-200" />
                <span className="text-xs text-gray-400">or split directories</span>
                <div className="flex-1 border-t border-gray-200" />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Frontend Directory</label>
                <input
                  className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
                  value={form.frontend_dir}
                  onChange={(e) => set('frontend_dir', e.target.value)}
                  placeholder="/absolute/path/to/frontend"
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Backend Directory</label>
                <input
                  className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
                  value={form.backend_dir}
                  onChange={(e) => set('backend_dir', e.target.value)}
                  placeholder="/absolute/path/to/backend"
                />
              </div>
            </>
          )}
        </section>
        )}

        {/* Tech Stack */}
        <section className="rounded-xl border bg-white p-5 space-y-4">
          <h2 className="font-semibold">Tech Stack</h2>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className="block text-sm font-medium text-gray-700 mb-1">Frontend</label>
              <select
                className="w-full rounded-lg border px-3 py-2 text-sm"
                value={form.frontend_tech}
                onChange={(e) => set('frontend_tech', e.target.value)}
              >
                {FRONTEND_STACKS.map((s) => <option key={s} value={s}>{s}</option>)}
              </select>
            </div>
            <div>
              <label className="block text-sm font-medium text-gray-700 mb-1">Backend</label>
              <select
                className="w-full rounded-lg border px-3 py-2 text-sm"
                value={form.backend_tech}
                onChange={(e) => set('backend_tech', e.target.value)}
              >
                {BACKEND_STACKS.map((s) => <option key={s} value={s}>{s}</option>)}
              </select>
            </div>
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">Test Command</label>
            <input
              className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
              value={form.test_command}
              onChange={(e) => set('test_command', e.target.value)}
              placeholder="npx playwright test"
            />
          </div>
        </section>

        {/* Git Provider */}
        <section className="rounded-xl border bg-white p-5 space-y-4">
          <h2 className="font-semibold">Git Provider</h2>
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">Provider</label>
            <select
              className="w-full rounded-lg border px-3 py-2 text-sm"
              value={form.git_provider}
              onChange={(e) => setForm((p) => ({ ...p, git_provider: e.target.value as '' | 'github' | 'gitlab', repo_full_name: '' }))}
            >
              <option value="">None</option>
              <option value="github">GitHub</option>
              <option value="gitlab">GitLab</option>
            </select>
          </div>

          {/* GitHub fields */}
          {form.git_provider === 'github' && (
            <div className="space-y-3">
              {githubStatus?.is_connected ? (
                <>
                  <div className="flex items-center gap-2 text-sm text-green-700 bg-green-50 border border-green-200 rounded-lg px-3 py-2">
                    <span className="h-2 w-2 rounded-full bg-green-500 shrink-0" />
                    Connected as <strong>{githubStatus.username}</strong>
                  </div>
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">Repository</label>
                    {githubRepos.length > 0 ? (
                      <select
                        className="w-full rounded-lg border px-3 py-2 text-sm"
                        value={form.repo_full_name}
                        onChange={(e) => set('repo_full_name', e.target.value)}
                      >
                        <option value="">Select a repository…</option>
                        {githubRepos.map((r) => (
                          <option key={r.full_name} value={r.full_name}>
                            {r.full_name}{r.private ? ' (private)' : ''}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
                        value={form.repo_full_name}
                        onChange={(e) => set('repo_full_name', e.target.value)}
                        placeholder="owner/repo"
                      />
                    )}
                  </div>
                </>
              ) : (
                <div className="space-y-2">
                  <p className="text-sm text-gray-500">Connect your GitHub account to enable automatic PR creation.</p>
                  <button
                    type="button"
                    onClick={handleConnectGitHub}
                    disabled={connectingGitHub}
                    className="inline-flex items-center gap-2 rounded-lg bg-gray-900 px-4 py-2 text-sm text-white hover:bg-black disabled:opacity-50"
                  >
                    {connectingGitHub ? 'Redirecting…' : 'Connect GitHub'}
                  </button>
                  <div className="pt-1">
                    <label className="block text-sm font-medium text-gray-700 mb-1">Or enter repo manually</label>
                    <input
                      className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
                      value={form.repo_full_name}
                      onChange={(e) => set('repo_full_name', e.target.value)}
                      placeholder="owner/repo"
                    />
                  </div>
                </div>
              )}
            </div>
          )}

          {/* GitLab fields */}
          {form.git_provider === 'gitlab' && (
            <div className="space-y-3">
              <GuidanceNote title="GitLab Personal Access Token">
                <p>Go to <strong>GitLab → User Settings → Access Tokens</strong></p>
                <p>Required scopes: <code>api</code>, <code>read_repository</code>, <code>write_repository</code></p>
                <p>Project ID: found in <strong>GitLab → Project → Settings → General</strong></p>
              </GuidanceNote>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">GitLab Repo URL</label>
                <input
                  className="w-full rounded-lg border px-3 py-2 text-sm"
                  value={form.gitlab_repo_url}
                  onChange={(e) => set('gitlab_repo_url', e.target.value)}
                  placeholder="https://gitlab.com"
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">GitLab Project ID</label>
                <input
                  className="w-full rounded-lg border px-3 py-2 text-sm"
                  value={form.gitlab_project_id}
                  onChange={(e) => set('gitlab_project_id', e.target.value)}
                  placeholder="12345"
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Personal Access Token {isEdit && <span className="text-gray-400">(leave blank to keep existing)</span>}
                </label>
                <input
                  type="password"
                  className="w-full rounded-lg border px-3 py-2 text-sm"
                  value={form.gitlab_token}
                  onChange={(e) => set('gitlab_token', e.target.value)}
                  placeholder={isEdit ? '••••••••' : 'glpat-xxxx'}
                />
              </div>
            </div>
          )}

          {/* Base branch — always shown (used as default / monolithic) */}
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">
              Base Branch
              {!form.monolithic_dir && form.frontend_dir && form.backend_dir && (
                <span className="ml-1.5 text-xs font-normal text-gray-400">(shared default — override per service below)</span>
              )}
            </label>
            <input
              className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
              value={form.base_branch}
              onChange={(e) => set('base_branch', e.target.value)}
              placeholder="develop"
            />
          </div>

          {/* Per-service git settings — only when separate frontend + backend dirs */}
          {!form.monolithic_dir && form.frontend_dir && form.backend_dir && (
            <div className="rounded-lg border border-dashed border-blue-200 bg-blue-50/40 p-4 space-y-4">
              <p className="text-xs font-semibold text-blue-700 uppercase tracking-wide">
                Split-Repo Settings
                <span className="ml-1.5 font-normal normal-case text-blue-500">
                  — configure when frontend and backend live in separate repositories
                </span>
              </p>

              <div className="grid grid-cols-2 gap-4">
                {/* Backend */}
                <div className="space-y-3">
                  <h4 className="text-xs font-semibold text-gray-600 flex items-center gap-1">
                    <span className="inline-block h-2 w-2 rounded-full bg-orange-400" />
                    Backend
                  </h4>
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">Base Branch</label>
                    <input
                      className="w-full rounded-lg border px-2.5 py-1.5 text-sm font-mono"
                      value={form.backend_base_branch}
                      onChange={(e) => set('backend_base_branch', e.target.value)}
                      placeholder={form.base_branch || 'develop'}
                    />
                  </div>
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">Repository</label>
                    <input
                      className="w-full rounded-lg border px-2.5 py-1.5 text-sm font-mono"
                      value={form.backend_repo_full_name}
                      onChange={(e) => set('backend_repo_full_name', e.target.value)}
                      placeholder={form.repo_full_name || 'owner/backend-repo'}
                    />
                    <p className="mt-0.5 text-xs text-gray-400">Leave blank to use the shared repo above</p>
                  </div>
                </div>

                {/* Frontend */}
                <div className="space-y-3">
                  <h4 className="text-xs font-semibold text-gray-600 flex items-center gap-1">
                    <span className="inline-block h-2 w-2 rounded-full bg-blue-400" />
                    Frontend
                  </h4>
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">Base Branch</label>
                    <input
                      className="w-full rounded-lg border px-2.5 py-1.5 text-sm font-mono"
                      value={form.frontend_base_branch}
                      onChange={(e) => set('frontend_base_branch', e.target.value)}
                      placeholder={form.base_branch || 'develop'}
                    />
                  </div>
                  <div>
                    <label className="block text-xs font-medium text-gray-600 mb-1">Repository</label>
                    <input
                      className="w-full rounded-lg border px-2.5 py-1.5 text-sm font-mono"
                      value={form.frontend_repo_full_name}
                      onChange={(e) => set('frontend_repo_full_name', e.target.value)}
                      placeholder={form.repo_full_name || 'owner/frontend-repo'}
                    />
                    <p className="mt-0.5 text-xs text-gray-400">Leave blank to use the shared repo above</p>
                  </div>
                </div>
              </div>

              {form.backend_repo_full_name && form.frontend_repo_full_name &&
               form.backend_repo_full_name !== form.frontend_repo_full_name && (
                <div className="flex items-center gap-2 rounded-lg bg-green-50 border border-green-200 px-3 py-2 text-xs text-green-700">
                  <span className="h-1.5 w-1.5 rounded-full bg-green-500 shrink-0" />
                  Two separate PRs will be created — one for each repository.
                </div>
              )}
            </div>
          )}
        </section>

        {/* Zoho Project */}
        <section className="rounded-xl border bg-white p-5 space-y-4">
          <h2 className="font-semibold">Zoho Project</h2>
          <p className="text-xs text-gray-500">
            Paste the project URL from Zoho Projects. Leave blank to use the account-level defaults from Settings.
          </p>
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">Zoho project URL</label>
            <div className="flex gap-2">
              <input
                className="flex-1 rounded-lg border px-3 py-2 text-sm font-mono"
                value={zohoUrl}
                onChange={(e) => {
                  setZohoUrl(e.target.value)
                  setZohoResolveError('')
                }}
                onBlur={() => {
                  if (zohoUrl.trim() && !(form.zoho_portal_name && form.zoho_project_id && zohoUrl.includes(form.zoho_project_id))) {
                    handleResolveZohoUrl()
                  }
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    handleResolveZohoUrl()
                  }
                }}
                placeholder="https://projects.zoho.com/portal/acme#zp/projects/1234567890"
              />
              <button
                type="button"
                onClick={() => handleResolveZohoUrl()}
                disabled={!zohoUrl.trim() || zohoResolving}
                className="rounded-lg border px-4 py-2 text-sm hover:bg-gray-50 disabled:opacity-50"
              >
                {zohoResolving ? 'Reading…' : 'Connect'}
              </button>
              {(form.zoho_portal_name || zohoUrl) && (
                <button
                  type="button"
                  onClick={clearZohoLink}
                  className="rounded-lg border px-3 py-2 text-sm text-gray-500 hover:bg-gray-50"
                >
                  Clear
                </button>
              )}
            </div>
            <p className="mt-1 text-xs text-gray-400">
              Open the project in Zoho and copy the address bar. Connect verifies you can access it with the Zoho
              account linked in Settings. A task URL from that project works too.
            </p>
            {zohoResolveError && <p className="mt-2 text-sm text-red-600">{zohoResolveError}</p>}
            {form.zoho_portal_name && form.zoho_project_id && !zohoResolveError && (
              <div className="mt-3 rounded-lg border border-green-200 bg-green-50 px-3 py-2 text-sm text-green-900">
                <div className="font-medium">
                  Linked{form.zoho_project_name ? `: ${form.zoho_project_name}` : ''}
                </div>
                <div className="text-xs text-green-700 mt-0.5 font-mono">
                  portal/{form.zoho_portal_name} · project {form.zoho_project_id}
                </div>
              </div>
            )}
          </div>

          {/* Existing open tasks */}
          <div className="border-t pt-4 space-y-3">
            <label className="block text-sm font-medium text-gray-700">Tasks already assigned to you in Zoho</label>
            <div>
              <label className="block text-xs font-medium text-gray-600 mb-1">
                Import statuses (optional)
              </label>
              <input
                className="w-full rounded-lg border px-3 py-2 text-sm"
                value={form.zoho_import_statuses}
                onChange={(e) => set('zoho_import_statuses', e.target.value)}
                placeholder="Open, In Progress"
              />
              <p className="mt-1 text-xs text-gray-400">
                Comma-separated Zoho status names. Leave blank to fetch all non-closed tasks assigned to you.
                Used for Auto-import and Dashboard → Fetch my open tasks.
              </p>
            </div>
            <div className="grid grid-cols-2 gap-3">
              {([
                [false, 'Manual', 'Nothing is fetched. Add a task by pasting its Zoho URL (Dashboard → Import from Zoho), or let new assignments arrive by webhook.'],
                [true, 'Auto-import now', `Right after saving, fetch Zoho tasks assigned to you (filtered by statuses above, or all non-closed if blank) and list them as "Imported". Nothing starts until you press Start on each.`],
              ] as const).map(([val, title, desc]) => (
                <button
                  key={title}
                  type="button"
                  onClick={() => setForm((prev) => ({ ...prev, import_open_tasks: val }))}
                  className={`text-left rounded-xl border-2 p-3 ${
                    form.import_open_tasks === val ? 'border-violet-400 bg-violet-50' : 'border-gray-200 hover:bg-gray-50'
                  }`}
                >
                  <div className="text-sm font-semibold">{title}</div>
                  <p className="mt-1 text-xs text-gray-500 leading-relaxed">{desc}</p>
                </button>
              ))}
            </div>
            {form.import_open_tasks && (
              <p className="text-xs text-gray-500">
                Requires Zoho to be connected (Settings). Uses the portal / project above, or your account defaults when blank.
              </p>
            )}
          </div>
        </section>

        {/* Playwright Testing */}
        <section className="rounded-xl border bg-white p-5 space-y-4">
          <h2 className="font-semibold">Playwright Testing</h2>
          <p className="text-xs text-gray-500">
            AutoDev will auto-generate Playwright end-to-end tests in a separate temp directory and run them against your server.
            Leave blank to skip test generation.
          </p>

          {dirMode === 'workspace' ? (
            <>
              <GuidanceNote title="Multi-service starts (workspace only)">
                <p>
                  Detect start/dev tasks from <code>.vscode/tasks.json</code>, then set each service port.
                  Ports are used as configured (not remapped) so services can call each other on localhost.
                </p>
              </GuidanceNote>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={handleDetectServices}
                  disabled={!form.workspace_file.trim() || svcDetecting}
                  className="rounded-lg border px-4 py-2 text-sm hover:bg-gray-50 disabled:opacity-50"
                >
                  {svcDetecting ? 'Detecting…' : 'Detect from VS Code tasks'}
                </button>
                <button
                  type="button"
                  onClick={() => setWorkspaceServices((prev) => [...prev, { name: '', repo: '', command: '', port: null, cwd: '' }])}
                  className="rounded-lg border px-4 py-2 text-sm hover:bg-gray-50"
                >
                  Add service
                </button>
              </div>
              {svcError && <p className="text-sm text-amber-700">{svcError}</p>}
              {workspaceServices.length > 0 && (
                <div className="space-y-3">
                  {workspaceServices.map((svc, i) => (
                    <div key={i} className="rounded-lg border bg-gray-50 p-3 space-y-2">
                      <div className="flex gap-2">
                        <input
                          className="flex-1 rounded border px-2 py-1.5 text-sm"
                          placeholder="Name"
                          value={svc.name}
                          onChange={(e) => updateService(i, { name: e.target.value })}
                        />
                        <input
                          className="w-28 rounded border px-2 py-1.5 text-sm font-mono"
                          placeholder="Port"
                          type="number"
                          value={svc.port ?? ''}
                          onChange={(e) => updateService(i, { port: e.target.value ? Number(e.target.value) : null })}
                        />
                        <button
                          type="button"
                          onClick={() => setWorkspaceServices((prev) => prev.filter((_, j) => j !== i))}
                          className="text-red-400 hover:text-red-600 px-2 text-sm"
                        >
                          Remove
                        </button>
                      </div>
                      <input
                        className="w-full rounded border px-2 py-1.5 text-sm font-mono"
                        placeholder="npm run dev"
                        value={svc.command}
                        onChange={(e) => updateService(i, { command: e.target.value })}
                      />
                      <div className="flex gap-2">
                        <input
                          className="w-40 rounded border px-2 py-1.5 text-xs font-mono"
                          placeholder="repo"
                          value={svc.repo || ''}
                          onChange={(e) => updateService(i, { repo: e.target.value })}
                        />
                        <input
                          className="flex-1 rounded border px-2 py-1.5 text-xs font-mono"
                          placeholder="cwd (optional)"
                          value={svc.cwd || ''}
                          onChange={(e) => updateService(i, { cwd: e.target.value })}
                        />
                      </div>
                    </div>
                  ))}
                </div>
              )}
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Primary app port (Playwright)</label>
                <input
                  className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
                  type="number"
                  value={form.server_port}
                  onChange={(e) => set('server_port', e.target.value)}
                  placeholder="3000"
                />
                <p className="mt-1 text-xs text-gray-400">
                  URL Playwright opens (usually your frontend). Defaults to the first service port if blank.
                  With no services listed, AutoDev tests the app you already run on this port and never starts or stops it.
                </p>
              </div>
            </>
          ) : (
            <>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Server Start Command</label>
                <input
                  className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
                  value={form.server_start_command}
                  onChange={(e) => set('server_start_command', e.target.value)}
                  placeholder="python manage.py runserver"
                />
                <p className="mt-1 text-xs text-gray-400">
                  Command to start your app's server before running tests. The port below is appended automatically — don't include it here.
                </p>
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">Server Port</label>
                <input
                  className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
                  type="number"
                  value={form.server_port}
                  onChange={(e) => set('server_port', e.target.value)}
                  placeholder="8001"
                />
                <p className="mt-1 text-xs text-gray-400">
                  Port your server listens on. Playwright will wait for it before running tests.
                  Leave Server Start Command empty to test the app you already run on exactly this port (AutoDev never starts or stops it).
                </p>
              </div>
            </>
          )}
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">Test instructions</label>
            <textarea
              className="w-full rounded-lg border px-3 py-2 text-sm font-mono"
              rows={7}
              value={form.test_instructions}
              onChange={(e) => set('test_instructions', e.target.value)}
              placeholder={[
                'Test shop: my-test-shop.myshopify.com (local DB, safe to change)',
                'Navigation: Shops → <shop> → Products; product sync is under Products → Sync',
                'Login: use the saved browser login (🔑 on the pipeline page) — Google sign-in only',
                'Never touch live shops or real Merchant Center accounts',
                'Celery/cron/GCP-quota checks cannot be verified in the browser → manual scenarios',
              ].join('\n')}
            />
            <p className="mt-1 text-xs text-gray-400">
              Given to the planner (to write concrete test scenarios) and to every Playwright run: test accounts, test
              data, where things are in the UI, what must not be touched. This text is sent to Claude on every run —
              don't put passwords here; use the saved browser login on the pipeline page instead.
            </p>
          </div>
        </section>

        {/* PR Checklist */}
        <section className="rounded-xl border bg-white p-5 space-y-4">
          <h2 className="font-semibold">PR Checklist Items</h2>
          <div className="space-y-2">
            {form.pr_checklist.map((item, i) => (
              <div key={i} className="flex gap-2">
                <input
                  className="flex-1 rounded-lg border px-3 py-1.5 text-sm"
                  value={item}
                  onChange={(e) => {
                    const list = [...form.pr_checklist]
                    list[i] = e.target.value
                    setForm((p) => ({ ...p, pr_checklist: list }))
                  }}
                />
                <button
                  onClick={() => setForm((p) => ({ ...p, pr_checklist: p.pr_checklist.filter((_, j) => j !== i) }))}
                  className="text-red-400 hover:text-red-600 px-2"
                >
                  ✕
                </button>
              </div>
            ))}
            <div className="flex gap-2">
              <input
                className="flex-1 rounded-lg border px-3 py-1.5 text-sm"
                value={newChecklistItem}
                onChange={(e) => setNewChecklistItem(e.target.value)}
                placeholder="Add checklist item..."
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && newChecklistItem.trim()) {
                    setForm((p) => ({ ...p, pr_checklist: [...p.pr_checklist, newChecklistItem.trim()] }))
                    setNewChecklistItem('')
                  }
                }}
              />
              <button
                onClick={() => {
                  if (newChecklistItem.trim()) {
                    setForm((p) => ({ ...p, pr_checklist: [...p.pr_checklist, newChecklistItem.trim()] }))
                    setNewChecklistItem('')
                  }
                }}
                className="rounded-lg bg-gray-100 px-3 py-1.5 text-sm hover:bg-gray-200"
              >
                Add
              </button>
            </div>
          </div>
        </section>

        <div className="flex gap-3">
          <button
            onClick={() => navigate('/projects')}
            className="flex-1 rounded-lg border px-4 py-2 text-sm hover:bg-gray-50"
          >
            Cancel
          </button>
          <button
            onClick={handleSubmit}
            disabled={!form.name || loading}
            className="flex-1 rounded-lg bg-blue-600 px-4 py-2 text-sm text-white hover:bg-blue-700 disabled:opacity-50"
          >
            {loading ? 'Saving...' : isEdit ? 'Save Changes' : 'Create Project'}
          </button>
        </div>

        {/* Claude Optimization card — only shown when editing an existing project */}
        {isEdit && id && (
          <section className="rounded-xl border border-purple-200 bg-purple-50/40 p-5">
            <div className="flex items-start justify-between gap-4">
              <div>
                <h2 className="font-semibold text-purple-900">Claude Optimization</h2>
                <p className="text-sm text-purple-700 mt-1">
                  Generate <code className="text-xs bg-purple-100 px-1 rounded">CLAUDE.md</code> and slash commands to help
                  Claude work faster and more accurately in this project.
                  This is a one-time optional setup per repo directory.
                </p>
              </div>
              <Link
                to={`/projects/${id}/claude-setup`}
                className="shrink-0 inline-flex items-center gap-1.5 rounded-lg bg-purple-600 px-4 py-2 text-sm text-white hover:bg-purple-700"
              >
                Open Claude Setup →
              </Link>
            </div>
          </section>
        )}
      </div>
    </div>
  )
}
