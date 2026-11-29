import type { CitationItemData } from '@/types/api'
import type { ChatSession, Message } from '@/types/chat'

const STORAGE_KEY = 'pdf-rag-analyzer:chat-state-v1'
const STORAGE_VERSION = 1
// Keep localStorage bounded. Older conversations are dropped from storage
// first; the in-memory list is unaffected during the current session.
const MAX_STORED_SESSIONS = 50
const INTERRUPTED_SUFFIX = '\n\n⏹️ Response interrupted by a page reload.'

interface PersistedState {
  version: number
  activeSessionId: string | null
  sessions: ChatSession[]
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function restoreCitations(value: unknown): CitationItemData[] | undefined {
  if (!Array.isArray(value)) return undefined

  const citations = value.filter((item): item is CitationItemData => {
    if (!isRecord(item)) return false
    return (
      typeof item.chunk_id === 'string' &&
      typeof item.content === 'string' &&
      typeof item.score === 'number'
    )
  })

  return citations.length > 0 ? citations : undefined
}

function restoreMessage(value: unknown): Message | null {
  if (!isRecord(value)) return null
  if (
    typeof value.id !== 'string' ||
    (value.role !== 'user' && value.role !== 'assistant') ||
    typeof value.content !== 'string' ||
    typeof value.finished !== 'boolean'
  ) {
    return null
  }

  let content = value.content
  let finished = value.finished

  // The page may have been refreshed while a response was streaming.
  // Drop an empty placeholder, or finalize the partial answer so the UI
  // does not show "Thinking..." forever after restore.
  if (value.role === 'assistant' && !finished) {
    if (!content.trim()) return null
    finished = true
    content += INTERRUPTED_SUFFIX
  }

  const message: Message = {
    id: value.id,
    role: value.role,
    content,
    finished,
  }

  const citations = restoreCitations(value.citations)
  if (citations) message.citations = citations
  if (typeof value.chat_id === 'string') message.chat_id = value.chat_id
  return message
}

function restoreSession(value: unknown): ChatSession | null {
  if (!isRecord(value)) return null
  if (
    typeof value.id !== 'string' ||
    typeof value.title !== 'string' ||
    typeof value.createdAt !== 'string' ||
    !Array.isArray(value.messages)
  ) {
    return null
  }

  const messages = value.messages
    .map(restoreMessage)
    .filter((message): message is Message => message !== null)

  if (messages.length === 0) return null

  return {
    id: value.id,
    title: value.title,
    messages,
    createdAt: value.createdAt,
  }
}

/** Restore conversations persisted by a previous visit. */
export function loadChatState(): { sessions: ChatSession[]; activeSessionId: string | null } {
  const empty = { sessions: [] as ChatSession[], activeSessionId: null }

  if (typeof window === 'undefined') return empty

  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return empty

    const parsed: unknown = JSON.parse(raw)
    if (
      !isRecord(parsed) ||
      parsed.version !== STORAGE_VERSION ||
      !Array.isArray(parsed.sessions)
    ) {
      return empty
    }

    const sessions = parsed.sessions
      .map(restoreSession)
      .filter((session): session is ChatSession => session !== null)
      .slice(-MAX_STORED_SESSIONS)

    const activeSessionId =
      typeof parsed.activeSessionId === 'string' &&
      sessions.some((session) => session.id === parsed.activeSessionId)
        ? parsed.activeSessionId
        : null

    return { sessions, activeSessionId }
  } catch (err) {
    console.warn('Failed to restore chat history from localStorage', err)
    return empty
  }
}

function writeState(state: PersistedState): boolean {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state))
    return true
  } catch {
    return false
  }
}

/** Persist conversations and the currently selected chat. */
export function saveChatState(sessions: ChatSession[], activeSessionId: string | null): void {
  if (typeof window === 'undefined') return
  if (sessions.length === 0) {
    clearStoredChatState()
    return
  }

  const boundedSessions = sessions.slice(-MAX_STORED_SESSIONS)
  const state: PersistedState = {
    version: STORAGE_VERSION,
    activeSessionId,
    sessions: boundedSessions,
  }

  if (writeState(state)) return

  // localStorage is usually ~5 MB. If full citation texts exceed the quota,
  // retry without citations so messages themselves are still preserved.
  try {
    const withoutCitations = boundedSessions.slice(-20).map((session) => ({
      ...session,
      messages: session.messages.map((message) => {
        const copy: Message = {
          id: message.id,
          role: message.role,
          content: message.content,
          finished: message.finished,
        }
        if (message.chat_id) copy.chat_id = message.chat_id
        return copy
      }),
    }))

    if (writeState({ ...state, sessions: withoutCitations })) return
  } catch (err) {
    console.warn('Failed to trim chat history before saving', err)
  }

  console.warn('Chat history could not be saved to localStorage (quota exceeded)')
}

/** Remove all persisted conversations (used by "Clear All Data"). */
export function clearStoredChatState(): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.removeItem(STORAGE_KEY)
  } catch (err) {
    console.warn('Failed to clear stored chat history', err)
  }
}
