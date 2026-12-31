import { defineStore } from 'pinia'
import { ref } from 'vue'
import { authApi } from '@/api/auth'

export interface WsChannelEvent {
  channel_id: number
  kind: string
  payload: Record<string, unknown>
}

type EventListener = (ev: WsChannelEvent) => void
type SubscribedListener = (channelId: number) => void
type Waiter = {
  channelId: number
  gen: number
  resolve: () => void
  reject: (err: Error) => void
}

export const useWsStore = defineStore('ws', () => {
  const connected = ref(false)
  const reconnecting = ref(false)
  let socket: WebSocket | null = null
  let reconnectTimer: number | null = null
  let pingTimer: number | null = null
  let backoffMs = 1000
  let activeToken = ''
  let connGen = 0
  let connId = ''
  let reqSeq = 0
  const subscribedChannels = new Set<number>()
  const ackedChannels = new Set<number>()
  const listeners = new Set<EventListener>()
  const reconnectListeners = new Set<() => void>()
  const subscribedListeners = new Set<SubscribedListener>()
  const waiters: Waiter[] = []
  const pendingSubscribeReqs = new Map<string, number>()
  let hasConnectedOnce = false
  let listenersBound = false
  let reconnectNoticeTimer: number | null = null

  function clearReconnectNotice() {
    if (reconnectNoticeTimer !== null) {
      window.clearTimeout(reconnectNoticeTimer)
      reconnectNoticeTimer = null
    }
    reconnecting.value = false
  }

  function scheduleReconnectNotice() {
    if (!hasConnectedOnce || connected.value || reconnectNoticeTimer !== null) return
    reconnectNoticeTimer = window.setTimeout(() => {
      reconnectNoticeTimer = null
      reconnecting.value = hasConnectedOnce && !connected.value
    }, 2500)
  }

  function reconnectNow() {
    if (!activeToken || connected.value) return
    if (socket && socket.readyState === WebSocket.CONNECTING) return
    backoffMs = 1000
    clearTimers()
    void connect(activeToken)
  }

  function forceReconnect() {
    if (!activeToken) return
    clearTimers()
    connected.value = false
    const old = socket
    socket = null
    if (old) {
      old.onclose = null
      old.close()
    }
    backoffMs = 1000
    void connect(activeToken)
  }

  function bindNetworkListeners() {
    if (listenersBound || typeof window === 'undefined') return
    listenersBound = true
    window.addEventListener('online', reconnectNow)
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') reconnectNow()
    })
  }

  function onEvent(fn: EventListener): () => void {
    listeners.add(fn)
    return () => listeners.delete(fn)
  }

  function onReconnect(fn: () => void): () => void {
    reconnectListeners.add(fn)
    return () => reconnectListeners.delete(fn)
  }

  function onSubscribed(fn: SubscribedListener): () => void {
    subscribedListeners.add(fn)
    return () => subscribedListeners.delete(fn)
  }

  function sendFrame(data: Record<string, unknown>) {
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify(data))
    }
  }

  function nextReqId() {
    reqSeq += 1
    return `sub-${connGen}-${reqSeq}`
  }

  function sendSubscribe(channelId: number) {
    const reqId = nextReqId()
    pendingSubscribeReqs.set(reqId, channelId)
    sendFrame({ type: 'subscribe', channel_id: channelId, req_id: reqId })
  }

  function waitForAck(channelId: number, gen: number): Promise<void> {
    return new Promise((resolve, reject) => {
      waiters.push({ channelId, gen, resolve, reject })
    })
  }

  function rejectWaiters() {
    const pending = waiters.splice(0, waiters.length)
    pending.forEach((item) => item.reject(new Error('websocket closed before subscribe ack')))
  }

  function subscribe(channelId: number): Promise<void> {
    subscribedChannels.add(channelId)
    const live = connected.value && socket?.readyState === WebSocket.OPEN
    const promise = waitForAck(channelId, live ? connGen : 0)
    if (live) sendSubscribe(channelId)
    return promise
  }

  function unsubscribe(channelId: number) {
    subscribedChannels.delete(channelId)
    ackedChannels.delete(channelId)
    if (socket && socket.readyState === WebSocket.OPEN) {
      sendFrame({ type: 'unsubscribe', channel_id: channelId, req_id: nextReqId() })
    }
  }

  function syncSubscriptions(channelIds: number[]) {
    for (const id of channelIds) {
      if (!subscribedChannels.has(id)) {
        void subscribe(id).catch(() => {})
      }
    }
  }

  function clearTimers() {
    if (reconnectTimer !== null) {
      window.clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    if (pingTimer !== null) {
      window.clearInterval(pingTimer)
      pingTimer = null
    }
  }

  function resolveWaiters(channelId: number) {
    for (let i = waiters.length - 1; i >= 0; i -= 1) {
      const item = waiters[i]
      if (item.channelId !== channelId) continue
      if (item.gen !== 0 && item.gen !== connGen) continue
      waiters.splice(i, 1)
      item.resolve()
    }
  }

  function handleAck(msg: Record<string, unknown>, ws: WebSocket) {
    if (socket !== ws) return
    if (connId && msg.conn_id && msg.conn_id !== connId) return
    if (msg.conn_id && !connId) connId = String(msg.conn_id)
    const channelId = Number(msg.channel_id)
    if (!Number.isFinite(channelId)) return
    if (msg.action === 'unsubscribe') {
      ackedChannels.delete(channelId)
      return
    }
    if (msg.action !== 'subscribe') return
    const reqId = typeof msg.req_id === 'string' ? msg.req_id : ''
    if (reqId) {
      const expected = pendingSubscribeReqs.get(reqId)
      if (expected !== channelId) return
      pendingSubscribeReqs.delete(reqId)
    }
    ackedChannels.add(channelId)
    resolveWaiters(channelId)
    subscribedListeners.forEach((fn) => fn(channelId))
  }

  async function connect(token: string) {
    activeToken = token
    if (!token) return
    bindNetworkListeners()
    disconnect(false)
    let authParam = `token=${encodeURIComponent(token)}`
    try {
      const res = await authApi.createTicket('ws')
      if (res?.ticket) authParam = `ticket=${encodeURIComponent(res.ticket)}`
    } catch {
      // fallback to legacy token if ticket endpoint unavailable
    }
    if (activeToken !== token) return
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const url = `${proto}//${window.location.host}/api/ws?${authParam}`
    const ws = new WebSocket(url)
    socket = ws
    connGen += 1
    const myGen = connGen

    ws.onopen = () => {
      if (socket !== ws || myGen !== connGen) return
      clearReconnectNotice()
      connected.value = true
      connId = ''
      ackedChannels.clear()
      pendingSubscribeReqs.clear()
      backoffMs = 1000
      for (const chId of subscribedChannels) sendSubscribe(chId)
      if (hasConnectedOnce) reconnectListeners.forEach((fn) => fn())
      hasConnectedOnce = true
      pingTimer = window.setInterval(() => sendFrame({ type: 'ping' }), 25000)
    }

    ws.onmessage = (evt) => {
      if (socket !== ws || myGen !== connGen) return
      try {
        const msg = JSON.parse(evt.data)
        if (msg?.type === 'ack' || msg?.type === 'error') {
          if (msg.type === 'ack') handleAck(msg, ws)
          return
        }
        if (msg?.type === 'resync_required' && Number.isFinite(Number(msg.channel_id))) {
          const ev: WsChannelEvent = {
            channel_id: Number(msg.channel_id),
            kind: 'resync.required',
            payload: (msg.event?.reason ? { reason: String(msg.event.reason) } : {}) as Record<string, unknown>,
          }
          listeners.forEach((fn) => fn(ev))
          // The bounded queue overflowed, so buffered events for any channel
          // may be missing. Reconnect so every subscription re-syncs from its
          // cursor instead of relying on a single channel's marker.
          forceReconnect()
          return
        }
        if (msg?.type === 'event' && msg.event?.kind) {
          const ev: WsChannelEvent = {
            channel_id: Number(msg.channel_id),
            kind: String(msg.event.kind),
            payload: (msg.event.payload || {}) as Record<string, unknown>,
          }
          listeners.forEach((fn) => fn(ev))
        }
      } catch {
        // ignore malformed frames
      }
    }

    ws.onclose = (evt) => {
      if (socket !== ws) return
      connected.value = false
      clearTimers()
      socket = null
      connId = ''
      ackedChannels.clear()
      pendingSubscribeReqs.clear()
      rejectWaiters()
      if (!activeToken || evt.code === 4401 || evt.code === 4403) {
        clearReconnectNotice()
        return
      }
      const delay = backoffMs
      backoffMs = Math.min(backoffMs * 2, 30000)
      reconnectTimer = window.setTimeout(() => connect(activeToken), delay)
      scheduleReconnectNotice()
    }
  }

  function disconnect(clearToken = true) {
    clearReconnectNotice()
    if (clearToken) {
      activeToken = ''
      subscribedChannels.clear()
    }
    clearTimers()
    connected.value = false
    connId = ''
    ackedChannels.clear()
    pendingSubscribeReqs.clear()
    rejectWaiters()
    if (socket) {
      const old = socket
      socket = null
      old.close()
    }
  }

  function isAcked(channelId: number) {
    return connected.value && ackedChannels.has(channelId)
  }

  return {
    connected, reconnecting, reconnectNow, connect, disconnect, subscribe, unsubscribe,
    isAcked, syncSubscriptions, onEvent, onReconnect, onSubscribed,
  }
})
