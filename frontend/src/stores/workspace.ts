import { t as i18nText } from '@/i18n'
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { agentApi } from '@/api/agents'
import { channelApi } from '@/api/channels'
import { interactionApi } from '@/api/interactions'
import { taskApi } from '@/api/tasks'
import { useWsStore, type WsChannelEvent } from '@/stores/ws'
import type {
  AgentOut,
  ChannelOut,
  ContextBundleOut,
  InteractionOut,
  MessageOut,
  MuseNativeTaskOut,
  TaskOut,
} from '@/types/muse'

export interface ToastAction {
  kind: 'open-agent-setup' | 'open-settings'
  labelKey: string
}

export interface ToastItem {
  id: number
  text: string
  tone: 'info' | 'success' | 'error'
  action?: ToastAction
}

type CacheEntry = { items: MessageOut[]; hasMore: boolean; loaded: boolean }
type LoggedEvent = { seq: number; kind: string; payload: Record<string, unknown> }

const PAGE_SIZE = 100
const SNAPSHOT_SIZE = 60
const MAX_CACHED_CHANNELS = 50

function errorStatus(err: unknown): number | undefined {
  const status = (err as { status?: unknown } | null)?.status
  return typeof status === 'number' ? status : undefined
}

function errorText(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback
}

function asPromise<T>(fn: () => Promise<T> | undefined): Promise<T | undefined> {
  try {
    return Promise.resolve(fn())
  } catch {
    return Promise.resolve(undefined)
  }
}

function sortMessages(items: MessageOut[]): MessageOut[] {
  return [...items].sort((a, b) => Number(a.id) - Number(b.id))
}

function dedupeMessages(items: MessageOut[]): MessageOut[] {
  const map = new Map<number, MessageOut>()
  for (const item of items) map.set(Number(item.id), item)
  return sortMessages(Array.from(map.values()))
}

export const useWorkspaceStore = defineStore('workspace', () => {
  const channels = ref<ChannelOut[]>([])
  const agents = ref<AgentOut[]>([])
  const activeChannelId = ref<number | null>(null)
  const messages = ref<MessageOut[]>([])
  const hasMoreMessages = ref(false)
  const loadingOlderMessages = ref(false)
  const loadingMessages = ref(false)
  const initialLoading = ref(true)
  const tasks = ref<TaskOut[]>([])
  const museNativeTasks = ref<MuseNativeTaskOut[]>([])
  const museNativeLoading = ref(false)
  const interactions = ref<InteractionOut[]>([])
  const contextBundle = ref<ContextBundleOut | null>(null)
  const unreadByChannel = ref<Record<number, number>>({})
  const lastPreviewByChannel = ref<Record<number, string>>({})
  const syncErrorByChannel = ref<Record<number, string>>({})
  const toasts = ref<ToastItem[]>([])
  const latestHandshakedAgentId = ref<number | null>(null)
  let toastSeq = 0
  const toastTimers = new Map<number, number>()
  let lastToast: { text: string; tone: ToastItem['tone']; at: number; id: number; action?: ToastAction } | null = null
  let unsubWs: (() => void) | null = null
  let unsubReconnect: (() => void) | null = null
  let unsubSubscribed: (() => void) | null = null
  const messagesByChannel = new Map<number, CacheEntry>()
  const channelGen = new Map<number, number>()
  const requestSeqByChannel = new Map<number, number>()
  const syncRunSeqByChannel = new Map<number, number>()
  const cursorByChannel = new Map<number, number | null>()
  const confirmedChannels = new Set<number>()
  const eventLogByChannel = new Map<number, LoggedEvent[]>()
  const eventLogSeq = new Map<number, number>()
  const snapshotInFlight = new Set<number>()
  const pendingSync = new Set<number>()
  const catchUpInFlight = new Set<number>()
  const taskRefreshQueued = new Set<number>()
  let agentRefreshQueued = false
  let interactionRefreshQueued = false

  function notifyDesktop(title: string, body: string) {
    if (typeof window === 'undefined' || !('Notification' in window)) return
    if (document.visibilityState === 'visible') return
    if (Notification.permission === 'granted') {
      new Notification(title, { body: body.slice(0, 140) })
    }
  }

  const activeChannel = computed(() => channels.value.find((c) => c.id === activeChannelId.value) || null)
  const pendingInteractions = computed(() => interactions.value.filter((i) => i.status === 'pending'))
  const totalUnread = computed(() => Object.values(unreadByChannel.value).reduce((a, b) => a + b, 0))
  const onlineAgentCount = computed(
    () => agents.value.filter((a) => !['offline', 'pending_handshake', 'auth_expired'].includes(a.status)).length,
  )

  function pushToast(text: string, tone: ToastItem['tone'] = 'info', action?: ToastAction) {
    const now = Date.now()
    const sameAction = (action?.kind ?? '') === (lastToast?.action?.kind ?? '')
    if (lastToast && lastToast.text === text && lastToast.tone === tone && sameAction && now - lastToast.at < 1500 && toasts.value.some((t) => t.id === lastToast!.id)) {
      lastToast.at = now
      window.clearTimeout(toastTimers.get(lastToast.id))
      toastTimers.set(lastToast.id, window.setTimeout(() => dismissToast(lastToast!.id), 3200))
      return
    }
    const id = ++toastSeq
    if (toasts.value.length >= 3) dismissToast(toasts.value[0].id)
    toasts.value.push({ id, text, tone, ...(action ? { action } : {}) })
    lastToast = { text, tone, at: now, id, ...(action ? { action } : {}) }
    toastTimers.set(id, window.setTimeout(() => dismissToast(id), action ? 8000 : 3200))
  }

  function dismissToast(id: number) {
    window.clearTimeout(toastTimers.get(id))
    toasts.value = toasts.value.filter((t) => t.id !== id)
    toastTimers.delete(id)
    if (lastToast?.id === id) lastToast = null
  }

  function genOf(channelId: number): number {
    return channelGen.get(channelId) || 0
  }

  function bumpGeneration(channelId: number) {
    channelGen.set(channelId, genOf(channelId) + 1)
  }

  function initChannelSeq(channelId: number) {
    if (!requestSeqByChannel.has(channelId)) requestSeqByChannel.set(channelId, 0)
    if (!syncRunSeqByChannel.has(channelId)) syncRunSeqByChannel.set(channelId, 0)
  }

  function nextRequestSeq(channelId: number): number {
    initChannelSeq(channelId)
    const seq = (requestSeqByChannel.get(channelId) || 0) + 1
    requestSeqByChannel.set(channelId, seq)
    syncRunSeqByChannel.set(channelId, (syncRunSeqByChannel.get(channelId) || 0) + 1)
    return seq
  }

  function nextSyncRun(channelId: number): number {
    initChannelSeq(channelId)
    const run = (syncRunSeqByChannel.get(channelId) || 0) + 1
    syncRunSeqByChannel.set(channelId, run)
    if (requestSeqByChannel.get(channelId) === undefined) requestSeqByChannel.set(channelId, 0)
    return run
  }

  function setSyncError(channelId: number, message: string) {
    syncErrorByChannel.value = { ...syncErrorByChannel.value, [channelId]: message }
  }

  function clearSyncError(channelId: number) {
    if (!(channelId in syncErrorByChannel.value)) return
    const next = { ...syncErrorByChannel.value }
    delete next[channelId]
    syncErrorByChannel.value = next
  }

  function recordEvent(channelId: number, kind: string, payload: Record<string, unknown>) {
    const seq = (eventLogSeq.get(channelId) || 0) + 1
    eventLogSeq.set(channelId, seq)
    const log = eventLogByChannel.get(channelId) || []
    log.push({ seq, kind, payload })
    if (log.length > 500) log.splice(0, log.length - 500)
    eventLogByChannel.set(channelId, log)
  }

  function replayEvents(channelId: number, base: MessageOut[], afterSeq: number): MessageOut[] {
    const map = new Map(base.map((m) => [Number(m.id), m]))
    const log = eventLogByChannel.get(channelId) || []
    for (const entry of log) {
      if (entry.seq <= afterSeq) continue
      if (entry.kind === 'message.created' || entry.kind === 'message.updated') {
        const msg = entry.payload as unknown as MessageOut
        if (msg && Number.isFinite(Number(msg.id))) map.set(Number(msg.id), msg)
      } else if (entry.kind === 'message.deleted') {
        map.delete(Number(entry.payload.id ?? entry.payload.message_id))
      }
    }
    return sortMessages(Array.from(map.values()))
  }

  function updatePreview(channelId: number, items: MessageOut[]) {
    const last = items[items.length - 1]
    if (last) {
      lastPreviewByChannel.value = {
        ...lastPreviewByChannel.value,
        [channelId]: `${last.sender_name}: ${last.content}`,
      }
    } else if (channelId in lastPreviewByChannel.value) {
      const next = { ...lastPreviewByChannel.value }
      delete next[channelId]
      lastPreviewByChannel.value = next
    }
  }

  function applyCache(channelId: number, entry: CacheEntry) {
    // LRU: keep active channel pinned, evict oldest when cache exceeds cap
    if (activeChannelId.value === channelId) {
      messagesByChannel.delete(channelId)
    }
    messagesByChannel.set(channelId, entry)
    while (messagesByChannel.size > MAX_CACHED_CHANNELS) {
      const oldestKey = messagesByChannel.keys().next().value
      if (oldestKey === undefined || oldestKey === activeChannelId.value) break
      messagesByChannel.delete(oldestKey)
    }
    updatePreview(channelId, entry.items)
    if (activeChannelId.value === channelId) {
      messages.value = [...entry.items]
      hasMoreMessages.value = entry.hasMore
    }
  }

  function dropChannelLocal(channelId: number) {
    bumpGeneration(channelId)
    nextRequestSeq(channelId)
    messagesByChannel.delete(channelId)
    confirmedChannels.delete(channelId)
    cursorByChannel.delete(channelId)
    eventLogByChannel.delete(channelId)
    eventLogSeq.delete(channelId)
    pendingSync.delete(channelId)
    catchUpInFlight.delete(channelId)
    snapshotInFlight.delete(channelId)
    taskRefreshQueued.delete(channelId)
    if (channelId in lastPreviewByChannel.value) {
      const next = { ...lastPreviewByChannel.value }
      delete next[channelId]
      lastPreviewByChannel.value = next
    }
    if (channelId in unreadByChannel.value) {
      const next = { ...unreadByChannel.value }
      delete next[channelId]
      unreadByChannel.value = next
    }
    clearSyncError(channelId)
  }

  function handleChannelGone(channelId: number) {
    dropChannelLocal(channelId)
    channels.value = channels.value.filter((c) => c.id !== channelId)
    try {
      useWsStore().unsubscribe(channelId)
    } catch {
      // websocket store may not be active during teardown tests
    }
    if (activeChannelId.value !== channelId) return
    activeChannelId.value = null
    messages.value = []
    hasMoreMessages.value = false
    loadingMessages.value = false
    loadingOlderMessages.value = false
    tasks.value = []
    contextBundle.value = null
    museNativeTasks.value = []
    museNativeLoading.value = false
    const next = channels.value.find((c) => c.slug === 'general') || channels.value[0]
    if (next) void selectChannel(next.id).catch(() => {})
  }

  function handleChannelError(channelId: number, err: unknown): boolean {
    if (errorStatus(err) !== 404) return false
    handleChannelGone(channelId)
    return true
  }

  async function refreshAll() {
    const [chRes, agRes, interRes] = await Promise.allSettled([
      channelApi.list(1, 100),
      agentApi.list(1, 100),
      interactionApi.list(undefined, undefined, 1, 100),
    ])
    if (chRes.status === 'fulfilled') {
      channels.value = chRes.value.items
      const ids = new Set(channels.value.map((c) => c.id))
      if (activeChannelId.value !== null && !ids.has(activeChannelId.value)) {
        dropChannelLocal(activeChannelId.value)
        activeChannelId.value = null
        messages.value = []
        hasMoreMessages.value = false
        tasks.value = []
        contextBundle.value = null
        museNativeTasks.value = []
      }
    }
    if (agRes.status === 'fulfilled') agents.value = agRes.value.items
    if (interRes.status === 'fulfilled') interactions.value = interRes.value.items
    useWsStore().syncSubscriptions(channels.value.map((c) => c.id))
    if (!activeChannelId.value && channels.value.length > 0) {
      const general = channels.value.find((c) => c.slug === 'general') || channels.value[0]
      await selectChannel(general.id)
    } else if (activeChannelId.value) {
      await loadActiveChannelData(activeChannelId.value)
    }
    initialLoading.value = false
  }

  async function loadMuseNativeTasks(channelId?: number) {
    const cid = channelId ?? activeChannelId.value ?? undefined
    const gen = cid !== undefined ? genOf(cid) : 0
    museNativeLoading.value = true
    try {
      const res = await asPromise(() => taskApi.listMuseNative(cid))
      if (!res) return
      if (cid !== undefined && genOf(cid) !== gen) return
      if (!cid || cid === activeChannelId.value) museNativeTasks.value = res.items
    } catch (err) {
      if (cid !== undefined) handleChannelError(cid, err)
    } finally {
      if (!cid || cid === activeChannelId.value) museNativeLoading.value = false
    }
  }

  async function loadActiveChannelData(channelId: number) {
    const cid = channelId
    const gen = genOf(cid)
    const seq = nextRequestSeq(cid)
    const isCurrent = () => genOf(cid) === gen && requestSeqByChannel.get(cid) === seq
    const startSeq = eventLogSeq.get(cid) || 0
    snapshotInFlight.add(cid)
    const msgPromise = asPromise(() => channelApi.listMessages(cid, 1, SNAPSHOT_SIZE)).then((res) => {
      if (!res || !isCurrent()) return
      const items = replayEvents(cid, res.items || [], startSeq)
      const cache: CacheEntry = { items, hasMore: Boolean(res.has_more), loaded: true }
      messagesByChannel.set(cid, cache)
      confirmedChannels.add(cid)
      cursorByChannel.set(cid, res.items.length ? Number(res.items[res.items.length - 1].id) : null)
      updatePreview(cid, items)
      clearSyncError(cid)
      if (activeChannelId.value === cid) {
        messages.value = [...items]
        hasMoreMessages.value = cache.hasMore
        loadingMessages.value = false
      }
    }).catch((err) => {
      if (!isCurrent()) return
      if (handleChannelError(cid, err)) return
      setSyncError(cid, errorText(err, '消息同步失败，请重试'))
      if (activeChannelId.value === cid) loadingMessages.value = false
    })
    const taskPromise = asPromise(() => taskApi.list(cid, 1, 50)).then((res) => {
      if (res && isCurrent() && activeChannelId.value === cid) tasks.value = res.items
    }).catch((err) => {
      if (isCurrent()) handleChannelError(cid, err)
    })
    // Interactions and agents are already loaded by refreshAll on app start;
    // only re-fetch them via WS-driven scheduleInteractionRefresh / scheduleBatchTaskAgentRefresh.
    // Context memory is non-first-screen: load it on demand via loadContext().
    await Promise.allSettled([msgPromise, taskPromise])
    if (genOf(cid) === gen && requestSeqByChannel.get(cid) === seq) {
      snapshotInFlight.delete(cid)
      if (pendingSync.has(cid)) {
        pendingSync.delete(cid)
        void syncChannelAfterAck(cid)
      }
    }
  }

  async function loadContext(channelId?: number) {
    const cid = channelId ?? activeChannelId.value
    if (!cid) return
    const gen = genOf(cid)
    const res = await asPromise(() => channelApi.getContext(cid))
    if (genOf(cid) !== gen || activeChannelId.value !== cid) return
    if (res !== undefined) contextBundle.value = res ?? null
  }

  async function reloadBackgroundSnapshot(cid: number) {
    if (snapshotInFlight.has(cid)) {
      pendingSync.add(cid)
      return
    }
    const gen = genOf(cid)
    const seq = nextRequestSeq(cid)
    const isCurrent = () => genOf(cid) === gen && requestSeqByChannel.get(cid) === seq
    const startSeq = eventLogSeq.get(cid) || 0
    snapshotInFlight.add(cid)
    try {
      const res = await asPromise(() => channelApi.listMessages(cid, 1, SNAPSHOT_SIZE))
      if (!res || !isCurrent()) return
      const items = replayEvents(cid, res.items || [], startSeq)
      messagesByChannel.set(cid, { items, hasMore: Boolean(res.has_more), loaded: true })
      confirmedChannels.add(cid)
      cursorByChannel.set(cid, res.items.length ? Number(res.items[res.items.length - 1].id) : null)
      updatePreview(cid, items)
      clearSyncError(cid)
    } catch (err) {
      if (isCurrent() && !handleChannelError(cid, err)) {
        setSyncError(cid, errorText(err, '消息同步失败，请重试'))
      }
    } finally {
      if (genOf(cid) === gen && requestSeqByChannel.get(cid) === seq) {
        snapshotInFlight.delete(cid)
        if (pendingSync.has(cid)) {
          pendingSync.delete(cid)
          void syncChannelAfterAck(cid)
        }
      }
    }
  }

  function mergeServerMessages(cid: number, incoming: MessageOut[]) {
    const cached = messagesByChannel.get(cid)
    const map = new Map((cached?.items || []).map((m) => [Number(m.id), m]))
    for (const item of incoming) map.set(Number(item.id), item)
    const items = sortMessages(Array.from(map.values()))
    applyCache(cid, { items, hasMore: cached ? cached.hasMore : false, loaded: true })
  }

  async function catchUpChannel(cid: number) {
    if (catchUpInFlight.has(cid)) return
    const gen = genOf(cid)
    const startCursor = cursorByChannel.get(cid)
    if (startCursor === null || startCursor === undefined) return
    const run = nextSyncRun(cid)
    catchUpInFlight.add(cid)
    const isCurrent = () => genOf(cid) === gen && syncRunSeqByChannel.get(cid) === run && confirmedChannels.has(cid)
    let cursor = startCursor
    try {
      while (true) {
        const res = await asPromise(() => channelApi.listMessages(cid, 1, PAGE_SIZE, cursor))
        if (!isCurrent()) return
        if (!res) throw new Error('消息同步失败，请重试')
        const items = res.items || []
        if (items.length) cursor = Number(items[items.length - 1].id)
        mergeServerMessages(cid, items)
        cursorByChannel.set(cid, cursor)
        if (!res.has_more || !items.length) break
      }
      clearSyncError(cid)
    } catch (err) {
      if (!isCurrent()) return
      if (handleChannelError(cid, err)) return
      setSyncError(cid, errorText(err, '消息同步失败，请重试'))
    } finally {
      if (syncRunSeqByChannel.get(cid) === run) catchUpInFlight.delete(cid)
    }
  }

  function handleResyncRequired(channelId: number) {
    if (!confirmedChannels.has(channelId)) return
    confirmedChannels.delete(channelId)
    void syncChannelAfterAck(channelId).catch(() => {})
  }

  async function syncChannelAfterAck(cid: number) {
    if (snapshotInFlight.has(cid)) {
      pendingSync.add(cid)
      return
    }
    const hasCache = messagesByChannel.has(cid)
    if (hasCache && !confirmedChannels.has(cid)) {
      await reloadBackgroundSnapshot(cid)
      return
    }
    if (!hasCache) {
      if (activeChannelId.value === cid) await loadActiveChannelData(cid)
      return
    }
    if (cursorByChannel.get(cid) === null || cursorByChannel.get(cid) === undefined) {
      if (activeChannelId.value === cid) await loadActiveChannelData(cid)
      else await reloadBackgroundSnapshot(cid)
      return
    }
    await catchUpChannel(cid)
  }

  async function retryChannelSync(channelId?: number) {
    const cid = channelId ?? activeChannelId.value
    if (cid === null || cid === undefined) return
    clearSyncError(cid)
    await syncChannelAfterAck(cid)
  }

  async function loadOlderMessages(): Promise<number> {
    if (!activeChannelId.value || !hasMoreMessages.value || loadingOlderMessages.value) return 0
    const cid = activeChannelId.value
    const gen = genOf(cid)
    const oldestId = messages.value[0]?.id
    if (!oldestId) return 0
    loadingOlderMessages.value = true
    try {
      const res = await asPromise(() => channelApi.listMessages(cid, 1, 50, undefined, oldestId))
      if (!res) throw new Error('加载历史消息失败')
      if (genOf(cid) !== gen || activeChannelId.value !== cid) return 0
      const existing = new Set(messages.value.map((m) => Number(m.id)))
      const older = (res.items || []).filter((m) => !existing.has(Number(m.id)))
      const cached = messagesByChannel.get(cid)
      const items = dedupeMessages([...(res.items || []), ...(cached?.items || messages.value)])
      const entry: CacheEntry = { items, hasMore: Boolean(res.has_more), loaded: cached?.loaded ?? confirmedChannels.has(cid) }
      messagesByChannel.set(cid, entry)
      messages.value = [...items]
      hasMoreMessages.value = entry.hasMore
      updatePreview(cid, items)
      return older.length
    } catch (err) {
      handleChannelError(cid, err)
      return 0
    } finally {
      if (cid === activeChannelId.value) loadingOlderMessages.value = false
    }
  }

  async function selectChannel(channelId: number) {
    const changed = activeChannelId.value !== channelId
    activeChannelId.value = channelId
    unreadByChannel.value = { ...unreadByChannel.value, [channelId]: 0 }
    if (changed) {
      const cached = messagesByChannel.get(channelId)
      const confirmed = Boolean(cached && confirmedChannels.has(channelId))
      messages.value = cached ? [...cached.items] : []
      hasMoreMessages.value = cached ? cached.hasMore : false
      loadingMessages.value = !confirmed
      tasks.value = []
      contextBundle.value = null
      museNativeTasks.value = []
    }
    void useWsStore().subscribe(channelId).catch(() => {})
    await loadActiveChannelData(channelId)
  }

  function upsertMessage(channelId: number, msg: MessageOut) {
    if (!msg || !Number.isFinite(Number(msg.id))) return
    const cached = messagesByChannel.get(channelId)
    const base = cached ? cached.items : channelId === activeChannelId.value ? messages.value : []
    const map = new Map(base.map((m) => [Number(m.id), m]))
    map.set(Number(msg.id), msg)
    const items = sortMessages(Array.from(map.values()))
    applyCache(channelId, {
      items,
      hasMore: cached ? cached.hasMore : channelId === activeChannelId.value ? hasMoreMessages.value : false,
      loaded: cached ? cached.loaded : false,
    })
  }

  function getChannelGeneration(channelId: number): number {
    return genOf(channelId)
  }

  function upsertMessageIfCurrent(channelId: number, msg: MessageOut, gen: number): boolean {
    if (genOf(channelId) !== gen) return false
    upsertMessage(channelId, msg)
    return true
  }

  function removeMessage(channelId: number, messageId: number) {
    const cached = messagesByChannel.get(channelId)
    if (cached) {
      const items = cached.items.filter((m) => Number(m.id) !== Number(messageId))
      messagesByChannel.set(channelId, { ...cached, items })
      updatePreview(channelId, items)
    }
    if (channelId === activeChannelId.value) {
      messages.value = messages.value.filter((m) => Number(m.id) !== Number(messageId))
      if (!cached) updatePreview(channelId, messages.value)
    }
  }

  function clearChannelMessages(channelId: number) {
    bumpGeneration(channelId)
    nextRequestSeq(channelId)
    messagesByChannel.delete(channelId)
    confirmedChannels.delete(channelId)
    cursorByChannel.set(channelId, null)
    eventLogByChannel.delete(channelId)
    eventLogSeq.delete(channelId)
    pendingSync.delete(channelId)
    catchUpInFlight.delete(channelId)
    snapshotInFlight.delete(channelId)
    clearSyncError(channelId)
    if (channelId in lastPreviewByChannel.value) {
      const next = { ...lastPreviewByChannel.value }
      delete next[channelId]
      lastPreviewByChannel.value = next
    }
    if (channelId in unreadByChannel.value) {
      const next = { ...unreadByChannel.value }
      delete next[channelId]
      unreadByChannel.value = next
    }
    if (channelId === activeChannelId.value) {
      messages.value = []
      hasMoreMessages.value = false
      loadingMessages.value = false
    }
  }

  function dropChannelCache(channelId: number) {
    dropChannelLocal(channelId)
  }

  async function openDmWithAgent(agentId: number) {
    const existing = channels.value.find((c) => c.channel_type === 'dm' && c.dm_agent_id === agentId)
    if (existing) { await selectChannel(existing.id); return }
    const ch = await channelApi.getOrCreateDm(agentId)
    const idx = channels.value.findIndex((c) => c.id === ch.id)
    if (idx === -1) channels.value.unshift(ch)
    else channels.value[idx] = ch
    await selectChannel(ch.id)
  }

  function scheduleBatchTaskAgentRefresh(channelId: number) {
    if (taskRefreshQueued.has(channelId) || agentRefreshQueued) return
    taskRefreshQueued.add(channelId)
    agentRefreshQueued = true
    const gen = genOf(channelId)
    Promise.resolve().then(async () => {
      taskRefreshQueued.delete(channelId)
      agentRefreshQueued = false
      if (genOf(channelId) !== gen || activeChannelId.value !== channelId) return
      const results = await Promise.allSettled([
        asPromise(() => taskApi.list(channelId, 1, 50)),
        asPromise(() => agentApi.list(1, 100)),
      ])
      const taskRes = results[0]
      const agentRes = results[1]
      if (taskRes.status === 'fulfilled' && taskRes.value && genOf(channelId) === gen && activeChannelId.value === channelId) {
        tasks.value = taskRes.value.items
      }
      if (agentRes.status === 'fulfilled' && agentRes.value && Array.isArray(agentRes.value.items)) {
        agents.value = agentRes.value.items
      }
    })
  }

  function scheduleAgentRefresh() {
    if (agentRefreshQueued) return
    agentRefreshQueued = true
    Promise.resolve().then(async () => {
      agentRefreshQueued = false
      try {
        const res = await asPromise(() => agentApi.list(1, 100))
        if (res && Array.isArray(res.items)) agents.value = res.items
      } catch {
        // transient refresh failure keeps the last authoritative snapshot
      }
    })
  }

  function scheduleInteractionRefresh() {
    if (interactionRefreshQueued) return
    interactionRefreshQueued = true
    Promise.resolve().then(async () => {
      interactionRefreshQueued = false
      try {
        const res = await asPromise(() => interactionApi.list(undefined, undefined, 1, 100))
        if (res) interactions.value = res.items
      } catch {
        // keep previous interactions
      }
    })
  }

  function handleChannelUpdatedEvent(channelId: number, kind: string, payload: Record<string, unknown>) {
    if (kind === 'channel.muted') {
      const ch = channels.value.find((c) => c.id === channelId)
      if (ch) ch.is_muted = Boolean(payload.is_muted)
      return true
    }
    if (kind === 'channel.deleted') {
      handleChannelGone(channelId)
      return true
    }
    return false
  }

  function handleMessageCreated(channelId: number, payload: Record<string, unknown>) {
    const msg = payload as unknown as MessageOut
    if (!msg || !Number.isFinite(Number(msg.id))) return
    recordEvent(channelId, 'message.created', payload)
    const cached = messagesByChannel.get(channelId)
    const wasPresent = cached
      ? cached.items.some((m) => Number(m.id) === Number(msg.id))
      : channelId === activeChannelId.value && messages.value.some((m) => Number(m.id) === Number(msg.id))
    upsertMessage(channelId, msg)
    lastPreviewByChannel.value = {
      ...lastPreviewByChannel.value,
      [channelId]: `${msg.sender_name}: ${msg.content}`,
    }
    if (channelId !== activeChannelId.value && !wasPresent) {
      unreadByChannel.value = {
        ...unreadByChannel.value,
        [channelId]: (unreadByChannel.value[channelId] || 0) + 1,
      }
    }
    if (msg.msg_type === 'approval') {
      scheduleInteractionRefresh()
      notifyDesktop(i18nText("common.10444", { "0": msg.sender_name }), msg.content)
    } else if (msg.sender_type === 'agent' && msg.meta?.proactive_push) {
      notifyDesktop(i18nText("common.10445", { "0": msg.sender_name }), msg.content)
    }
  }

  function handleWsEvent(ev: WsChannelEvent) {
    const chId = Number(ev.channel_id)
    if (!Number.isFinite(chId)) return
    const { kind, payload } = ev
    if (handleChannelUpdatedEvent(chId, kind, payload)) return
    if (kind === 'message.created') {
      handleMessageCreated(chId, payload)
      return
    }
    if (kind === 'message.updated') {
      recordEvent(chId, kind, payload)
      upsertMessage(chId, payload as unknown as MessageOut)
      return
    }
    if (kind === 'message.deleted') {
      recordEvent(chId, kind, payload)
      removeMessage(chId, Number(payload.id ?? payload.message_id))
      return
    }
    if (kind === 'resync.required') {
      handleResyncRequired(chId)
      return
    }
    if (kind === 'channel.cleared') {
      clearChannelMessages(chId)
      return
    }
    if (kind === 'agent.handshaked') {
      const id = Number(payload.id || payload.agent_id)
      latestHandshakedAgentId.value = id
      pushToast(i18nText("common.10446", { "0": String(payload.handle || '') }), 'success')
      scheduleAgentRefresh()
      void asPromise(() => channelApi.list(1, 100)).then((res) => {
        if (res && Array.isArray(res.items)) channels.value = res.items
      }).catch(() => {})
      return
    }
    if (kind === 'agent.status') {
      const id = Number(payload.agent_id || payload.id)
      const target = agents.value.find((a) => a.id === id)
      if (!target) {
        scheduleAgentRefresh()
        return
      }
      if (payload.status) target.status = String(payload.status) as AgentOut['status']
      if ('current_step' in payload) target.current_step = (payload.current_step as string | null) ?? null
      if (typeof payload.progress === 'number') target.progress = payload.progress
      if ('current_task_id' in payload) target.current_task_id = (payload.current_task_id as number | null) ?? null
      return
    }
    if (kind === 'task.updated' && chId === activeChannelId.value) {
      scheduleBatchTaskAgentRefresh(chId)
      return
    }
    if (kind === 'agent.run' && chId === activeChannelId.value) {
      scheduleBatchTaskAgentRefresh(chId)
      return
    }
    if (kind === 'muse.tasks.updated' && chId === activeChannelId.value) {
      void loadMuseNativeTasks(chId)
      return
    }
    if (kind === 'context.updated' && chId === activeChannelId.value) {
      void loadContext(chId)
      return
    }
    if (kind === 'member.updated' || kind === 'channel.updated') {
      void asPromise(() => channelApi.list(1, 100)).then((res) => {
        if (!res || !Array.isArray(res.items)) return
        const ids = new Set(res.items.map((c: ChannelOut) => c.id))
        channels.value = res.items
        if (activeChannelId.value !== null && !ids.has(activeChannelId.value)) {
          handleChannelGone(activeChannelId.value)
        }
      }).catch(() => {})
      return
    }
    if (kind === 'interaction.resolved') {
      scheduleInteractionRefresh()
      scheduleAgentRefresh()
    }
  }

  function bindRealtime(token: string) {
    const ws = useWsStore()
    if (unsubWs) unsubWs()
    if (unsubReconnect) unsubReconnect()
    if (unsubSubscribed) unsubSubscribed()
    unsubWs = ws.onEvent(handleWsEvent)
    unsubReconnect = ws.onReconnect(() => {})
    unsubSubscribed = ws.onSubscribed((channelId) => {
      void syncChannelAfterAck(channelId).catch(() => {})
    })
    ws.connect(token)
    if (typeof window !== 'undefined' && 'Notification' in window && Notification.permission === 'default') {
      Notification.requestPermission().catch(() => {})
    }
  }

  function teardownRealtime() {
    if (unsubWs) {
      unsubWs()
      unsubWs = null
    }
    if (unsubReconnect) {
      unsubReconnect()
      unsubReconnect = null
    }
    if (unsubSubscribed) {
      unsubSubscribed()
      unsubSubscribed = null
    }
    messagesByChannel.forEach((_, cid) => bumpGeneration(cid))
    messagesByChannel.clear()
    confirmedChannels.clear()
    cursorByChannel.clear()
    eventLogByChannel.clear()
    eventLogSeq.clear()
    snapshotInFlight.clear()
    pendingSync.clear()
    catchUpInFlight.clear()
    taskRefreshQueued.clear()
    loadingMessages.value = false
    useWsStore().disconnect(true)
  }

  return {
    channels, agents, activeChannelId, activeChannel, messages, hasMoreMessages, loadingOlderMessages, loadingMessages, initialLoading,
    tasks, museNativeTasks, museNativeLoading, interactions, contextBundle, unreadByChannel, lastPreviewByChannel, syncErrorByChannel,
    toasts, latestHandshakedAgentId, pendingInteractions, totalUnread, onlineAgentCount, pushToast, refreshAll,
    loadActiveChannelData, loadContext, loadOlderMessages, loadMuseNativeTasks, selectChannel, openDmWithAgent, bindRealtime,
    teardownRealtime, upsertMessage, upsertMessageIfCurrent, removeMessage, clearChannelMessages, dropChannelCache,
    handleChannelGone, handleWsEvent, syncChannelAfterAck, retryChannelSync, getChannelGeneration,
  }
})
