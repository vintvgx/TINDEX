import React from 'react';
import { View, Text, ScrollView, TouchableOpacity, Pressable, StyleSheet } from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { useThemeColors } from '@/lib/useColorScheme';
import { useBriefingDaily } from '@/hooks/queries/brief/useBriefingV2';
import type { BriefingDailyPayload } from '@/common/types/briefing';

type Colors = ReturnType<typeof useThemeColors>;

const fmtPct = (pct: number) => `${pct >= 0 ? '+' : ''}${pct.toFixed(1)}%`;
const pctColor = (pct: number, colors: Colors) => (pct >= 0 ? colors.success : colors.error);

function scoreColor(score: number, colors: Colors): string {
  if (score >= 9) return colors.error;
  if (score >= 7) return colors.warning;
  if (score >= 4) return colors.accent;
  return colors.textTertiary;
}

function formatDate(iso: string): string {
  const d = new Date(`${iso}T12:00:00`);
  return Number.isNaN(d.getTime())
    ? iso
    : d.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' });
}

function isTodayEt(iso: string): boolean {
  const today = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
  }).format(new Date());
  return iso === today;
}

/** Nearest dated thing ahead: a pending checkpoint or an upcoming date. */
function nextDate(payload: BriefingDailyPayload): { date: string; label: string } | null {
  const candidates = [
    ...(payload.checkpoints ?? [])
      .filter((c) => c.status === 'pending' && c.due)
      .map((c) => ({ date: c.due, label: `${c.ticker} · ${c.label}` })),
    ...(payload.upcoming ?? [])
      .filter((u) => u.date)
      .map((u) => ({ date: u.date!, label: u.ticker ? `${u.ticker} · ${u.label}` : u.label })),
  ].sort((a, b) => a.date.localeCompare(b.date));
  return candidates[0] ?? null;
}

/**
 * Dynamic card "Your Book" view (Briefing v2, 0.8.16): the holdings Daily
 * at a glance — portfolio value + $100K progress, the top attention item,
 * the next dated checkpoint, and the day's biggest holding movers.
 * Replaces the retired options-plays brief. Tapping anywhere opens the
 * full Your Book screen (ORB pager page); pre-first-Daily it says so
 * plainly instead of showing stale picks.
 */
export function DynamicBriefView({ onOpenBrief }: { onOpenBrief: () => void }) {
  const colors = useThemeColors();
  const daily = useBriefingDaily();
  const payload = daily.data?.payload;
  const portfolio = payload?.portfolio ?? {};
  const goalPct = portfolio.goal_progress_pct
    ?? (portfolio.value && portfolio.goal_target
      ? (portfolio.value / portfolio.goal_target) * 100 : undefined);
  const attention = payload?.attention ?? [];
  const top = attention[0];
  const next = payload ? nextDate(payload) : null;
  const movers = [...(payload?.holdings ?? [])]
    .filter((h) => h.day_change_pct != null)
    .sort((a, b) => Math.abs(b.day_change_pct!) - Math.abs(a.day_change_pct!))
    .slice(0, 3);

  return (
    <ScrollView
      style={{ flex: 1 }}
      contentContainerStyle={{ flexGrow: 1 }}
      showsVerticalScrollIndicator={false}
      nestedScrollEnabled
    >
      <Pressable onPress={onOpenBrief} style={{ flexGrow: 1, padding: 14, paddingBottom: 26 }}>
        <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
          <Text style={[styles.mono, { fontSize: 10, letterSpacing: 2, color: colors.textTertiary }]}>
            YOUR BOOK
            {daily.data
              ? ` · ${isTodayEt(daily.data.date) ? formatDate(daily.data.date).toUpperCase() : `LATEST DAILY ${formatDate(daily.data.date).toUpperCase()}`}`
              : ''}
          </Text>
          <View style={{ flex: 1 }} />
          <TouchableOpacity onPress={onOpenBrief} hitSlop={8} style={{ flexDirection: 'row', alignItems: 'center', gap: 4 }}>
            <Text style={[styles.mono, { fontSize: 10, fontWeight: '700', color: colors.accent }]}>
              OPEN FULL
            </Text>
            <Ionicons name="chevron-forward" size={14} color={colors.accent} />
          </TouchableOpacity>
        </View>

        {daily.isLoading && !daily.data ? (
          // Quiet placeholder bars (first load only), not a loading message.
          <View style={{ marginTop: 14, gap: 10 }}>
            {[0.5, 0.9, 0.75, 0.85].map((w, i) => (
              <View key={i} style={{ height: 12, width: `${w * 100}%`, borderRadius: 4, backgroundColor: colors.surfaceSecondary }} />
            ))}
          </View>
        ) : daily.error && !daily.data ? (
          <TouchableOpacity onPress={() => daily.refetch()} style={{ marginTop: 16 }}>
            <Text style={{ color: colors.textTertiary, fontSize: 13, lineHeight: 19 }}>
              Couldn't load Your Book — tap to retry.
            </Text>
          </TouchableOpacity>
        ) : !payload ? (
          <View style={{ marginTop: 16, gap: 8 }}>
            <Text style={{ color: colors.text, fontSize: 15, fontWeight: '700', lineHeight: 20 }}>
              Your Book starts with tomorrow's Daily.
            </Text>
            <Text style={{ color: colors.textSecondary, fontSize: 12.5, lineHeight: 18 }}>
              Holdings, Swap Watch, and thesis checkpoints — published weekday
              mornings. News scoring 7+ on your names pushes the moment it lands.
            </Text>
          </View>
        ) : (
          <>
            {portfolio.value != null && (
              <View style={{ flexDirection: 'row', alignItems: 'baseline', gap: 10, marginTop: 12 }}>
                <Text style={[styles.mono, { fontSize: 26, fontWeight: '800', color: colors.text }]}>
                  ${portfolio.value.toLocaleString(undefined, { maximumFractionDigits: 0 })}
                </Text>
                {portfolio.day_change_pct != null && (
                  <Text style={[styles.mono, { fontSize: 13, fontWeight: '700', color: pctColor(portfolio.day_change_pct, colors) }]}>
                    {fmtPct(portfolio.day_change_pct)} today
                  </Text>
                )}
              </View>
            )}
            {goalPct != null && (
              <View style={{ marginTop: 10, gap: 5 }}>
                <View style={[styles.goalTrack, { backgroundColor: colors.border }]}>
                  <View style={[styles.goalFill, {
                    backgroundColor: colors.accent,
                    width: `${Math.max(0, Math.min(100, goalPct))}%`,
                  }]} />
                </View>
                <Text style={[styles.mono, { fontSize: 9.5, color: colors.textTertiary }]}>
                  {goalPct.toFixed(0)}% OF ${((portfolio.goal_target ?? 100000) / 1000).toFixed(0)}K BY END OF 2027
                </Text>
              </View>
            )}

            <Text style={[styles.mono, styles.sectionLabel, { color: colors.textTertiary }]}>
              NEEDS YOUR ATTENTION
            </Text>
            {top ? (
              <View style={[styles.row, { borderColor: colors.border }]}>
                <View style={styles.line}>
                  <Text style={[styles.mono, { fontSize: 12, fontWeight: '800', color: colors.text }]}>
                    {top.ticker}
                  </Text>
                  {top.kind === 'price_move' && (
                    <View style={[styles.badge, { borderColor: colors.warning + '66', backgroundColor: colors.warning + '1F' }]}>
                      <Text style={[styles.mono, { fontSize: 9, fontWeight: '800', color: colors.warning }]}>
                        PRICE MOVE
                      </Text>
                    </View>
                  )}
                  {top.score != null && (
                    <View style={[styles.badge, {
                      borderColor: scoreColor(top.score, colors) + '66',
                      backgroundColor: scoreColor(top.score, colors) + '1F',
                    }]}>
                      <Text style={[styles.mono, { fontSize: 9, fontWeight: '800', color: scoreColor(top.score, colors) }]}>
                        {top.score}/10
                      </Text>
                    </View>
                  )}
                  {attention.length > 1 && (
                    <Text style={[styles.mono, { fontSize: 9.5, color: colors.textTertiary }]}>
                      +{attention.length - 1} more
                    </Text>
                  )}
                </View>
                <Text style={{ fontSize: 12.5, color: colors.text, marginTop: 5, lineHeight: 17 }} numberOfLines={2}>
                  {top.headline}
                </Text>
              </View>
            ) : (
              <Text style={{ fontSize: 12.5, color: colors.textSecondary, marginTop: 2 }}>
                Nothing needs your attention.
              </Text>
            )}

            {next && (
              <>
                <Text style={[styles.mono, styles.sectionLabel, { color: colors.textTertiary }]}>
                  NEXT UP
                </Text>
                <View style={styles.line}>
                  <Text style={[styles.mono, { fontSize: 10.5, fontWeight: '700', color: colors.accent }]}>
                    {formatDate(next.date)}
                  </Text>
                  <Text style={{ flex: 1, fontSize: 12, color: colors.text }} numberOfLines={1}>
                    {next.label}
                  </Text>
                </View>
              </>
            )}

            {movers.length > 0 && (
              <>
                <Text style={[styles.mono, styles.sectionLabel, { color: colors.textTertiary }]}>
                  BIGGEST MOVERS
                </Text>
                {movers.map((h) => (
                  <View key={h.ticker} style={[styles.row, styles.line, { borderColor: colors.border }]}>
                    <Text style={[styles.mono, { fontSize: 12, fontWeight: '800', color: colors.text }]}>
                      {h.ticker}
                    </Text>
                    {h.price != null && (
                      <Text style={[styles.mono, { fontSize: 11, color: colors.textSecondary }]}>
                        ${h.price.toFixed(2)}
                      </Text>
                    )}
                    <View style={{ flex: 1 }} />
                    <Text style={[styles.mono, { fontSize: 12, fontWeight: '700', color: pctColor(h.day_change_pct!, colors) }]}>
                      {fmtPct(h.day_change_pct!)}
                    </Text>
                  </View>
                ))}
              </>
            )}
          </>
        )}
      </Pressable>
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  mono: { fontFamily: 'Menlo' },
  sectionLabel: { fontSize: 10, letterSpacing: 1.5, marginTop: 18, marginBottom: 6 },
  row: {
    paddingVertical: 10,
    borderBottomWidth: StyleSheet.hairlineWidth,
  },
  line: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  badge: {
    paddingHorizontal: 6,
    paddingVertical: 2,
    borderRadius: 5,
    borderWidth: 1,
  },
  goalTrack: { height: 5, borderRadius: 3, overflow: 'hidden' },
  goalFill: { height: '100%', borderRadius: 3 },
});
