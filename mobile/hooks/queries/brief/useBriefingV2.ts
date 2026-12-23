import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { RAILWAY_BASE_URL } from '@/lib/railway.config';
import type {
  BriefingDaily,
  BriefingNewsItem,
  BriefingSettings,
  GoalBalanceUpdate,
  GoalBalances,
  TrackedName,
  TrackedNameKind,
} from '@/common/types/briefing';

/** Briefing v2 ("Your Book") API — /briefing/* (0.8.16). */

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${RAILWAY_BASE_URL}${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
  });
  const json = await resp.json().catch(() => ({}));
  if (!resp.ok || !json.success) {
    throw new Error(json.error ?? `Request failed (${resp.status})`);
  }
  return json.data;
}

export function useBriefingDaily() {
  return useQuery<BriefingDaily | null>({
    queryKey: ['briefing-daily'],
    queryFn: () => request('/briefing/daily'),
    staleTime: 60 * 1000,
    retry: 1,
  });
}

export function useBriefingNews(limit = 50) {
  return useQuery<BriefingNewsItem[]>({
    queryKey: ['briefing-news', limit],
    queryFn: () => request(`/briefing/news?limit=${limit}`),
    staleTime: 30 * 1000,
    refetchInterval: 60 * 1000,
    retry: 1,
  });
}

export function useBriefingSettings() {
  return useQuery<BriefingSettings>({
    queryKey: ['briefing-settings'],
    queryFn: () => request('/briefing/settings'),
    staleTime: 60 * 1000,
    retry: 1,
  });
}

export function useTrackedNames() {
  return useQuery<TrackedName[]>({
    queryKey: ['briefing-tracked-names'],
    queryFn: () => request('/briefing/tracked-names'),
    staleTime: 60 * 1000,
    retry: 1,
  });
}

export function useUpdateBriefingSettings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (patch: Partial<BriefingSettings>) =>
      request<BriefingSettings>('/briefing/settings', {
        method: 'PUT',
        body: JSON.stringify(patch),
      }),
    onSuccess: (settings) => {
      queryClient.setQueryData(['briefing-settings'], settings);
    },
  });
}

export function useAddTrackedName() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (name: {
      ticker: string;
      kind: TrackedNameKind;
      replaces_ticker?: string;
      reasoning?: string;
      start_price?: number;
      start_date?: string;
    }) =>
      request<TrackedName>('/briefing/tracked-names', {
        method: 'POST',
        body: JSON.stringify(name),
      }),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ['briefing-tracked-names'] }),
  });
}

export function useRemoveTrackedName() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ ticker, kind }: { ticker: string; kind: TrackedNameKind }) =>
      request(`/briefing/tracked-names/${ticker}?kind=${kind}`, {
        method: 'DELETE',
      }),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ['briefing-tracked-names'] }),
  });
}

export function useGoalBalances() {
  return useQuery<GoalBalances>({
    queryKey: ['briefing-goal-balances'],
    queryFn: () => request('/briefing/goal-balances'),
    staleTime: 60 * 1000,
    retry: 1,
  });
}

export function useUpdateGoalBalances() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (accounts: GoalBalanceUpdate[]) =>
      request<GoalBalances>('/briefing/goal-balances', {
        method: 'PUT',
        body: JSON.stringify({ accounts }),
      }),
    onSuccess: (balances) => {
      queryClient.setQueryData(['briefing-goal-balances'], balances);
    },
  });
}
