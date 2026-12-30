import { t as i18nText } from '@/i18n'
import { channelApi } from '@/api/channels'
import { confirmDialog } from '@/composables/useConfirm'
import { interactionApi } from '@/api/interactions'
import { messageApi } from '@/api/messages'
import { taskApi } from '@/api/tasks'
import { ApiError } from '@/api/client'
import { useWorkspaceStore } from '@/stores/workspace'
import type { MessageCreatedOut, MessageOut } from '@/types/muse'

export type SendReceiptState = 'delivered' | 'saved_design' | 'saved_no_executor'

export function classifySendReceipt(sent: MessageCreatedOut): SendReceiptState {
  if ((sent.triggered_agent_ids || []).length > 0) return 'delivered'
  if (sent.hop_limit_reached || sent.routing_strategy === 'muted' || sent.routing_strategy === 'hop_limit') {
    return 'saved_design'
  }
  return 'saved_no_executor'
}

function isNotFound(err: unknown): boolean {
  return err instanceof ApiError && err.status === 404
}

export function useWorkspaceActions() {
  const store = useWorkspaceStore()

  async function onSendMessage(payload: { content: string; mode: 'chat' | 'discuss'; attachmentIds: string[]; onFail?: () => void }) {
    if (!store.activeChannelId) return
    const channelId = store.activeChannelId
    const gen = store.getChannelGeneration(channelId)
    try {
      const sent = await channelApi.postMessage(channelId, payload.content, payload.mode, payload.attachmentIds)
      store.upsertMessageIfCurrent(channelId, sent, gen)
      const receipt = classifySendReceipt(sent)
      if (receipt === 'delivered') {
        store.pushToast(i18nText('chat.0251'), 'success')
      } else if (receipt === 'saved_design') {
        store.pushToast(i18nText('chat.0252'), 'info')
      } else {
        store.pushToast(i18nText('chat.0253'), 'info', {
          kind: 'open-agent-setup',
          labelKey: 'chat.0254',
        })
      }
    } catch (err) {
      if (isNotFound(err)) store.handleChannelGone(channelId)
      payload.onFail?.()
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0039"), 'error')
    }
  }

  async function onStopGenerating(agentId?: number) {
    if (!store.activeChannelId) return
    try {
      await channelApi.stopGenerating(store.activeChannelId, agentId)
      store.pushToast(agentId ? i18nText("common.0040") : i18nText("common.0041"), 'info')
      await store.refreshAll()
    } catch (err) {
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0042"), 'error')
    }
  }

  async function onClearChannel() {
    const channel = store.activeChannel
    if (!channel || !await confirmDialog(i18nText("common.0043", { "0": channel.name }))) return
    const channelId = channel.id
    const gen = store.getChannelGeneration(channelId)
    try {
      await channelApi.clearMessages(channelId, true)
      if (store.getChannelGeneration(channelId) !== gen) return
      store.clearChannelMessages(channelId)
      store.pushToast(i18nText("common.0044"), 'success')
    } catch (err) {
      if (isNotFound(err)) store.handleChannelGone(channelId)
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0045"), 'error')
    }
  }

  async function onDeleteChannel() {
    const channel = store.activeChannel
    if (!channel || !await confirmDialog(i18nText("common.0046", { "0": channel.name }))) return
    const channelId = channel.id
    const gen = store.getChannelGeneration(channelId)
    try {
      await channelApi.remove(channelId)
      if (store.getChannelGeneration(channelId) !== gen) return
      store.handleChannelGone(channelId)
      await store.refreshAll()
      store.pushToast(i18nText("common.0047"), 'success')
    } catch (err) {
      if (isNotFound(err)) store.handleChannelGone(channelId)
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0048"), 'error')
    }
  }

  async function onToggleMute() {
    if (!store.activeChannel) return
    const channelId = store.activeChannel.id
    const gen = store.getChannelGeneration(channelId)
    try {
      const res = await channelApi.setMute(channelId, !store.activeChannel.is_muted)
      const target = store.channels.find((c) => c.id === channelId)
      if (target && store.getChannelGeneration(channelId) === gen) target.is_muted = res.is_muted
      store.pushToast(res.is_muted ? i18nText("common.0049", { "0": res.cancelled_runs }) : i18nText("common.0050"), 'info')
    } catch (err) {
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0051"), 'error')
    }
  }

  async function onChooseOption(payload: { messageId: number; option: string; widgetId?: string | null }) {
    const channelId = store.activeChannelId
    const gen = channelId !== null ? store.getChannelGeneration(channelId) : 0
    try {
      const updated = await messageApi.choose(payload.messageId, payload.option, payload.widgetId)
      const targetId = channelId ?? updated.channel_id ?? null
      if (targetId !== null) {
        if (channelId !== null) store.upsertMessageIfCurrent(channelId, updated, gen)
        else store.upsertMessage(targetId, updated)
      }
      store.pushToast(i18nText("common.0052", { "0": payload.option }), 'success')
    } catch (err) {
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0053"), 'error')
    }
  }

  async function onDeleteMessage(messageId: number) {
    const channelId = store.activeChannelId
    const gen = channelId !== null ? store.getChannelGeneration(channelId) : 0
    try {
      await messageApi.remove(messageId)
      if (channelId !== null && store.getChannelGeneration(channelId) === gen) {
        store.removeMessage(channelId, messageId)
      }
    } catch (err) {
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0054"), 'error')
    }
  }

  async function onRetryMessage(payload: { messageId: number; agentId?: number }) {
    if (!store.activeChannelId) return
    try {
      await channelApi.retryMessage(store.activeChannelId, payload.messageId, payload.agentId)
      store.pushToast(i18nText("common.0055"), 'info')
    } catch (err) {
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0056"), 'error')
    }
  }

  function onSecretSent(msg: MessageOut) {
    if (store.activeChannelId) store.upsertMessage(store.activeChannelId, msg)
    store.pushToast(i18nText("common.0057"), 'success')
  }

  async function onRespondInteraction(payload: { id: number; action: 'approve' | 'reject' | 'continue' | 'decide'; choice_id?: string; note?: string; pin?: string }) {
    try {
      await interactionApi.respond(payload.id, payload)
      store.pushToast(i18nText("tasks.0077"), 'success')
      if (store.activeChannelId) await store.loadActiveChannelData(store.activeChannelId)
    } catch (err) {
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0058"), 'error')
    }
  }

  async function refreshContextIfCurrent(channelId: number, gen: number) {
    const ctx = await channelApi.getContext(channelId)
    if (store.activeChannelId === channelId && store.getChannelGeneration(channelId) === gen) {
      store.contextBundle = ctx
    }
  }

  async function onPinContext(payload: { content: string; kind: 'decision' | 'fact' }) {
    if (!store.activeChannelId) return
    const channelId = store.activeChannelId
    const gen = store.getChannelGeneration(channelId)
    try {
      await channelApi.pinContext(channelId, payload.content, payload.kind)
      if (store.getChannelGeneration(channelId) !== gen) return
      await refreshContextIfCurrent(channelId, gen)
      store.pushToast(i18nText("common.0059"), 'success')
    } catch (err) {
      if (isNotFound(err)) store.handleChannelGone(channelId)
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0060"), 'error')
    }
  }

  async function onPinMessage(msg: MessageOut) {
    const snippet = msg.content.trim().slice(0, 600)
    if (!snippet) return
    await onPinContext({ content: `[${msg.sender_name}] ${snippet}`, kind: 'decision' })
  }

  async function onDeleteContext(itemId: number) {
    if (!store.activeChannelId) return
    const channelId = store.activeChannelId
    const gen = store.getChannelGeneration(channelId)
    try {
      await channelApi.deleteContext(channelId, itemId)
      if (store.getChannelGeneration(channelId) !== gen) return
      await refreshContextIfCurrent(channelId, gen)
      store.pushToast(i18nText("common.0061"), 'info')
    } catch (err) {
      if (isNotFound(err)) store.handleChannelGone(channelId)
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0062"), 'error')
    }
  }

  async function onClearExpiredMuseTasks(items: Array<{ agentId: number; jobId: string }>) {
    if (!items.length) return
    let ok = 0
    for (const it of items) {
      try {
        await taskApi.controlMuseNative(it.agentId, it.jobId, 'delete')
        ok += 1
      } catch {
        // continue cleaning remaining expired tasks
      }
    }
    store.pushToast(i18nText("common.0063", { "0": ok }), 'success')
    await store.loadMuseNativeTasks()
  }

  async function reloadActiveIfCurrent(channelId: number | null, gen: number) {
    if (channelId === null) return
    if (store.activeChannelId === channelId && store.getChannelGeneration(channelId) === gen) {
      await store.loadActiveChannelData(channelId)
    }
  }

  async function onCancelTask(taskId: number) {
    const channelId = store.activeChannelId
    const gen = channelId !== null ? store.getChannelGeneration(channelId) : 0
    try {
      await taskApi.update(taskId, { status: 'cancelled' })
      store.pushToast(i18nText("common.0064", { "0": taskId }))
      await reloadActiveIfCurrent(channelId, gen)
    } catch (err) {
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0065"), 'error')
    }
  }

  async function onReassignTask(payload: { taskId: number; agentId: number }) {
    const channelId = store.activeChannelId
    const gen = channelId !== null ? store.getChannelGeneration(channelId) : 0
    try {
      await taskApi.update(payload.taskId, { assignee_agent_id: payload.agentId })
      store.pushToast(i18nText("common.0066", { "0": payload.taskId }), 'success')
      await reloadActiveIfCurrent(channelId, gen)
    } catch (err) {
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0067"), 'error')
    }
  }

  async function onControlMuseTask(payload: { agentId: number; jobId: string; action: 'pause' | 'resume' | 'run' | 'delete' }) {
    try {
      await taskApi.controlMuseNative(payload.agentId, payload.jobId, payload.action)
      store.pushToast(i18nText("common.0068"), 'success')
      await store.loadMuseNativeTasks()
    } catch (err) {
      store.pushToast(err instanceof ApiError ? err.message : i18nText("common.0069"), 'error')
    }
  }

  async function jumpToPendingApproval() {
    const first = store.pendingInteractions[0]
    if (!first) return store.pushToast(i18nText("tasks.0088"))
    await store.selectChannel(first.channel_id)
  }

  return {
    onSendMessage, onStopGenerating, onClearChannel, onDeleteChannel, onToggleMute,
    onChooseOption, onDeleteMessage, onRetryMessage, onSecretSent, onRespondInteraction,
    onPinContext, onPinMessage, onDeleteContext, onCancelTask, onReassignTask,
    onControlMuseTask, onClearExpiredMuseTasks, jumpToPendingApproval,
  }
}
