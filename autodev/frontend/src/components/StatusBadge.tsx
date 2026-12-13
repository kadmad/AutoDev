const STATUS_STYLES: Record<string, string> = {
  imported: 'bg-violet-100 text-violet-700',
  task_received: 'bg-gray-100 text-gray-700',
  planning: 'bg-yellow-100 text-yellow-700',
  plan_review: 'bg-orange-100 text-orange-700',
  developing: 'bg-blue-100 text-blue-700',
  testing: 'bg-orange-100 text-orange-700',
  creating_mr: 'bg-blue-100 text-blue-700',
  mr_open: 'bg-indigo-100 text-indigo-700',
  pr_open: 'bg-indigo-100 text-indigo-700',
  local_ready: 'bg-teal-100 text-teal-800',
  completed: 'bg-green-100 text-green-700',
  failed: 'bg-red-100 text-red-700',
  running: 'bg-blue-100 text-blue-700',
  pending: 'bg-gray-100 text-gray-500',
  open: 'bg-indigo-100 text-indigo-700',
  merged: 'bg-green-100 text-green-700',
  closed: 'bg-red-100 text-red-700',
}

const STATUS_LABELS: Record<string, string> = {
  imported: 'Imported',
  task_received: 'Task Received',
  plan_review: 'Plan Review',
  creating_mr: 'Creating PR',
  local_ready: 'Local ready',
  pr_open: 'PR Open',
  mr_open: 'PR Open',
}

export default function StatusBadge({ status }: { status: string }) {
  const style = STATUS_STYLES[status] || 'bg-gray-100 text-gray-700'
  const label = STATUS_LABELS[status] ?? status.replace(/_/g, ' ')
  return (
    <span className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-medium ${style}`}>
      {label}
    </span>
  )
}
