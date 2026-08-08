import {
  Badge,
  Button,
  Codicon,
  EmptyState,
  ErrorState,
  ScrollArea,
  StatusDot,
  cn,
  haptic,
  host,
  useMutation,
  useQuery,
  useQueryClient
} from '@hermes/plugin-sdk'
import { useEffect, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'gpt56-ultracode-runtime'
let rest

const terminal = new Set(['DONE', 'BLOCKED', 'CANCELLED', 'NO_PROGRESS', 'SAFETY_CAP'])
const tone = status => status === 'DONE' ? 'success' : status === 'RUNNING' ? 'info' : status === 'PAUSED' || status === 'STOPPED' ? 'warning' : 'danger'

function useRuns() {
  const previous = useRef(new Map())
  const health = useQuery({
    queryKey: [ID, 'health'],
    queryFn: () => rest('/health'),
    refetchInterval: 2000
  })
  const query = useQuery({
    queryKey: [ID, 'workflows', health.data?.workflow_event_cursor],
    queryFn: () => rest('/workflows?limit=100'),
    enabled: health.data?.workflow_event_cursor !== undefined
  })
  useEffect(() => {
    if (!query.data) return
    for (const run of query.data) {
      const before = previous.current.get(run.workflow_id)
      if (before && before !== run.status && terminal.has(run.status)) {
        host.notify({ kind: run.status === 'DONE' ? 'success' : 'warning', message: `${run.name}: ${run.status}` })
      }
      previous.current.set(run.workflow_id, run.status)
    }
  }, [query.data])
  return health.isError ? health : query
}

function RunList({ runs, selected, onSelect }) {
  if (!runs.length) return jsx(EmptyState, { title: 'No Ultracode runs', description: 'Preview and start a workflow from chat.' })
  return jsx('div', {
    className: 'flex flex-col gap-1',
    children: runs.map(run => jsxs('button', {
      type: 'button',
      onClick: () => onSelect(run.workflow_id),
      className: cn(
        'flex w-full items-center gap-2 rounded-md px-2 py-2 text-left hover:bg-(--chrome-action-hover)',
        selected === run.workflow_id && 'bg-(--chrome-action-hover)'
      ),
      children: [
        jsx(StatusDot, { status: tone(run.status) }),
        jsxs('span', { className: 'min-w-0 flex-1', children: [
          jsx('span', { className: 'block truncate text-xs font-medium', children: run.name }),
          jsx('span', { className: 'block truncate text-[10px] text-(--ui-text-tertiary)', children: run.workflow_id })
        ] }),
        jsx(Badge, { variant: tone(run.status), children: run.status })
      ]
    }, run.workflow_id))
  })
}

function Control({ workflowId, action, disabled, taskId }) {
  const client = useQueryClient()
  const mutation = useMutation({
    mutationFn: () => rest(`/workflows/${workflowId}/control`, { method: 'POST', body: { action, ...(taskId ? { task_id: taskId } : {}) } }),
    onSuccess: () => {
      haptic('success')
      client.invalidateQueries({ queryKey: [ID] })
    },
    onError: error => host.notify({ kind: 'error', message: String(error) })
  })
  return jsx(Button, {
    size: 'xs',
    variant: action === 'cancel' ? 'destructive' : 'secondary',
    disabled: disabled || mutation.isPending,
    onClick: () => mutation.mutate(),
    children: action
  })
}

function Detail({ workflowId }) {
  const query = useQuery({
    queryKey: [ID, 'workflow', workflowId],
    queryFn: () => rest(`/workflows/${workflowId}`),
    enabled: Boolean(workflowId),
    refetchInterval: 2000
  })
  const events = useQuery({
    queryKey: [ID, 'workflow', workflowId, 'events'],
    queryFn: () => rest(`/workflows/${workflowId}/events?limit=100`),
    enabled: Boolean(workflowId),
    refetchInterval: 2000
  })
  if (!workflowId) return jsx(EmptyState, { title: 'Select a run' })
  if (query.isError) return jsx(ErrorState, { title: 'Run unavailable', description: String(query.error) })
  if (!query.data) return jsx('div', { className: 'p-3 text-xs text-(--ui-text-tertiary)', children: 'Loading…' })
  const run = query.data
  const stopped = run.status === 'STOPPED'
  const paused = run.status === 'PAUSED'
  const ended = terminal.has(run.status)
  return jsxs('div', { className: 'flex min-h-0 flex-1 flex-col gap-2', children: [
    jsxs('div', { className: 'flex flex-wrap items-center gap-1', children: [
      jsx(Badge, { variant: tone(run.status), children: run.status }),
      jsx('span', { className: 'text-[10px] text-(--ui-text-tertiary)', children: `${run.progress.done}/${run.progress.total} · ${run.elapsed_seconds}s · ${run.usage.observed_tokens} observed / ${run.usage.estimated_tokens} estimated tokens` }),
      jsx('span', { className: 'flex-1' }),
      jsx(Control, { workflowId, action: 'pause', disabled: ended || paused || stopped }),
      jsx(Control, { workflowId, action: 'stop', disabled: ended || stopped }),
      jsx(Control, { workflowId, action: stopped ? 'restart' : 'resume', disabled: ended || (!paused && !stopped) }),
      jsx(Control, { workflowId, action: 'cancel', disabled: ended })
    ] }),
    jsx(ScrollArea, { className: 'min-h-0 flex-1', children: jsxs('div', { className: 'space-y-3 pr-2', children: [
      jsxs('section', { children: [
        jsx('h3', { className: 'mb-1 text-[10px] font-semibold uppercase tracking-wide text-(--ui-text-tertiary)', children: 'Nodes' }),
        jsx('div', { className: 'space-y-1', children: Object.entries(run.nodes).map(([id, state]) => jsxs('div', {
          className: 'flex items-center gap-2 rounded border border-(--ui-border) px-2 py-1.5 text-xs',
          children: [jsx(StatusDot, { status: tone(state) }), jsx('span', { className: 'flex-1 truncate', children: id }), jsx(Badge, { children: state })]
        }, id)) })
      ] }),
      jsxs('section', { children: [
        jsx('h3', { className: 'mb-1 text-[10px] font-semibold uppercase tracking-wide text-(--ui-text-tertiary)', children: 'Physical agents' }),
        jsx('div', { className: 'space-y-1', children: (run.physical || []).map(agent => jsxs('div', {
          className: 'flex items-center gap-2 rounded border border-(--ui-border) px-2 py-1.5 text-xs',
          children: [
            jsx(StatusDot, { status: tone(agent.status) }),
            jsx('span', { className: 'min-w-0 flex-1 truncate font-mono text-[10px]', children: `${agent.physical_node} · ${agent.task_id}` }),
            jsx(Control, { workflowId, action: 'restart', taskId: agent.task_id, disabled: ended || !['ready', 'running'].includes(agent.status) })
          ]
        }, agent.task_id)) })
      ] }),
      jsxs('section', { children: [
        jsx('h3', { className: 'mb-1 text-[10px] font-semibold uppercase tracking-wide text-(--ui-text-tertiary)', children: 'Event journal' }),
        jsx('div', { className: 'space-y-1 font-mono text-[10px]', children: [...(events.data || [])].reverse().slice(0, 40).map(event => jsxs('div', {
          className: 'rounded bg-(--ui-bg-secondary) px-2 py-1',
          children: [jsx('span', { className: 'text-(--ui-text-tertiary)', children: `#${event.id} ` }), event.kind]
        }, event.id)) })
      ] })
    ] }) })
  ] })
}

function RunPane() {
  const runs = useRuns()
  const [selected, setSelected] = useState(null)
  useEffect(() => {
    if (!selected && runs.data?.length) setSelected(runs.data[0].workflow_id)
  }, [runs.data, selected])
  if (runs.isError) return jsx(ErrorState, { title: 'Ultracode API unavailable', description: String(runs.error) })
  return jsxs('div', { className: 'flex h-full min-h-0 gap-2 p-2 text-sm', children: [
    jsx(ScrollArea, { className: 'w-52 shrink-0 border-r border-(--ui-border) pr-2', children: jsx(RunList, { runs: runs.data || [], selected, onSelect: setSelected }) }),
    jsx(Detail, { workflowId: selected })
  ] })
}

function Chip() {
  const runs = useRuns()
  const active = (runs.data || []).filter(run => !terminal.has(run.status)).length
  return jsxs('span', { className: 'inline-flex h-full items-center gap-1 px-1.5 text-[0.6875rem] text-(--ui-text-tertiary)', children: [
    jsx(Codicon, { name: 'run-all', size: 12 }),
    `ultracode ${active}`
  ] })
}

export { Control, Detail }

export default {
  id: ID,
  name: 'GPT-5.6 Ultracode Runs',
  defaultEnabled: true,
  register(ctx) {
    rest = (path, options) => ctx.rest(path, options)
    ctx.register({
      id: 'runs',
      area: 'panes',
      title: 'Ultracode Runs',
      data: { placement: 'right', width: '520px' },
      render: () => jsx(RunPane, {})
    })
    ctx.register({ id: 'status', area: 'statusBar.right', order: 115, render: () => jsx(Chip, {}) })
  }
}
