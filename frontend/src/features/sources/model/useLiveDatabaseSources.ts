import { useQuery } from '@tanstack/react-query';
import { listDatabaseSources } from '@/api';

export function useLiveDatabaseSources(account: number, enabled: boolean) {
  return useQuery({
    queryKey: ['sources', 'live-databases', account],
    queryFn: async ({ signal }) => {
      const catalog = await listDatabaseSources(signal);
      if (!Array.isArray(catalog.sources)) throw new Error('Invalid database catalog.');
      return catalog;
    },
    enabled,
    retry: false,
    gcTime: 0,
    staleTime: 0,
    refetchOnMount: 'always',
    refetchOnWindowFocus: 'always',
  });
}
