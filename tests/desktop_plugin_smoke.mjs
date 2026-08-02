import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import vm from 'node:vm'

const source = await fs.readFile(new URL('../desktop/plugin.js', import.meta.url), 'utf8')
const context = vm.createContext({ console, setTimeout, clearTimeout })
const module = new vm.SourceTextModule(source, { context, identifier: 'plugin.js' })
const status = JSON.parse(process.env.ULTRACODE_STATUS_FIXTURE || JSON.stringify({
  workflow_id: 't_smoke', name: 'smoke', status: 'RUNNING',
  progress: { done: 0, total: 1 }, elapsed_seconds: 1,
  usage: { observed_tokens: 0, estimated_tokens: 0 }, nodes: { inspect: 'running' }
}))
const events = [{ id: 1, kind: 'uc_created', payload: {}, created_at: 1, run_id: null }]
const restCalls = []
const queryPromises = []
const mutationOptions = []

const sdkNames = ['Badge', 'Button', 'Codicon', 'EmptyState', 'ErrorState', 'ScrollArea', 'StatusDot', 'cn', 'haptic', 'host', 'useMutation', 'useQuery', 'useQueryClient']
const synthetic = (names, values = {}) => new vm.SyntheticModule(names, function () {
  for (const name of names) this.setExport(name, values[name])
}, { context })

await module.link(specifier => {
  if (specifier === '@hermes/plugin-sdk') return synthetic(sdkNames, {
    cn: (...parts) => parts.filter(Boolean).join(' '),
    haptic: () => {},
    host: { notify: () => {} },
    useMutation: options => {
      mutationOptions.push(options)
      return { isPending: false, mutate: () => options.mutationFn() }
    },
    useQuery: options => {
      if (options.queryFn) queryPromises.push(options.queryFn())
      return { data: options.queryKey.at(-1) === 'events' ? events : status }
    },
    useQueryClient: () => ({ invalidateQueries: () => {} })
  })
  if (specifier === 'react') return synthetic(['useEffect', 'useRef', 'useState'], {})
  if (specifier === 'react/jsx-runtime') return synthetic(['jsx', 'jsxs'], {
    jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props })
  })
  throw new Error(`unexpected import: ${specifier}`)
})
await module.evaluate()
const plugin = module.namespace.default
const registrations = []
plugin.register({
  rest: (path, options) => {
    restCalls.push({ path, options })
    return Promise.resolve(path.endsWith('/events?limit=100') ? events : status)
  },
  register: value => registrations.push(value)
})
assert.equal(plugin.id, 'gpt56-ultracode-runtime')
assert.equal(plugin.defaultEnabled, false)
assert.deepEqual(registrations.map(item => item.id), ['runs', 'status'])
assert.ok(module.namespace.Detail({ workflowId: status.workflow_id }))
await Promise.all(queryPromises)
assert.deepEqual(restCalls.slice(0, 2).map(call => call.path), [
  `/workflows/${status.workflow_id}`,
  `/workflows/${status.workflow_id}/events?limit=100`
])
const control = module.namespace.Control({ workflowId: status.workflow_id, action: 'stop' })
await control.props.onClick()
assert.equal(mutationOptions.length, 1)
assert.equal(restCalls.at(-1).path, `/workflows/${status.workflow_id}/control`)
assert.equal(restCalls.at(-1).options.method, 'POST')
assert.equal(restCalls.at(-1).options.body.action, 'stop')
console.log('desktop plugin smoke ok')
