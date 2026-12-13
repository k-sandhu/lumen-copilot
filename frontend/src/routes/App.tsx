/**
 * Chat screen element for `/chat` and `/c/:sessionId` (issue #110, #380). The app shell (brand + top bar + nav
 * rail) and the auth gate now live in the LAYOUT route (`routes/router.tsx`), so
 * this is just the chat workspace that renders into the shell's main `<Outlet/>`.
 *
 * The chat slice (`ChatView`) owns its own multi-pane layout (history sidebar +
 * conversation + composer + citation viewer), each pane independently scrollable
 * inside the shell main (`min-h-0` grid cell) — frontend/AGENTS.md "Independently
 * scrollable panes". The previous bare header, theme toggle, and floating
 * NavOverlay are gone: the shell supersedes them.
 */
import { lazy, useCallback, useMemo } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { ChatView, chatAnswerPath, chatSessionPath, type SessionRoute } from '@/features/chat';
import { CHAT_WORKSPACE_PATH } from '@/features/chat/launch';
import { AssistantWorkspaceLayout } from './AssistantWorkspaceLayout';

const TaskPane = lazy(() =>
  import('@/features/tasks/EmbeddedTasks').then(({ EmbeddedTasks }) => ({
    default: EmbeddedTasks,
  })),
);

/**
 * Route element for `/chat` and `/c/:sessionId` — the chat workspace inside the app
 * shell. Binds the URL's session id to the view (#380) so a reload, bookmark, or
 * shared link reopens the same conversation.
 */
export function App() {
  const { sessionId } = useParams<{ sessionId?: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const goToSession = useCallback<SessionRoute['navigate']>(
    (id, options) => {
      const path =
        id === null
          ? CHAT_WORKSPACE_PATH
          : options?.answerId
            ? chatAnswerPath(id, options.answerId)
            : chatSessionPath(id);
      navigate(path, options?.replace ? { replace: true } : undefined);
    },
    [navigate],
  );
  const sessionRoute = useMemo<SessionRoute>(
    () => ({
      sessionId: sessionId ?? null,
      answerId: sessionId
        ? (new URLSearchParams(location.search).get('answer') ?? undefined)
        : undefined,
      visitKey: location.key,
      navigate: goToSession,
    }),
    [sessionId, location.key, location.search, goToSession],
  );
  return (
    <AssistantWorkspaceLayout Tasks={TaskPane}>
      <ErrorBoundary label="Chat">
        <ChatView sessionRoute={sessionRoute} />
      </ErrorBoundary>
    </AssistantWorkspaceLayout>
  );
}
