import { useState, useEffect, useCallback, useRef } from 'react'
import { useNavigate, useParams, Link } from 'react-router-dom'
import { projectApi, claudeSetupApi, ClaudeFile, Project } from '../services/api'

// ---- Types ----

interface RepoSection {
  dir: string
  tech: string
  label: string
}

// ---- Helpers ----

function fileKey(dir: string, path: string) {
  return `${dir}::${path}`
}

// ---- Sub-components ----

function Toast({ message, type, onClose }: { message: string; type: 'success' | 'error'; onClose: () => void }) {
  useEffect(() => {
    const t = setTimeout(onClose, 4000)
    return () => clearTimeout(t)
  }, [onClose])

  return (
    <div className={`fixed bottom-6 right-6 z-50 flex items-start gap-3 rounded-xl shadow-lg px-4 py-3 text-sm max-w-sm
      ${type === 'success' ? 'bg-green-50 border border-green-200 text-green-800' : 'bg-red-50 border border-red-200 text-red-800'}`}>
      <span className={`mt-0.5 shrink-0 h-4 w-4 rounded-full ${type === 'success' ? 'bg-green-500' : 'bg-red-500'}`} />
      <span className="flex-1">{message}</span>
      <button onClick={onClose} className="ml-2 opacity-60 hover:opacity-100">✕</button>
    </div>
  )
}

function FileBadge({ type }: { type: string }) {
  if (type === 'memory') return (
    <span className="text-xs rounded-full px-2 py-0.5 bg-purple-50 text-purple-700 border border-purple-200">memory</span>
  )
  if (type === 'command') return (
    <span className="text-xs rounded-full px-2 py-0.5 bg-blue-50 text-blue-700 border border-blue-200">command</span>
  )
  return (
    <span className="text-xs rounded-full px-2 py-0.5 bg-gray-50 text-gray-600 border border-gray-200">{type}</span>
  )
}

function FileRow({
  file,
  dir,
  tech,
  expanded,
  editing,
  editContent,
  refineInput,
  selected,
  refining,
  onToggleExpand,
  onStartEdit,
  onCancelEdit,
  onSaveEdit,
  onEditContentChange,
  onRefineInputChange,
  onRefine,
  onDelete,
  onToggleSelect,
}: {
  file: ClaudeFile
  dir: string
  tech: string
  expanded: boolean
  editing: boolean
  editContent: string
  refineInput: string
  selected: boolean
  refining: boolean
  onToggleExpand: () => void
  onStartEdit: () => void
  onCancelEdit: () => void
  onSaveEdit: () => void
  onEditContentChange: (v: string) => void
  onRefineInputChange: (v: string) => void
  onRefine: () => void
  onDelete: () => void
  onToggleSelect: () => void
}) {
  return (
    <div className={`border rounded-lg transition-colors ${selected ? 'border-blue-300 bg-blue-50/30' : 'border-gray-200 bg-white'}`}>
      {/* Header row */}
      <div className="flex items-center gap-2 px-3 py-2.5">
        <input
          type="checkbox"
          checked={selected}
          onChange={onToggleSelect}
          className="rounded border-gray-300 text-blue-600 shrink-0"
        />
        <button onClick={onToggleExpand} className="flex-1 flex items-center gap-2 text-left min-w-0">
          <span className={`text-gray-400 shrink-0 transition-transform ${expanded ? 'rotate-90' : ''}`}>▶</span>
          <span className="text-sm font-mono font-medium text-gray-800 truncate">{file.path}</span>
          <FileBadge type={file.type} />
        </button>
        <span className="text-xs text-gray-400 hidden sm:block shrink-0">{file.description}</span>
        <div className="flex items-center gap-1 shrink-0">
          <button
            onClick={onStartEdit}
            className="text-xs px-2 py-1 rounded border border-gray-200 hover:bg-gray-50 text-gray-600"
          >
            Edit
          </button>
          <button
            onClick={onDelete}
            className="text-xs px-2 py-1 rounded border border-red-200 hover:bg-red-50 text-red-600"
          >
            Delete
          </button>
        </div>
      </div>

      {/* Expanded content */}
      {expanded && (
        <div className="border-t border-gray-100 px-3 pb-3 pt-2 space-y-3">
          {editing ? (
            <>
              <textarea
                className="w-full font-mono text-xs rounded-lg border border-gray-300 p-2 resize-y min-h-[200px] focus:outline-none focus:ring-2 focus:ring-blue-300"
                value={editContent}
                onChange={(e) => onEditContentChange(e.target.value)}
              />
              <div className="flex gap-2">
                <button
                  onClick={onSaveEdit}
                  className="rounded-lg bg-blue-600 px-3 py-1.5 text-xs text-white hover:bg-blue-700"
                >
                  Save
                </button>
                <button
                  onClick={onCancelEdit}
                  className="rounded-lg border px-3 py-1.5 text-xs hover:bg-gray-50"
                >
                  Cancel
                </button>
              </div>
            </>
          ) : (
            <pre className="text-xs font-mono bg-gray-50 rounded-lg p-3 overflow-auto max-h-64 whitespace-pre-wrap text-gray-700">
              {file.content || <span className="text-gray-400 italic">empty file</span>}
            </pre>
          )}

          {/* Refine row */}
          <div className="flex gap-2 items-center">
            <input
              className="flex-1 rounded-lg border border-gray-300 px-2.5 py-1.5 text-xs placeholder-gray-400 focus:outline-none focus:ring-2 focus:ring-blue-300"
              placeholder="Ask Claude to refine this file… e.g. 'Add a section about database migrations'"
              value={refineInput}
              onChange={(e) => onRefineInputChange(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter' && refineInput.trim()) onRefine() }}
            />
            <button
              onClick={onRefine}
              disabled={refining || !refineInput.trim()}
              className="rounded-lg bg-purple-600 px-3 py-1.5 text-xs text-white hover:bg-purple-700 disabled:opacity-50 shrink-0"
            >
              {refining ? 'Refining…' : 'Refine'}
            </button>
          </div>
        </div>
      )}
    </div>
  )
}

// ---- Main Component ----

export default function ClaudeSetup() {
  const { id } = useParams<{ id: string }>()
  const navigate = useNavigate()

  const [project, setProject] = useState<Project | null>(null)
  const [sections, setSections] = useState<RepoSection[]>([])
  const [loadingProject, setLoadingProject] = useState(true)

  // Per-dir state
  const [files, setFiles] = useState<Record<string, ClaudeFile[]>>({})
  const [generating, setGenerating] = useState<Record<string, boolean>>({})
  const [pushing, setPushing] = useState<Record<string, boolean>>({})
  const [loadingFiles, setLoadingFiles] = useState<Record<string, boolean>>({})

  // Per-file state (keyed by fileKey(dir, path))
  const [expanded, setExpanded] = useState<Set<string>>(new Set())
  const [editing, setEditing] = useState<Set<string>>(new Set())
  const [editContent, setEditContent] = useState<Record<string, string>>({})
  const [refineInput, setRefineInput] = useState<Record<string, string>>({})
  const [refining, setRefining] = useState<Set<string>>(new Set())

  // Per-dir selection
  const [selected, setSelected] = useState<Record<string, Set<string>>>({})

  // Toast
  const [toast, setToast] = useState<{ message: string; type: 'success' | 'error' } | null>(null)
  // Last created PR URL
  const [prUrl, setPrUrl] = useState<string | null>(null)

  // Polling intervals — keyed by dir
  const pollIntervals = useRef<Record<string, ReturnType<typeof setInterval>>>({})
  // Store sections in a ref so poll callbacks can access them without stale closures
  const sectionsRef = useRef<RepoSection[]>([])

  const showToast = useCallback((message: string, type: 'success' | 'error' = 'success') => {
    setToast({ message, type })
  }, [])

  const stopPolling = useCallback((dir: string) => {
    if (pollIntervals.current[dir]) {
      clearInterval(pollIntervals.current[dir])
      delete pollIntervals.current[dir]
    }
  }, [])

  const startPolling = useCallback((dir: string) => {
    if (pollIntervals.current[dir]) return  // already polling

    const interval = setInterval(async () => {
      if (!id) return
      try {
        const resp = await claudeSetupApi.getStatus(id, dir)
        const { status, error, files: polledFiles } = resp.data

        // Always update files from disk so new ones appear as Claude writes them
        setFiles((prev) => ({ ...prev, [dir]: polledFiles }))

        if (status === 'done') {
          stopPolling(dir)
          setGenerating((prev) => ({ ...prev, [dir]: false }))
          const sec = sectionsRef.current.find((s) => s.dir === dir)
          showToast(`Generated ${polledFiles.length} file(s)${sec ? ` for ${sec.label}` : ''}`)
        } else if (status === 'error') {
          stopPolling(dir)
          setGenerating((prev) => ({ ...prev, [dir]: false }))
          showToast(error || 'Generation failed', 'error')
        }
        // status === 'generating' — keep polling
      } catch {
        // network blip — keep polling
      }
    }, 2000)

    pollIntervals.current[dir] = interval
  }, [id, showToast, stopPolling])

  // Load project
  useEffect(() => {
    if (!id) return
    projectApi.get(id)
      .then((resp) => {
        const p = resp.data
        setProject(p)
        const secs: RepoSection[] = []
        if (p.monolithic_dir) {
          secs.push({
            dir: p.monolithic_dir,
            tech: [p.backend_tech, p.frontend_tech].filter(Boolean).join(' + '),
            label: 'Monolithic',
          })
        } else {
          if (p.backend_dir) {
            secs.push({ dir: p.backend_dir, tech: p.backend_tech || 'backend', label: 'Backend' })
          }
          if (p.frontend_dir) {
            secs.push({ dir: p.frontend_dir, tech: p.frontend_tech || 'frontend', label: 'Frontend' })
          }
        }
        setSections(secs)
        sectionsRef.current = secs
        setLoadingProject(false)
      })
      .catch(() => {
        showToast('Failed to load project', 'error')
        setLoadingProject(false)
      })
  }, [id, showToast])

  // On sections load: check status for each dir and resume polling if still generating
  useEffect(() => {
    if (!id || sections.length === 0) return

    sections.forEach((sec) => {
      setLoadingFiles((prev) => ({ ...prev, [sec.dir]: true }))
      claudeSetupApi.getStatus(id, sec.dir)
        .then((resp) => {
          const { status, files: polledFiles } = resp.data
          setFiles((prev) => ({ ...prev, [sec.dir]: polledFiles }))
          setSelected((prev) => ({ ...prev, [sec.dir]: new Set() }))

          if (status === 'generating') {
            // Generation was started before this page load — resume spinner + polling
            setGenerating((prev) => ({ ...prev, [sec.dir]: true }))
            startPolling(sec.dir)
          }
        })
        .catch(() => {
          setFiles((prev) => ({ ...prev, [sec.dir]: [] }))
        })
        .finally(() => {
          setLoadingFiles((prev) => ({ ...prev, [sec.dir]: false }))
        })
    })

    // Cleanup intervals on unmount
    return () => {
      // eslint-disable-next-line react-hooks/exhaustive-deps
      Object.keys(pollIntervals.current).forEach((dir) => {
        clearInterval(pollIntervals.current[dir])
      })
      pollIntervals.current = {}
    }
  }, [sections, id, startPolling])

  const refreshFiles = (dir: string) => {
    setLoadingFiles((prev) => ({ ...prev, [dir]: true }))
    claudeSetupApi.listFiles(id!, dir)
      .then((resp) => setFiles((prev) => ({ ...prev, [dir]: resp.data })))
      .catch(() => {})
      .finally(() => setLoadingFiles((prev) => ({ ...prev, [dir]: false })))
  }

  const handleGenerate = async (sec: RepoSection) => {
    setGenerating((prev) => ({ ...prev, [sec.dir]: true }))
    try {
      await claudeSetupApi.generate(id!, sec.dir, sec.tech)
      // Generation started on backend — begin polling
      startPolling(sec.dir)
    } catch (e: any) {
      showToast(e.response?.data?.detail || 'Generation failed', 'error')
      setGenerating((prev) => ({ ...prev, [sec.dir]: false }))
    }
  }

  const handleSaveEdit = async (dir: string, file: ClaudeFile) => {
    const key = fileKey(dir, file.path)
    const content = editContent[key] ?? file.content
    try {
      await claudeSetupApi.updateFile(id!, dir, file.path, content)
      setFiles((prev) => ({
        ...prev,
        [dir]: (prev[dir] || []).map((f) =>
          f.path === file.path ? { ...f, content } : f
        ),
      }))
      setEditing((prev) => { const s = new Set(prev); s.delete(key); return s })
      showToast('File saved')
    } catch {
      showToast('Failed to save file', 'error')
    }
  }

  const handleDelete = async (dir: string, file: ClaudeFile) => {
    if (!confirm(`Delete ${file.path}?`)) return
    try {
      await claudeSetupApi.deleteFile(id!, dir, file.path)
      setFiles((prev) => ({
        ...prev,
        [dir]: (prev[dir] || []).filter((f) => f.path !== file.path),
      }))
      const key = fileKey(dir, file.path)
      setExpanded((prev) => { const s = new Set(prev); s.delete(key); return s })
      setEditing((prev) => { const s = new Set(prev); s.delete(key); return s })
      setSelected((prev) => {
        const s = new Set(prev[dir] || [])
        s.delete(file.path)
        return { ...prev, [dir]: s }
      })
      showToast('File deleted')
    } catch {
      showToast('Failed to delete file', 'error')
    }
  }

  const handleRefine = async (dir: string, file: ClaudeFile, tech: string) => {
    const key = fileKey(dir, file.path)
    const instructions = refineInput[key]?.trim()
    if (!instructions) return

    setRefining((prev) => new Set(prev).add(key))
    try {
      const resp = await claudeSetupApi.refineFile(id!, dir, file.path, file.content, instructions, tech)
      setFiles((prev) => ({
        ...prev,
        [dir]: (prev[dir] || []).map((f) =>
          f.path === file.path ? resp.data : f
        ),
      }))
      setRefineInput((prev) => ({ ...prev, [key]: '' }))
      showToast('File refined by Claude')
    } catch {
      showToast('Refinement failed', 'error')
    } finally {
      setRefining((prev) => { const s = new Set(prev); s.delete(key); return s })
    }
  }

  const handlePush = async (dir: string) => {
    const sel = selected[dir]
    if (!sel || sel.size === 0) {
      showToast('Select files to push first', 'error')
      return
    }
    setPushing((prev) => ({ ...prev, [dir]: true }))
    try {
      const resp = await claudeSetupApi.push(id!, dir, Array.from(sel))
      const { message, pr_url } = resp.data
      if (pr_url) {
        // Show PR link — user can click to open it
        setPrUrl(pr_url)
      }
      showToast(message)
    } catch (e: any) {
      showToast(e.response?.data?.detail || 'Push failed', 'error')
    } finally {
      setPushing((prev) => ({ ...prev, [dir]: false }))
    }
  }

  const toggleExpanded = (key: string) => {
    setExpanded((prev) => {
      const s = new Set(prev)
      s.has(key) ? s.delete(key) : s.add(key)
      return s
    })
  }

  const startEdit = (key: string, content: string) => {
    setEditContent((prev) => ({ ...prev, [key]: content }))
    setEditing((prev) => new Set(prev).add(key))
    setExpanded((prev) => new Set(prev).add(key))
  }

  const cancelEdit = (key: string) => {
    setEditing((prev) => { const s = new Set(prev); s.delete(key); return s })
  }

  const toggleSelect = (dir: string, path: string) => {
    setSelected((prev) => {
      const s = new Set(prev[dir] || [])
      s.has(path) ? s.delete(path) : s.add(path)
      return { ...prev, [dir]: s }
    })
  }

  const toggleSelectAll = (dir: string) => {
    const dirFiles = files[dir] || []
    const sel = selected[dir] || new Set()
    if (sel.size === dirFiles.length) {
      setSelected((prev) => ({ ...prev, [dir]: new Set() }))
    } else {
      setSelected((prev) => ({ ...prev, [dir]: new Set(dirFiles.map((f) => f.path)) }))
    }
  }

  if (loadingProject) {
    return (
      <div className="flex items-center justify-center py-20 text-gray-400">
        Loading project…
      </div>
    )
  }

  if (!project) {
    return (
      <div className="py-10 text-center text-gray-500">Project not found.</div>
    )
  }

  if (sections.length === 0) {
    return (
      <div className="max-w-2xl">
        <div className="mb-6 flex items-center gap-3">
          <Link to={`/projects/${id}/edit`} className="text-gray-400 hover:text-gray-600 text-sm">← Back to Edit Project</Link>
        </div>
        <div className="rounded-xl border bg-amber-50 border-amber-200 p-6 text-center">
          <p className="text-amber-800 font-medium mb-1">No repo directories configured</p>
          <p className="text-sm text-amber-700">
            Set at least one of: Monolithic Directory, Backend Directory, or Frontend Directory in the project settings.
          </p>
          <Link
            to={`/projects/${id}/edit`}
            className="mt-4 inline-block rounded-lg bg-amber-600 px-4 py-2 text-sm text-white hover:bg-amber-700"
          >
            Go to Project Settings
          </Link>
        </div>
      </div>
    )
  }

  return (
    <div className="max-w-3xl space-y-6">
      {/* Header */}
      <div className="flex items-start justify-between gap-4">
        <div>
          <Link to={`/projects/${id}/edit`} className="text-sm text-gray-400 hover:text-gray-600">← Back to Edit Project</Link>
          <h1 className="text-2xl font-bold mt-1">Claude Optimization Setup</h1>
          <p className="text-sm text-gray-500 mt-0.5">
            Project: <strong>{project.name}</strong> · optional, one-time
          </p>
        </div>
      </div>

      {/* Info banner */}
      <div className="rounded-xl border border-blue-200 bg-blue-50 px-4 py-3 text-sm text-blue-800">
        <strong>What this does:</strong> Generates <code className="text-xs bg-blue-100 px-1 rounded">CLAUDE.md</code> and{' '}
        <code className="text-xs bg-blue-100 px-1 rounded">.claude/commands/</code> in each repo directory.
        Claude reads these files on every task, reducing token waste from re-discovering the codebase.
      </div>

      {/* PR created banner */}
      {prUrl && (
        <div className="rounded-xl border border-green-200 bg-green-50 px-4 py-3 flex items-center justify-between gap-3">
          <div className="text-sm text-green-800">
            <strong>PR created!</strong> Review and merge when ready.
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <a
              href={prUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="rounded-lg bg-green-600 px-3 py-1.5 text-xs text-white hover:bg-green-700"
            >
              Open PR →
            </a>
            <button onClick={() => setPrUrl(null)} className="text-green-500 hover:text-green-700 text-lg leading-none">✕</button>
          </div>
        </div>
      )}

      {/* Repo sections */}
      {sections.map((sec) => {
        const dirFiles = files[sec.dir] || []
        const isGenerating = generating[sec.dir] || false
        const isPushing = pushing[sec.dir] || false
        const isLoading = loadingFiles[sec.dir] || false
        const sel = selected[sec.dir] || new Set()
        const allSelected = dirFiles.length > 0 && sel.size === dirFiles.length

        return (
          <div key={sec.dir} className="rounded-xl border border-gray-200 bg-white overflow-hidden">
            {/* Section header */}
            <div className="flex items-center justify-between gap-3 px-4 py-3 bg-gray-50 border-b border-gray-200">
              <div className="min-w-0">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="font-semibold text-gray-800">{sec.label}</span>
                  <span className="text-xs text-gray-400 font-mono truncate max-w-[300px]">{sec.dir}</span>
                  <span className="text-xs bg-gray-100 text-gray-600 border border-gray-200 rounded px-1.5 py-0.5">
                    {sec.tech}
                  </span>
                </div>
              </div>
              <div className="flex items-center gap-2 shrink-0">
                <button
                  onClick={() => refreshFiles(sec.dir)}
                  disabled={isLoading || isGenerating}
                  className="text-xs px-2.5 py-1.5 rounded-lg border border-gray-200 hover:bg-white disabled:opacity-40 text-gray-600"
                  title="Refresh file list"
                >
                  ↻ Refresh
                </button>
                <button
                  onClick={() => handleGenerate(sec)}
                  disabled={isGenerating}
                  className="inline-flex items-center gap-1.5 text-xs px-3 py-1.5 rounded-lg bg-purple-600 text-white hover:bg-purple-700 disabled:opacity-50"
                >
                  {isGenerating ? (
                    <>
                      <span className="inline-block h-3 w-3 rounded-full border-2 border-white border-t-transparent animate-spin" />
                      Generating…
                    </>
                  ) : (
                    <>⚡ Generate Claude Files</>
                  )}
                </button>
              </div>
            </div>

            {/* Body */}
            <div className="p-4 space-y-2">
              {isGenerating && (
                <div className="rounded-lg border border-purple-200 bg-purple-50 px-4 py-3 text-sm text-purple-800 flex items-center gap-2">
                  <span className="inline-block h-4 w-4 rounded-full border-2 border-purple-500 border-t-transparent animate-spin shrink-0" />
                  Claude is analyzing your codebase and writing files — files will appear below as they are created…
                </div>
              )}

              {isLoading && !isGenerating && (
                <div className="text-sm text-gray-400 py-2">Loading files…</div>
              )}

              {!isLoading && !isGenerating && dirFiles.length === 0 && (
                <div className="rounded-lg border border-dashed border-gray-300 px-4 py-6 text-center">
                  <p className="text-sm text-gray-500 mb-1">No Claude config files found in this directory.</p>
                  <p className="text-xs text-gray-400">Click "Generate Claude Files" to create them automatically.</p>
                </div>
              )}

              {dirFiles.length > 0 && (
                <>
                  {/* Select all */}
                  <div className="flex items-center gap-2 pb-1">
                    <input
                      type="checkbox"
                      checked={allSelected}
                      onChange={() => toggleSelectAll(sec.dir)}
                      className="rounded border-gray-300 text-blue-600"
                    />
                    <span className="text-xs text-gray-500">
                      {sel.size > 0 ? `${sel.size} of ${dirFiles.length} selected` : 'Select all'}
                    </span>
                  </div>

                  {dirFiles.map((file) => {
                    const key = fileKey(sec.dir, file.path)
                    return (
                      <FileRow
                        key={file.path}
                        file={file}
                        dir={sec.dir}
                        tech={sec.tech}
                        expanded={expanded.has(key)}
                        editing={editing.has(key)}
                        editContent={editContent[key] ?? file.content}
                        refineInput={refineInput[key] ?? ''}
                        selected={sel.has(file.path)}
                        refining={refining.has(key)}
                        onToggleExpand={() => toggleExpanded(key)}
                        onStartEdit={() => startEdit(key, file.content)}
                        onCancelEdit={() => cancelEdit(key)}
                        onSaveEdit={() => handleSaveEdit(sec.dir, file)}
                        onEditContentChange={(v) => setEditContent((prev) => ({ ...prev, [key]: v }))}
                        onRefineInputChange={(v) => setRefineInput((prev) => ({ ...prev, [key]: v }))}
                        onRefine={() => handleRefine(sec.dir, file, sec.tech)}
                        onDelete={() => handleDelete(sec.dir, file)}
                        onToggleSelect={() => toggleSelect(sec.dir, file.path)}
                      />
                    )
                  })}
                </>
              )}

              {/* Push + PR button */}
              {dirFiles.length > 0 && (
                <div className="pt-2 flex justify-end">
                  <button
                    onClick={() => handlePush(sec.dir)}
                    disabled={isPushing || sel.size === 0}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-green-600 px-4 py-2 text-sm text-white hover:bg-green-700 disabled:opacity-40"
                  >
                    {isPushing ? (
                      <>
                        <span className="inline-block h-3 w-3 rounded-full border-2 border-white border-t-transparent animate-spin" />
                        Creating PR…
                      </>
                    ) : (
                      <>Push & Create PR ↑</>
                    )}
                  </button>
                </div>
              )}
            </div>
          </div>
        )
      })}

      {/* Toast */}
      {toast && (
        <Toast
          message={toast.message}
          type={toast.type}
          onClose={() => setToast(null)}
        />
      )}
    </div>
  )
}
