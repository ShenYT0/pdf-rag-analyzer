import type { CitationItemData } from './api'

/** A message rendered in the chat UI and persisted to localStorage. */
export interface Message {
  id: string
  role: 'user' | 'assistant'
  content: string
  citations?: CitationItemData[]
  chat_id?: string
  finished: boolean
}

/** A conversation shown in the sidebar. */
export interface ChatSession {
  id: string
  title: string
  messages: Message[]
  createdAt: string
}
