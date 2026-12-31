import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const { channelApi, agentApi, interactionApi, taskApi, messageApi, authApi, confirmDialog } = vi.hoisted(() => ({
  channelApi: {
    list: vi.fn(),
    listMessages: vi.fn(),
    getContext: vi.fn(),
    getOrCreateDm: vi.fn(),
    postMessage: vi.fn(),
    clearMessages: vi.fn(),
    remove: vi.fn(),
    setMute: vi.fn(),
    pinContext: vi.fn(),
    deleteContext: vi.fn(),
    retryMessage: vi.fn(),
    stopGenerating: vi.fn(),
  },
  agentApi: { list: vi.fn() },
  interactionApi: { list: vi.fn() },
  taskApi: { list: vi.fn(), listMuseNative: vi.fn(), update: vi.fn(), controlMuseNative: vi.fn() },
  messageApi: { choose: vi.fn(), remove: vi.fn() },
  authApi: { createTicket: vi.fn() },
  confirmDialog: vi.fn(),
}))

vi.mock('@/api/channels', () => ({ channelApi }))
vi.mock('@/api/agents', () => ({ agentApi }))
vi.mock('@/api/interactions', () => ({ interactionApi }))
vi.mock('@/api/tasks', () => ({ taskApi }))
vi.mock('@/api/messages', () => ({ messageApi }))
vi.mock('@/api/auth', () => ({ authApi }))
vi.mock('@/composables/useConfirm', () => ({ confirmDialog }))

import { useWorkspaceStore } from '@/stores/workspace'
import { useWorkspaceActions } from '@/composables/useWorkspaceActions'

class FakeSocket {
  static CONNECTING = 0
  static OPEN = 1
  static CLOSING = 2
  static CLOSED = 3
  static instances: FakeSocket[] = []
  url: string
  readyState = 0
  sent: Array<Record<string, unknown>> = []
  onopen: (() => void) | null = null
  onmessage: ((evt: { data: string }) => void) | null = null
  onclose: ((evt: { code: number }) => void) | null = null
  constructor(url: string) {
    this.url = url
    FakeSocket.instances.push(this)
  }
  send(data: string) {
    this.sent.push(JSON.parse(data) as Record<string, unknown>)
  }
  close() {
    this.readyState = FakeSocket.CLOSED
    this.onclose?.({ code: 1000 })
  }
  open() {
    this.readyState = FakeSocket.OPEN
    this.onopen?.()
  }
  receive(payload: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(payload) })
  }
  event(channelId: number, kind: string, payload: Record<string, unknown>) {
    this.receive({ type: 'event', channel_id: channelId, event: { kind, payload } })
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

async function flushPromises() {
  for (let i = 0; i < 8; i += 1) await Promise.resolve()
}

function msg(id: number, channelId = 1, content = `message-${id}`) {
  return {
    id,
    channel_id: channelId,
    thread_id: null,
    sender_type: 'human',
    sender_id: 1,
    sender_name: 'Alice',
    msg_type: 'chat',
    content,
    mentions: [],
    task_id: null,
    hop_count: 0,
    created_at: '2026-12-30T00:00:00Z',
    meta: {},
  }
}

function range(start: number, end: number, channelId = 1) {
  const items = []
  for (let id = start; id <= end; id += 1) items.push(msg(id, channelId))
  return items
}

function page(items: ReturnType<typeof msg>[], hasMore = false) {
  return { items, has_more: hasMore }
}

function channel(id: number, slug: string) {
  return { id, slug, name: slug, topic: '', channel_type: 'group', is_muted: false, members: [] }
}

async function openRealtime(store: ReturnType<typeof useWorkspaceStore>) {
  store.bindRealtime('token')
  await flushPromises()
  const socket = FakeSocket.instances[FakeSocket.instances.length - 1]
  socket.open()
  return socket
}

function ackSubscribe(socket: FakeSocket, channelId: number, connId = 'conn-1') {
  const frame = [...socket.sent].reverse().find((item) => item.type === 'subscribe' && item.channel_id === channelId)
  expect(frame).toBeTruthy()
  socket.receive({
    type: 'ack',
    action: 'subscribe',
    channel_id: channelId,
    conn_id: connId,
    req_id: frame!.req_id,
  })
}

function errorWithStatus(message: string, status: number) {
  return Object.assign(new Error(message), { status })
}

describe('workspace store 重连、补拉与隔离', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    FakeSocket.instances = []
    vi.stubGlobal('WebSocket', FakeSocket)
    taskApi.list.mockResolvedValue({ items: [] })
    taskApi.listMuseNative.mockResolvedValue({ items: [] })
    channelApi.getContext.mockResolvedValue(null)
    interactionApi.list.mockResolvedValue({ items: [] })
    agentApi.list.mockResolvedValue({ items: [] })
    authApi.createTicket.mockResolvedValue({ ticket: 'ticket' })
    confirmDialog.mockResolvedValue(true)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('订阅 ACK 前不补拉，ACK 后按 after_id 连续补拉 205 条且不被实时消息推进游标', async () => {
    const store = useWorkspaceStore()
    const afterCalls: number[] = []
    const secondPage = deferred<{ items: ReturnType<typeof msg>[]; has_more: boolean }>()
    channelApi.listMessages.mockImplementation((_cid: number, _page: number, _size: number, afterId?: number) => {
      if (afterId === undefined) return Promise.resolve(page(range(1, 10)))
      afterCalls.push(afterId)
      if (afterId === 10) return Promise.resolve(page(range(11, 110), true))
      if (afterId === 110) return secondPage.promise
      if (afterId === 210) return Promise.resolve(page(range(211, 215), false))
      return Promise.resolve(page([]))
    })
    await store.selectChannel(1)
    const socket = await openRealtime(store)
    await flushPromises()
    expect(afterCalls).toEqual([])
    socket.receive({ type: 'ack', action: 'subscribe', channel_id: 1, conn_id: 'conn-1', req_id: 'stale-req' })
    await flushPromises()
    expect(afterCalls).toEqual([])
    ackSubscribe(socket, 1)
    await flushPromises()
    expect(afterCalls).toEqual([10, 110])
    socket.event(1, 'message.created', msg(500, 1, 'late realtime'))
    expect(store.messages[store.messages.length - 1].id).toBe(500)
    secondPage.resolve(page(range(111, 210), true))
    await flushPromises()
    expect(afterCalls).toEqual([10, 110, 210])
    const ids = store.messages.map((item) => item.id)
    expect(ids).toEqual([...range(1, 215).map((item) => item.id), 500])
    expect(new Set(ids).size).toBe(ids.length)
  })

  it('无游标重连时重新加载权威快照而不是猜测 after_id', async () => {
    const store = useWorkspaceStore()
    let snapshotCalls = 0
    channelApi.listMessages.mockImplementation((_cid: number, _page: number, _size: number, afterId?: number) => {
      if (afterId === undefined) {
        snapshotCalls += 1
        return Promise.resolve(page(snapshotCalls === 1 ? [] : range(31, 32)))
      }
      return Promise.resolve(page([]))
    })
    await store.selectChannel(1)
    expect(store.messages).toEqual([])
    const socket = await openRealtime(store)
    ackSubscribe(socket, 1)
    await flushPromises()
    expect(snapshotCalls).toBe(2)
    expect(store.messages.map((item) => item.id)).toEqual([31, 32])
  })

  it('补拉失败保留可用数据并提示，重试后从原游标继续', async () => {
    const store = useWorkspaceStore()
    let failOnce = true
    channelApi.listMessages.mockImplementation((_cid: number, _page: number, _size: number, afterId?: number) => {
      if (afterId === undefined) return Promise.resolve(page(range(1, 5)))
      if (afterId === 5 && failOnce) {
        failOnce = false
        return Promise.reject(new Error('network down'))
      }
      if (afterId === 5) return Promise.resolve(page(range(6, 7)))
      return Promise.resolve(page([]))
    })
    await store.selectChannel(1)
    const socket = await openRealtime(store)
    ackSubscribe(socket, 1)
    await flushPromises()
    expect(store.messages.map((item) => item.id)).toEqual([1, 2, 3, 4, 5])
    expect(store.syncErrorByChannel[1]).toContain('network down')
    await store.retryChannelSync(1)
    await flushPromises()
    expect(store.messages.map((item) => item.id)).toEqual([1, 2, 3, 4, 5, 6, 7])
    expect(store.syncErrorByChannel[1]).toBeUndefined()
  })

  it('页间删除时只推进到已取页末 ID 并幂等去重', async () => {
    const store = useWorkspaceStore()
    const afterCalls: number[] = []
    channelApi.listMessages.mockImplementation((_cid: number, _page: number, _size: number, afterId?: number) => {
      if (afterId === undefined) return Promise.resolve(page(range(1, 10)))
      afterCalls.push(afterId)
      if (afterId === 10) return Promise.resolve(page(range(11, 15), true))
      if (afterId === 15) return Promise.resolve(page([msg(16), msg(17), msg(16)]))
      return Promise.resolve(page([]))
    })
    await store.selectChannel(1)
    const socket = await openRealtime(store)
    ackSubscribe(socket, 1)
    await flushPromises()
    expect(afterCalls).toEqual([10, 15])
    store.handleWsEvent({ channel_id: 1, kind: 'message.deleted', payload: { id: 13 } })
    socket.event(1, 'message.deleted', { id: 13 })
    await flushPromises()
    expect(afterCalls).toEqual([10, 15])
    expect(store.messages.map((item) => item.id)).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 15, 16, 17])
  })

  it('A→B→A 切换时旧快照不覆盖新结果，慢快照合并实时创建与更新', async () => {
    const store = useWorkspaceStore()
    const defs: Array<{ cid: number; d: ReturnType<typeof deferred<{ items: ReturnType<typeof msg>[]; has_more: boolean }>> }> = []
    channelApi.listMessages.mockImplementation((cid: number) => {
      const d = deferred<{ items: ReturnType<typeof msg>[]; has_more: boolean }>()
      defs.push({ cid, d })
      return d.promise
    })
    const firstA = store.selectChannel(1)
    const b = store.selectChannel(2)
    defs[1].d.resolve(page([msg(20, 2)]))
    await b
    expect(store.messages.map((item) => item.id)).toEqual([20])
    const secondA = store.selectChannel(1)
    defs[2].d.resolve(page([msg(30, 1)]))
    await secondA
    expect(store.messages.map((item) => item.id)).toEqual([30])
    defs[0].d.resolve(page([msg(10, 1)]))
    await firstA
    expect(store.messages.map((item) => item.id)).toEqual([30])
  })

  it('慢快照期间收到实时创建、更新和删除时按事件顺序合并', async () => {
    const store = useWorkspaceStore()
    const snapshot = deferred<{ items: ReturnType<typeof msg>[]; has_more: boolean }>()
    channelApi.listMessages.mockReturnValueOnce(snapshot.promise)
    const pending = store.selectChannel(1)
    store.handleWsEvent({ channel_id: 1, kind: 'message.created', payload: msg(31, 1, 'brand new') })
    store.handleWsEvent({
      channel_id: 1, kind: 'message.updated',
      payload: { ...msg(30, 1, 'updated during snapshot'), sender_name: 'Bob' },
    })
    store.handleWsEvent({ channel_id: 1, kind: 'message.deleted', payload: { id: 29 } })
    snapshot.resolve(page([msg(29, 1), msg(30, 1, 'stale snapshot')]))
    await pending
    expect(store.messages.map((item) => item.id)).toEqual([30, 31])
    expect(store.messages[0].content).toBe('updated during snapshot')
    expect(store.lastPreviewByChannel[1]).toBe('Alice: brand new')
  })

  it('清空事件废弃在途快照与缓存，迟到响应不诈尸', async () => {
    const store = useWorkspaceStore()
    const snapshot = deferred<{ items: ReturnType<typeof msg>[]; has_more: boolean }>()
    channelApi.listMessages.mockReturnValueOnce(snapshot.promise)
    const pending = store.selectChannel(1)
    store.handleWsEvent({ channel_id: 1, kind: 'channel.cleared', payload: {} })
    snapshot.resolve(page(range(1, 3)))
    await pending
    expect(store.messages).toEqual([])
    expect(store.hasMoreMessages).toBe(false)
  })

  it('频道 404 时清理缓存/预览/未读并切换到有效频道', async () => {
    const store = useWorkspaceStore()
    store.channels = [channel(1, 'general') as never, channel(2, 'ops') as never]
    store.lastPreviewByChannel = { 1: 'old preview', 2: 'keep' }
    store.unreadByChannel = { 1: 9, 2: 2 }
    channelApi.listMessages.mockImplementation((cid: number, _page: number, _size: number, afterId?: number) => {
      if (cid === 1 && afterId === undefined) return Promise.reject(errorWithStatus('gone', 404))
      if (cid === 2 && afterId === undefined) return Promise.resolve(page([msg(200, 2)]))
      return Promise.resolve(page([]))
    })
    await store.selectChannel(1)
    await flushPromises()
    expect(store.activeChannelId).toBe(2)
    expect(store.channels.map((item) => item.id)).toEqual([2])
    expect(store.messages.map((item) => item.id)).toEqual([200])
    expect(store.lastPreviewByChannel[1]).toBeUndefined()
    expect(store.unreadByChannel[1]).toBeUndefined()
    expect(store.lastPreviewByChannel[2]).toBe('Alice: message-200')
  })

  it('同批 task.updated 只合并刷新一次，Agent 终态由事件直接更新', async () => {
    const store = useWorkspaceStore()
    channelApi.listMessages.mockResolvedValue(page([]))
    await store.selectChannel(1)
    taskApi.list.mockClear()
    agentApi.list.mockClear()
    taskApi.list.mockResolvedValue({ items: [{ id: 9, status: 'done', channel_id: 1 }] })
    agentApi.list.mockResolvedValue({ items: [{ id: 4, status: 'idle' }] })
    store.handleWsEvent({ channel_id: 1, kind: 'task.updated', payload: { id: 9 } })
    store.handleWsEvent({ channel_id: 1, kind: 'task.updated', payload: { id: 9 } })
    await flushPromises()
    expect(taskApi.list).toHaveBeenCalledTimes(1)
    expect(agentApi.list).toHaveBeenCalledTimes(1)
    expect(store.tasks[0].status).toBe('done')
    store.agents = [{ id: 4, status: 'working', current_step: '构建上下文', progress: 10 } as never]
    store.handleWsEvent({
      channel_id: 1, kind: 'agent.status',
      payload: { agent_id: 4, status: 'idle', current_step: '回复完成', progress: 100, current_task_id: null },
    })
    expect(store.agents[0].status).toBe('idle')
    expect(store.agents[0].progress).toBe(100)
  })

  it('后台频道事件只更新自身未读与预览，不串台到当前频道', async () => {
    const store = useWorkspaceStore()
    channelApi.listMessages.mockImplementation((cid: number) => Promise.resolve(page([msg(10, cid)])))
    await store.selectChannel(1)
    store.handleWsEvent({ channel_id: 2, kind: 'message.created', payload: msg(20, 2, 'background') })
    store.handleWsEvent({ channel_id: 2, kind: 'message.created', payload: msg(20, 2, 'background') })
    expect(store.messages.map((item) => item.id)).toEqual([10])
    expect(store.lastPreviewByChannel[1]).toBe('Alice: message-10')
    expect(store.lastPreviewByChannel[2]).toBe('Alice: background')
    expect(store.unreadByChannel[2]).toBe(1)
    expect(store.unreadByChannel[1]).toBe(0)
  })

  it('迟到的清空结果只作用于原频道，迟到的选项结果在清空后作废', async () => {
    const store = useWorkspaceStore()
    store.channels = [channel(1, 'general') as never, channel(2, 'ops') as never]
    channelApi.listMessages.mockImplementation((cid: number) => Promise.resolve(page([msg(10, cid)])))
    await store.selectChannel(1)
    const actions = useWorkspaceActions()
    const clearDef = deferred<{ cleared: number }>()
    channelApi.clearMessages.mockReturnValueOnce(clearDef.promise)
    const clearing = actions.onClearChannel()
    await flushPromises()
    expect(channelApi.clearMessages).toHaveBeenCalledWith(1, true)
    const chooseDef = deferred<ReturnType<typeof msg>>()
    messageApi.choose.mockReturnValueOnce(chooseDef.promise)
    const choosing = actions.onChooseOption({ messageId: 10, option: 'A' })
    await store.selectChannel(2)
    clearDef.resolve({ cleared: 1 })
    await clearing
    expect(store.activeChannelId).toBe(2)
    expect(store.messages.map((item) => item.id)).toEqual([10])
    chooseDef.resolve({ ...msg(10, 1, 'chosen after clear'), meta: { choices: [] } })
    await choosing
    expect(store.messages[0].content).toBe('message-10')
    await store.selectChannel(1)
    channelApi.listMessages.mockImplementationOnce(() => Promise.resolve(page([])))
    await store.selectChannel(1)
    expect(store.messages).toEqual([])
  })

  it('迟到的选项结果按原频道写入缓存而不污染切换后的频道', async () => {
    const store = useWorkspaceStore()
    store.channels = [channel(1, 'general') as never, channel(2, 'ops') as never]
    channelApi.listMessages.mockImplementation((cid: number) => Promise.resolve(page([msg(10, cid)])))
    await store.selectChannel(1)
    const actions = useWorkspaceActions()
    const chooseDef = deferred<ReturnType<typeof msg>>()
    messageApi.choose.mockReturnValueOnce(chooseDef.promise)
    const choosing = actions.onChooseOption({ messageId: 10, option: 'A' })
    await store.selectChannel(2)
    chooseDef.resolve({ ...msg(10, 1, 'updated in A'), meta: { choices: [] } })
    await choosing
    expect(store.activeChannelId).toBe(2)
    expect(store.messages[0].content).toBe('message-10')
    expect(store.lastPreviewByChannel[1]).toBe('Alice: updated in A')
    expect(store.lastPreviewByChannel[2]).toBe('Alice: message-10')
    channelApi.listMessages.mockImplementationOnce(() => Promise.resolve(page([{ ...msg(10, 1, 'updated in A'), meta: { choices: [] } }])))
    await store.selectChannel(1)
    expect(store.messages[0].content).toBe('updated in A')
  })
})
