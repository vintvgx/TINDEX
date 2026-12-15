import { useMutation, useQueryClient } from '@tanstack/react-query';
import { RAILWAY_BASE_URL } from '@/lib/railway.config';
import { getAuthHeaders } from '@/common/utils/api/getAuthHeaders';
import { isSimId, simUpdateExits } from '@/lib/devSim/simPositions';
import type { TpRungInput } from '@/hooks/queries/strategy/useStrategyLivePrice';

interface UpdateStrategyExitsPayload {
  strategy_id: string;
  hard_stop?: number;
  tp1?: number;
  tp2?: number;
  /** "Advanced" per-level contract counts — how many of the remaining
   *  position to sell at that level, replacing the profile's fixed close
   *  percentage. sl_qty is a one-time partial: it leaves whatever's left
   *  running unprotected rather than re-firing on the same breach. */
  sl_qty?: number;
  tp1_qty?: number;
  tp2_qty?: number;
  /** Stop type — null switches to Hard Stop, 5/10/15 arms the matching
   *  grace-timer window (see exit_manager.py's sl_grace_* fields). */
  sl_grace_minutes?: number | null;
  /** How the runner is managed post-TP1 for the rest of THIS open trade —
   *  independent of the profile's default (see exit_manager.py's
   *  apply_overrides). */
  runner_mode?: 'trail' | 'be_hold' | 'none';
  /** On/off switch for cascade partial-sells for the rest of this trade.
   *  Never overrides the qty_remaining > 1 exemption — a 1-contract runner
   *  stays cascade-exempt regardless of this flag. */
  cascade_enabled?: boolean;
  runner_hold_eod?: boolean;
  /** Whether the hard stop-loss / TP1+TP2 exits are active for this trade —
   *  lets a runner run its course (or hold into close) mid-trade. Re-enabling
   *  either requires a real price in this same call (hard_stop/tp1 above)
   *  unless one's already set — see ExitManager.apply_overrides. */
  sl_enabled?: boolean;
  tp_enabled?: boolean;
  /** On/off for the absolute worst-case floor under the SL grace timer —
   *  off lets a position (e.g. a swing) hold through a drop past the floor
   *  price instead of being force-closed there. No-op if this trade's
   *  profile never defined a floor. See exit_manager.py's apply_overrides. */
  sl_floor_enabled?: boolean;
  /** Overrides the floor's actual PRICE (as opposed to sl_floor_enabled,
   *  which only toggles it on/off) — lets the user pick their own
   *  worst-case sell price instead of the profile's %-derived default. */
  sl_outer_floor?: number;
  /** Post-TP1 breakeven grace in seconds (0 = off, max 120) — how long a
   *  breakeven-stop breach waits for recovery before selling. The floor and
   *  the pre-TP1 stop price still sell immediately. */
  be_grace_seconds?: number;
  /** Cancel a running breakeven-grace countdown and hold the position. The
   *  breakeven stop stays armed: still below it on the next confirmed tick
   *  starts a fresh window. */
  cancel_be_grace?: boolean;
  /** The FULL list of user TP lines (chart / Edit card) — the server
   *  validates, reserves qty and carves the first line out of TP1. */
  tp_rungs?: TpRungInput[];
  /** Conversion-time delta evidence for an engine TP1/TP2 premium that was
   *  converted from a stock price with real greeks (provenance only;
   *  absent for direct premium edits). */
  tp1_conversion_delta?: number | null;
  tp1_conversion_delta_source?: string | null;
  tp2_conversion_delta?: number | null;
  tp2_conversion_delta_source?: string | null;
  /** Chart stop set by stock price (inline exit lines §4): a number sets or
   *  moves it, null clears it. Fires on 1m underlying closes, no delta. */
  sl_stock_price?: number | null;
}

export function useUpdateStrategyExits() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ strategy_id, ...body }: UpdateStrategyExitsPayload) => {
      if (isSimId(strategy_id)) return simUpdateExits(strategy_id, body as Record<string, unknown>);  // dev simulator
      const resp = await fetch(`${RAILWAY_BASE_URL}/strategy/configs/${strategy_id}/exits`, {
        method: 'PATCH',
        headers: await getAuthHeaders(),
        body: JSON.stringify(body),
      });
      const json = await resp.json().catch(() => ({}));
      if (!resp.ok || json.status !== 'ok') throw new Error(json.message ?? `Request failed (${resp.status})`);
      return json;
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: ['strategy-positions'] }),
  });
}
