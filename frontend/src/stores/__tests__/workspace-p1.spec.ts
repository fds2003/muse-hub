/**
 * P1-3 regression: init/switch must not re-fetch interactions or agents,
 * task+agent WS events must batch into one refresh call.
 */
import { createPinia, setActivePinia } from 'pinia'
import { useWorkspaceStore } from '@/stores/workspace'
import { describe, it, expect, vi, beforeEach } from 'vitest'

const { channelApi, agentApi, interactionApi, taskApi } = vi.hoisted(() => ({
  channelApi: {
    list: vi.fn(),
    listMessages: vi.fn(),
    getContext: vi.fn(),
    getOrCreateDm: vi.fn(),
  },
  agentApi: { list: vi.fn() },
  interactionApi: { list: vi.fn() },
  taskApi: { list: vi.fn(), listMuseNative: vi.fn() },
}))

vi.mock('@/api/channels', () => ({ channelApi }))
vi.mock('@/api/agents', () => ({ agentApi }))
vi.mock('@/api/interactions', () => ({ interactionApi }))
vi.mock('@/api/tasks', () => ({ taskApi }))
vi.mock('@/composables/useConfirm', () => ({ confirmDialog: vi.fn() }))
vi.mock('@/stores/ws', () => ({
  useWsStore: () => ({
    onEvent: vi.fn(() => vi.fn()),
    onReconnect: vi.fn(() => vi.fn()),
    onSubscribed: vi.fn(() => vi.fn()),
    connect: vi.fn(),
    disconnect: vi.fn(),
    subscribe: vi.fn().mockResolvedValue(undefined),
    syncSubscriptions: vi.fn(),
  }),
}))

describe('workspace P1-3 optimisation', () => {
  let store: ReturnType<typeof useWorkspaceStore>

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    channelApi.list.mockResolvedValue({ items: [{ id: 1, slug: 'general', name: 'G' }] })
    channelApi.listMessages.mockResolvedValue({ items: [], has_more: false })
    channelApi.getContext.mockResolvedValue({})
    agentApi.list.mockResolvedValue({ items: [] })
    interactionApi.list.mockResolvedValue({ items: [] })
    taskApi.list.mockResolvedValue({ items: [] })
    taskApi.listMuseNative.mockResolvedValue({ items: [] })
    store = useWorkspaceStore()
  })

  it('selectChannel does not re-fetch interactions, agents or context after refreshAll', async () => {
    await store.refreshAll()
    expect(interactionApi.list).toHaveBeenCalledTimes(1)
    expect(agentApi.list).toHaveBeenCalledTimes(1)
    expect(channelApi.getContext).not.toHaveBeenCalled()

    await store.selectChannel(1)
    expect(interactionApi.list).toHaveBeenCalledTimes(1)
    expect(agentApi.list).toHaveBeenCalledTimes(1)
    expect(channelApi.getContext).not.toHaveBeenCalled()

    channelApi.getContext.mockResolvedValue({ tier1: [] })
    await store.loadContext(1)
    expect(channelApi.getContext).toHaveBeenCalledTimes(1)
  })

  it('resync.required event triggers an authoritative re-sync', async () => {
    await store.refreshAll()
    await store.selectChannel(1)
    vi.clearAllMocks()
    channelApi.listMessages.mockResolvedValue({ items: [], has_more: false })
    store.handleWsEvent({ channel_id: 1, kind: 'resync.required', payload: { reason: 'queue_overflow' } })
    await new Promise((resolve) => setTimeout(resolve, 20))
    expect(channelApi.listMessages).toHaveBeenCalled()
  })

  it('task.updated and agent.run in same batch trigger at most one refresh', async () => {
    await store.refreshAll()
    await store.selectChannel(1)
    vi.clearAllMocks()

    store.handleWsEvent({
      channel_id: 1, kind: 'task.updated', payload: { id: 1 },
    })
    store.handleWsEvent({
      channel_id: 1, kind: 'agent.run', payload: { id: 1 },
    })
    await new Promise((resolve) => setTimeout(resolve, 20))

    const taskCalls = taskApi.list.mock.calls.filter((call) => call[0] === 1).length
    expect(taskCalls).toBeLessThanOrEqual(1)
    expect(agentApi.list.mock.calls.length).toBeLessThanOrEqual(1)
  })
})
