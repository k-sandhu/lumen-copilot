import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { ApiError, type Message } from '@/api';
import { forkChatSession } from '@/api/chat';
import { registerPrincipalScopedReset } from '@/lib/principalScopedState';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';
import { chatKeys } from './queries';

export interface ForkAnswerTarget {
  messageId: string;
  label: string;
}

interface ForkError {
  message: string;
  retry: boolean;
}

export function canForkAnswer(message: Message) {
  if (message.role !== 'assistant') return false;
  const finish = message.finish_reason;
  if (finish != null && finish !== 'stop' && finish !== 'ask_user') return false;
  const question = message.question;
  if (question || finish === 'ask_user') {
    return Boolean(
      question?.question.trim() && question.options.length >= 2 && question.options.length <= 4,
    );
  }
  return message.content.trim() !== '';
}

function forkError(cause: unknown): ForkError {
  const status = cause instanceof ApiError ? cause.status : 0;
  if ([401, 403, 404].includes(status)) {
    return { message: 'This answer is unavailable.', retry: false };
  }
  if (status === 409 || status === 422) {
    return {
      message: 'This answer cannot be forked. Choose another completed answer.',
      retry: false,
    };
  }
  return { message: 'Could not create the fork. Try again.', retry: true };
}

export function useForkAnswer(sessionId: string, openFork: ((id: string) => void) | undefined) {
  const queryClient = useQueryClient();
  const scope = usePrincipalAbortScope(sessionId);
  const [target, setTarget] = useState<ForkAnswerTarget>();
  const [error, setError] = useState<ForkError>();
  const [pending, setPending] = useState(false);
  const currentRequest = useRef<symbol>();

  const clear = useCallback(() => {
    currentRequest.current = undefined;
    setTarget(undefined);
    setError(undefined);
    setPending(false);
  }, []);

  useLayoutEffect(() => registerPrincipalScopedReset(clear), [clear]);

  const ask = useCallback(
    (selection: ForkAnswerTarget) => {
      if (currentRequest.current || !scope.current || scope.current.signal.aborted) return;
      setError(undefined);
      setTarget(selection);
    },
    [scope],
  );

  async function confirm() {
    const signal = scope.current?.signal;
    if (!target || !signal || signal.aborted || !openFork || currentRequest.current) return;
    const request = Symbol();
    currentRequest.current = request;
    setPending(true);
    setError(undefined);
    try {
      const session = await forkChatSession(sessionId, target.messageId, signal);
      if (signal.aborted || currentRequest.current !== request) return;
      if (
        session.fork_origin?.session_id !== sessionId ||
        session.fork_origin.message_id !== target.messageId ||
        session.id === sessionId
      ) {
        throw new Error('Fork receipt did not identify the requested answer.');
      }
      queryClient.setQueryData(chatKeys.session(session.id), session);
      void queryClient.invalidateQueries({ queryKey: chatKeys.sessions() });
      clear();
      openFork(session.id);
    } catch (cause) {
      if (!signal.aborted && currentRequest.current === request) setError(forkError(cause));
    } finally {
      if (!signal.aborted && currentRequest.current === request) {
        currentRequest.current = undefined;
        setPending(false);
      }
    }
  }

  return { target, error, pending, ask: openFork ? ask : undefined, clear, confirm };
}
