import { useMutation, useQueryClient } from '@tanstack/react-query';
import { RAILWAY_BASE_URL } from '@/lib/railway.config';

export interface RestartServerResponse {
  success: boolean;
  message?: string;
  error?: string;
}

async function callRestartServer(): Promise<RestartServerResponse> {
  const res = await fetch(`${RAILWAY_BASE_URL}/admin/restart-server`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
  });

  const data: RestartServerResponse = await res.json().catch(() => ({
    success: false,
    error: 'parse_error',
  }));

  if (!res.ok || !data.success) {
    throw new Error(data.error || res.statusText || 'Failed to restart server');
  }

  return data;
}

/**
 * Restart the test-eng backend on Railway (POST /admin/restart-server).
 * The backend calls Railway's deploymentRestart mutation with a server-side
 * token — no secret ever reaches this app. On success, invalidates the
 * services-status query so status indicators update.
 */
export function useRestartServer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: callRestartServer,
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ['services-status'] }),
  });
}
