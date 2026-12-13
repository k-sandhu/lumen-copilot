/**
 * Public surface of the chat feature slice (issue #50). Routes/other features
 * import from here, never from deep paths (frontend/AGENTS.md: no cross-feature
 * deep imports).
 */
export { ChatView, type ChatViewProps } from './components/ChatView';
export {
  CHAT_SESSION_ROUTE,
  chatAnswerPath,
  chatSessionPath,
  type SessionRoute,
} from './model/sessionRoute';
export { ModelPicker, type ModelPickerProps, useChatStore } from './controls';
export { KnowledgeModeChips, type KnowledgeMode } from './components/KnowledgeModeChips';
export {
  KnowledgeModeControl,
  type KnowledgeModeControlProps,
  type ModeAvailability,
} from './components/KnowledgeModeControl';
export { useChatStream } from './model/useChatStream';
export {
  buildRetrievalSummary,
  passageFromCitation,
  relativeTime,
  isStale,
  modelBadgeLabel,
  sourceMetadataRows,
  initialModes,
  modeAvailability,
  modesFromEffectiveScope,
  availabilityFromEffectiveScope,
  MODE_EXCLUDED_REASON,
  usedWebSearch,
  partitionCitations,
  DEFAULT_CHAT_MODES,
  WEB_DISABLED_REASON,
  type MetadataRow,
} from './model/presentation';
export {
  kindOfCitation,
  hostOf,
  isSafeHttpUrl,
  type UiCitation,
  type CitationKind,
} from './model/citation';
// NOTE (FE-9): the shared model registry is deliberately NOT re-exported here.
// It lives in `@/features/models` so eagerly-rendered shell consumers (the
// preferences default-model control) never import this barrel — importing it
// drags ChatView → lib/markdown into the entry chunk and closes a barrel cycle.
export {
  useChatSessions,
  useChatSession,
  useMessages,
  useCreateSession,
  useUpdateSession,
  useDeleteSession,
  useSendMessage,
  chatKeys,
} from './model/queries';
