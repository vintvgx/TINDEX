import { useCallback } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import AsyncStorage from '@react-native-async-storage/async-storage';

export type AccountMode = 'live' | 'paper';

// Same key the old chart-only hook used, so a stored choice carries over.
// Only the default changed: Paper is the safe default — the user does not
// trade live — so a fresh install (or no stored value) starts on Paper.
const STORAGE_KEY = 'chart_account_mode_v1';
const QUERY_KEY = ['account-mode'];
const DEFAULT_MODE: AccountMode = 'paper';

async function loadMode(): Promise<AccountMode> {
  try {
    const raw = await AsyncStorage.getItem(STORAGE_KEY);
    return raw === 'live' || raw === 'paper' ? raw : DEFAULT_MODE;
  } catch {
    return DEFAULT_MODE;
  }
}

/**
 * The ONE global Paper / Live mode for the whole app — the single source of
 * truth every screen reads (Strategy, Accounts Overview, Daily Review,
 * Position, Trade Log, Dashboard, Charts bottom strip, Profile snapshot).
 * Persisted to AsyncStorage and mirrored into the React Query cache (same
 * pattern as useChartPriceSource) so every consumer re-renders on a change.
 *
 * Promoted from the old chart-only useChartAccountMode (0.8.12): the mode
 * used to drive only the Charts bottom strip while every other screen kept
 * its own hardcoded 'live' state. There is no second mode store.
 */
export function useAccountMode() {
  const qc = useQueryClient();
  const { data: mode = DEFAULT_MODE } = useQuery<AccountMode>({
    queryKey: QUERY_KEY,
    queryFn: loadMode,
    staleTime: Infinity,
  });

  const setMode = useCallback(async (next: AccountMode) => {
    qc.setQueryData(QUERY_KEY, next);
    try {
      await AsyncStorage.setItem(STORAGE_KEY, next);
    } catch {
      // Best-effort persistence — the query cache above already reflects
      // the choice for the rest of this session even if the write fails.
    }
  }, [qc]);

  return { mode, setMode };
}
