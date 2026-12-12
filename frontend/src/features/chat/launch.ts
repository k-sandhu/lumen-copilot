import { createChatSession } from '@/api';
import { useChatStore } from './model/chatStore';

/** Create a fresh chat and transfer a draft without changing an existing conversation. */
export async function startDraftChat(question: string, signal: AbortSignal): Promise<string> {
  const session = await createChatSession({}, signal);
  signal.throwIfAborted();
  useChatStore.getState().setDraft(session.id, question);
  return session.id;
}

export { CHAT_WORKSPACE_PATH, chatSessionPath } from './model/sessionRoute';
