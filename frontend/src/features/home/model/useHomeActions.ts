import { useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import { updatePreferences, type HomeLayout } from '@/api';
import { chatSessionPath, startDraftChat } from '@/features/chat/launch';
import { preferencesKey, usePreferences } from '@/features/preferences';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';

const DEFAULT_LAYOUT: HomeLayout = 'ask_resume';

export function useHomeLayout() {
  const preferences = usePreferences(true);
  const client = useQueryClient();
  const lifetime = usePrincipalAbortScope();
  const [requested, setRequested] = useState<HomeLayout | null | undefined>(undefined);
  const save = useMutation({
    networkMode: 'always',
    mutationFn: async (layout: HomeLayout | null) => {
      const signal = lifetime.current?.signal;
      if (!signal || signal.aborted) return;
      const saved = await updatePreferences({ home_layout: layout }, signal);
      if (!signal.aborted) client.setQueryData(preferencesKey, saved);
    },
  });
  const confirmed = preferences.data?.home_layout ?? DEFAULT_LAYOUT;

  function select(layout: HomeLayout | null) {
    setRequested(layout);
    save.mutate(layout);
  }

  return {
    layout: save.isPending ? (requested ?? DEFAULT_LAYOUT) : confirmed,
    select,
    pending: save.isPending,
    loading: preferences.isFetching,
    readError: preferences.isError,
    saveError: save.isError,
    retryRead: () => void preferences.refetch(),
    retrySave: () => {
      if (requested !== undefined) select(requested);
    },
  };
}

export function useStartQuestion() {
  const lifetime = usePrincipalAbortScope();
  const navigate = useNavigate();
  return useMutation({
    networkMode: 'always',
    mutationFn: async (question: string) => {
      const signal = lifetime.current?.signal;
      if (!signal || signal.aborted) return;
      const id = await startDraftChat(question, signal);
      if (!signal.aborted) navigate(chatSessionPath(id));
    },
  });
}
