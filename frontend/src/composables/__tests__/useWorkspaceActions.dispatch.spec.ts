import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const { channelApi, agentApi, interactionApi, taskApi, messageApi, confirmDialog } = vi.hoisted(() => ({
  channelApi: {
    list: vi.fn(),
    listMessages: vi.fn(),
    getContext: vi.fn(),
    getOrCreateDm: vi.fn(),
    postMessage: vi.fn(),
  },
  agentApi: { list: vi.fn() },
  interactionApi: { list: vi.fn() },
  taskApi: { list: vi.fn(), listMuseNative: vi.fn(), update: vi.fn() },
  messageApi: { choose: vi.fn(), remove: vi.fn() },
  confirmDialog: vi.fn(),
}))

vi.mock('@/api/channels', () => ({ channelApi }))
vi.mock('@/api/agents', () => ({ agentApi }))
vi.mock('@/api/interactions', () => ({ interactionApi }))
vi.mock('@/api/tasks', () => ({ taskApi }))
vi.mock('@/api/messages', () => ({ messageApi }))
vi.mock('@/composables/useConfirm', () => ({ confirmDialog }))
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

import { useWorkspaceStore } from '@/stores/workspace'
import { classifySendReceipt, useWorkspaceActions } from '@/composables/useWorkspaceActions'
import type { MessageCreatedOut } from '@/types/muse'

function receipt(overrides: Partial<MessageCreatedOut> = {}): MessageCreatedOut {
  return {
    id: 10,
    channel_id: 1,
    thread_id: null,
    sender_type: 'human',
    sender_id: 1,
    sender_name: 'admin',
    msg_type: 'chat',
    content: 'hello',
    mentions: [],
    task_id: null,
    hop_count: 0,
    created_at: '2026-12-30T00:00:00Z',
    triggered_agent_ids: [],
    routing_strategy: 'router',
    hop_limit_reached: false,
    ...overrides,
  }
}

describe('dispatch send receipt', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    channelApi.listMessages.mockResolvedValue({ items: [], has_more: false })
    taskApi.list.mockResolvedValue({ items: [] })
  })

  it('classifies delivered, design non-trigger and no-executor states', () => {
    expect(classifySendReceipt(receipt({ triggered_agent_ids: [7] }))).toBe('delivered')
    expect(classifySendReceipt(receipt({ routing_strategy: 'muted' }))).toBe('saved_design')
    expect(classifySendReceipt(receipt({ routing_strategy: 'hop_limit', hop_limit_reached: true }))).toBe('saved_design')
    expect(classifySendReceipt(receipt())).toBe('saved_no_executor')
  })

  it('shows delivered, design-saved and action-hint toasts from a real send', async () => {
    const store = useWorkspaceStore()
    store.activeChannelId = 1
    const actions = useWorkspaceActions()

    channelApi.postMessage.mockResolvedValueOnce(receipt({ triggered_agent_ids: [3] }))
    await actions.onSendMessage({ content: 'a', mode: 'chat', attachmentIds: [] })
    expect(store.toasts[store.toasts.length - 1]?.tone).toBe('success')

    channelApi.postMessage.mockResolvedValueOnce(receipt({ routing_strategy: 'muted' }))
    await actions.onSendMessage({ content: 'b', mode: 'chat', attachmentIds: [] })
    expect(store.toasts[store.toasts.length - 1]?.tone).toBe('info')
    expect(store.toasts[store.toasts.length - 1]?.action).toBeUndefined()

    channelApi.postMessage.mockResolvedValueOnce(receipt())
    await actions.onSendMessage({ content: 'c', mode: 'chat', attachmentIds: [] })
    expect(store.toasts[store.toasts.length - 1]?.tone).toBe('info')
    expect(store.toasts[store.toasts.length - 1]?.action?.kind).toBe('open-agent-setup')
  })

  it('keeps messages saved and shows an error toast on request failure', async () => {
    const store = useWorkspaceStore()
    store.activeChannelId = 1
    const actions = useWorkspaceActions()
    channelApi.postMessage.mockRejectedValueOnce(new Error('network down'))
    const onFail = vi.fn()
    await actions.onSendMessage({ content: 'x', mode: 'chat', attachmentIds: [], onFail })
    expect(onFail).toHaveBeenCalled()
    expect(store.toasts[store.toasts.length - 1]?.tone).toBe('error')
  })
})
