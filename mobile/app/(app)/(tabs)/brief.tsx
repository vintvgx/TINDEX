import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  View, Text, ScrollView, SafeAreaView, TouchableOpacity, ActivityIndicator,
  StyleSheet, RefreshControl, TextInput, Linking, Alert,
} from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { router, useLocalSearchParams } from 'expo-router';
import { useThemeColors } from '@/lib/useColorScheme';
import {
  useAddTrackedName, useBriefingDaily, useBriefingNews, useBriefingSettings,
  useGoalBalances, useRemoveTrackedName, useTrackedNames,
  useUpdateBriefingSettings, useUpdateGoalBalances,
} from '@/hooks/queries/brief/useBriefingV2';
import type {
  BriefingCheckpoint, BriefingDailyItem, BriefingHolding, BriefingNewsItem,
  BriefingSwapWatch, GoalAccount, GoalBalances, GoalBalanceUpdate, TrackedNameKind,
} from '@/common/types/briefing';

interface Props {
  /** True inside the ORB tab's pager — hides the back arrow and title. */
  embedded?: boolean;
}

type BriefingView = 'daily' | 'news' | 'settings';
const VIEWS: { key: BriefingView; label: string }[] = [
  { key: 'daily', label: 'Daily' },
  { key: 'news', label: 'News' },
  { key: 'settings', label: 'Settings' },
];

/**
 * Briefing v2 "Your Book" (0.8.16) — holdings Daily + pertinence-scored
 * news + Swap Watch, replacing the retired options-plays morning brief.
 * News scoring >= threshold pushes immediately; below it, the story is
 * a note in the next Daily. Push taps deep-link here with
 * ?briefing_section=news (NotificationNavigationService).
 */
export default function BriefingScreen({ embedded = false }: Props) {
  const colors = useThemeColors();
  // Deep-link params arrive on the ORB route when embedded (the pager
  // consumes `section`; these two are ours) or on the brief route when
  // standalone. Consume exactly once, then strip them — otherwise they
  // linger in route params and a later identical push (section=news again)
  // wouldn't re-fire the effect, and refocusing the tab would re-apply a
  // stale target.
  const params = useLocalSearchParams<{
    briefing_section?: string; briefing_item_id?: string;
  }>();
  const [view, setView] = useState<BriefingView>('daily');
  const [refreshing, setRefreshing] = useState(false);
  const [highlightId, setHighlightId] = useState<string | null>(null);
  const scrollRef = useRef<ScrollView>(null);

  const daily = useBriefingDaily();
  const goalBalances = useGoalBalances();
  const news = useBriefingNews();
  const settings = useBriefingSettings();
  const tracked = useTrackedNames();

  useEffect(() => {
    const section = params.briefing_section;
    const itemId = params.briefing_item_id;
    if (!section && !itemId) return;
    if (section === 'daily' || section === 'news' || section === 'settings') {
      setView(section);
      if (section === 'daily') {
        // Daily push lands on the Daily view top.
        requestAnimationFrame(() =>
          scrollRef.current?.scrollTo({ y: 0, animated: false }));
      }
    }
    if (itemId) {
      setView('news');
      setHighlightId(itemId);
      // The pushed item was just ingested; the cached feed may predate it.
      news.refetch();
    }
    router.setParams({ briefing_section: undefined, briefing_item_id: undefined });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params.briefing_section, params.briefing_item_id]);

  const onRefresh = useCallback(async () => {
    setRefreshing(true);
    try {
      await Promise.allSettled([
        daily.refetch(), goalBalances.refetch(), news.refetch(), settings.refetch(), tracked.refetch(),
      ]);
    } finally {
      setRefreshing(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <SafeAreaView style={{ flex: 1, backgroundColor: colors.background }}>
      {!embedded && (
        <View style={[styles.header, { borderBottomColor: colors.border }]}>
          <TouchableOpacity onPress={() => router.back()} hitSlop={12}>
            <Ionicons name="arrow-back" size={22} color={colors.text} />
          </TouchableOpacity>
          <Text style={[styles.title, { color: colors.text }]}>Your Book</Text>
          <View style={{ width: 22 }} />
        </View>
      )}

      {/* Header C underline sub-tabs (Kareem's pick, Dec 14): smaller and
          right-aligned under the ORB pager's underline tabs — one
          typographic system instead of two stacked pill menus. */}
      <View style={styles.subTabs}>
        {VIEWS.map(v => (
          <TouchableOpacity
            key={v.key}
            onPress={() => setView(v.key)}
            accessibilityRole="tab"
            accessibilityState={{ selected: view === v.key }}
            style={[styles.subTab, {
              borderBottomColor: view === v.key ? colors.accent : 'transparent',
            }]}
          >
            <Text style={{
              color: view === v.key ? colors.text : colors.textTertiary,
              fontWeight: view === v.key ? '700' : '600', fontSize: 12.5,
            }}>
              {v.label}
            </Text>
          </TouchableOpacity>
        ))}
      </View>

      <ScrollView
        ref={scrollRef}
        contentContainerStyle={styles.content}
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={onRefresh} tintColor={colors.accent} />}
      >
        {view === 'daily' && (
          <DailyView colors={colors} daily={daily} tracked={tracked} goalBalances={goalBalances} />
        )}
        {view === 'news' && (
          <NewsView colors={colors} news={news} highlightId={highlightId}
            scrollRef={scrollRef} onHighlightDone={() => setHighlightId(null)} />
        )}
        {view === 'settings' && (
          <SettingsView colors={colors} settings={settings} tracked={tracked} daily={daily} />
        )}
        <View style={{ height: 60 }} />
      </ScrollView>
    </SafeAreaView>
  );
}

// ── Daily ───────────────────────────────────────────────────────────────────

function DailyView({ colors, daily, tracked, goalBalances }: any) {
  const [showAllHoldings, setShowAllHoldings] = useState(false);
  const [showAllNotes, setShowAllNotes] = useState(false);
  const payload = daily.data?.payload;
  const swapFromTracked: BriefingSwapWatch[] = useMemo(() => {
    const rows = tracked.data ?? [];
    const holdingByTicker = new Map<string, any>(
      rows.filter((t: any) => t.kind === 'holding')
        .map((t: any) => [t.ticker, t]),
    );
    return rows
      .filter((t: any) => t.kind === 'swap_candidate')
      .map((t: any) => {
        const holding = holdingByTicker.get(t.replaces_ticker);
        return {
          holding_ticker: t.replaces_ticker ?? '—',
          candidate_ticker: t.ticker,
          reasoning: t.reasoning ?? undefined,
          start_date: t.start_date ?? holding?.start_date ?? undefined,
          holding_start_price: holding?.start_price ?? undefined,
          candidate_start_price: t.start_price ?? undefined,
        };
      });
  }, [tracked.data]);
  const swapWatch: BriefingSwapWatch[] =
    payload?.swap_watch?.length ? payload.swap_watch : swapFromTracked;

  if (daily.isLoading && !daily.data) {
    return <Loading colors={colors} text="Loading your Daily…" />;
  }
  if (daily.error && !daily.data) {
    return <Empty colors={colors} icon="cloud-offline-outline"
      text={`Couldn't load the Daily: ${(daily.error as Error).message}`} />;
  }

  const portfolio = payload?.portfolio ?? {};

  return (
    <View style={{ gap: 14 }}>
      <RoadTo100kCard colors={colors} query={goalBalances} />
      {!payload ? (
        <Empty colors={colors} icon="sunny-outline"
          text="No Daily yet. The first one publishes on the next weekday morning — holdings, Swap Watch, and what needs your attention. News scoring 7+ still pushes the moment it lands." />
      ) : (
        <>
          {/* Latest Daily, clearly dated — never dressed as live. */}
          <View style={[styles.card, { backgroundColor: colors.surface, borderColor: colors.border }]}>
            <Text style={[styles.cardLabel, { color: colors.textSecondary }]}>
              Your Book · {formatDate(daily.data.date)}
              {isTodayEt(daily.data.date) ? '' : ' · latest Daily'}
            </Text>
            {portfolio.value != null && (
              <Text style={[styles.portfolioValue, { color: colors.text }]}>
                ${portfolio.value.toLocaleString(undefined, { maximumFractionDigits: 0 })}
                {portfolio.day_change_pct != null && (
                  <Text style={{ color: pctColor(portfolio.day_change_pct, colors), fontSize: 15 }}>
                    {'  '}{fmtPct(portfolio.day_change_pct)} today
                  </Text>
                )}
              </Text>
            )}
            {portfolio.pacing && (
              <Text style={[styles.small, { color: colors.textSecondary }]}>
                {[
                  portfolio.pacing.needed_per_month != null
                    ? `Need ${fmtMoney(portfolio.pacing.needed_per_month)}/mo from here` : null,
                  portfolio.pacing.contributions_per_month != null
                    ? `contributions cover ${fmtMoney(portfolio.pacing.contributions_per_month)}` : null,
                  portfolio.pacing.market_owes != null
                    ? `the market owes ${fmtMoney(portfolio.pacing.market_owes)}/mo` : null,
                ].filter(Boolean).join(' · ')}
              </Text>
            )}
            {payload.macro ? (
              <Text style={[styles.small, { color: colors.textSecondary }]}>{payload.macro}</Text>
            ) : null}
          </View>

          {payload.attention.length > 0 && (
            <Section colors={colors} title="Needs your attention">
              {payload.attention.map((item: BriefingDailyItem, i: number) => (
                <DailyItemRow key={i} colors={colors} item={item} />
              ))}
            </Section>
          )}

          <Section colors={colors} title="Holdings">
            <Text style={[styles.small, { color: colors.textTertiary }]}>{VERDICT_LEGEND}</Text>
            {payload.holdings.length === 0 ? (
              <Text style={[styles.small, { color: colors.textSecondary }]}>No holdings in this Daily.</Text>
            ) : (showAllHoldings ? payload.holdings : payload.holdings.slice(0, 5)).map((h: BriefingHolding) => (
              <View key={h.ticker} style={[styles.rowCard, { backgroundColor: colors.surface, borderColor: colors.border }]}>
                <View style={styles.rowBetween}>
                  <View style={styles.tickerRow}>
                    <Text style={[styles.ticker, { color: colors.text }]}>{h.ticker}</Text>
                    {h.thesis_status ? <ThesisChip colors={colors} status={h.thesis_status} /> : null}
                  </View>
                  <VerdictChip colors={colors} verdict={h.verdict} confluence={h.confluence} />
                </View>
                <View style={styles.rowBetween}>
                  <AvgPriceLine colors={colors} avgCost={h.avg_cost} price={h.price} />
                  <DirectionText colors={colors} holding={h} />
                </View>
                {h.why ? (
                  <Text style={[styles.small, { color: colors.textSecondary }]}>{h.why}</Text>
                ) : null}
                {h.note && h.note !== h.why ? (
                  <Text style={[styles.small, { color: colors.textSecondary }]}>{h.note}</Text>
                ) : null}
              </View>
            ))}
            {payload.holdings.length > 5 && (
              <ShowAllToggle colors={colors} expanded={showAllHoldings}
                total={payload.holdings.length} noun="holdings"
                onPress={() => setShowAllHoldings(v => !v)} />
            )}
          </Section>
        </>
      )}

      {swapWatch.length > 0 && (
        <Section colors={colors} title="Swap Watch">
          <Text style={[styles.small, { color: colors.textTertiary }]}>
            Replacement candidates tracked alongside your holdings. Evidence, not sell orders.
          </Text>
          {swapWatch.map((s, i) => (
            <View key={i} style={[styles.rowCard, { backgroundColor: colors.surface, borderColor: colors.border }]}>
              <View style={styles.rowBetween}>
                <View style={styles.tickerRow}>
                  <Text style={[styles.ticker, { color: colors.text }]}>
                    {s.holding_ticker} <Text style={{ color: colors.accent }}>→</Text> {s.candidate_ticker}
                  </Text>
                  <VerdictChip colors={colors} verdict={s.verdict} confluence={s.confluence} />
                </View>
                {(s.holding_day_change_pct != null || s.candidate_day_change_pct != null) && (
                  <Text style={[styles.small, { color: colors.textSecondary }]}>
                    {s.holding_day_change_pct != null && (
                      <Text style={{ color: pctColor(s.holding_day_change_pct, colors) }}>
                        {fmtPct(s.holding_day_change_pct)}
                      </Text>
                    )}
                    {' vs '}
                    {s.candidate_day_change_pct != null && (
                      <Text style={{ color: pctColor(s.candidate_day_change_pct, colors) }}>
                        {fmtPct(s.candidate_day_change_pct)}
                      </Text>
                    )}
                  </Text>
                )}
              </View>
              {(s.holding_since_start_pct != null
                || s.candidate_since_start_pct != null) && (
                <SinceStartRow colors={colors} swap={s} />
              )}
              {s.why ? (
                <Text style={[styles.small, { color: colors.textSecondary }]}>{s.why}</Text>
              ) : null}
              {s.reasoning && s.reasoning !== s.why ? (
                <Text style={[styles.small, { color: colors.textSecondary }]}>{s.reasoning}</Text>
              ) : null}
              {s.caveat ? (
                <Text style={[styles.small, { color: colors.warning }]}>{s.caveat}</Text>
              ) : null}
            </View>
          ))}
        </Section>
      )}

      {payload?.checkpoints && payload.checkpoints.length > 0 && (
        <Section colors={colors} title="Thesis checkpoints">
          {payload.checkpoints.map((c: BriefingCheckpoint, i: number) => (
            <View key={i} style={[styles.rowCard, { backgroundColor: colors.surface, borderColor: colors.border }]}>
              <View style={styles.rowBetween}>
                <Text style={[styles.ticker, { color: colors.text }]}>{c.ticker}</Text>
                <CheckpointChip colors={colors} status={c.status} />
              </View>
              <Text style={[styles.headline, { color: colors.text }]}>{c.label}</Text>
              <Text style={[styles.small, { color: colors.textTertiary }]}>
                Due {formatDate(c.due)}
              </Text>
              {c.note ? (
                <Text style={[styles.small, { color: colors.textSecondary }]}>{c.note}</Text>
              ) : null}
            </View>
          ))}
        </Section>
      )}

      {payload && payload.upcoming.length > 0 && (
        <Section colors={colors} title="Coming up">
          {payload.upcoming.map((u: any, i: number) => (
            <View key={i} style={styles.upcomingRow}>
              <Text style={[styles.upcomingDate, { color: colors.accent }]}>
                {u.date ? formatDate(u.date) : '—'}
              </Text>
              <Text style={[styles.small, { color: colors.text, flex: 1 }]}>
                {u.ticker ? `${u.ticker} · ` : ''}{u.label}
              </Text>
            </View>
          ))}
        </Section>
      )}

      {payload && payload.notes.length > 0 && (
        <Section colors={colors} title="Notes">
          {(showAllNotes ? payload.notes : payload.notes.slice(0, 4))
            .map((item: BriefingDailyItem, i: number) => (
              <DailyItemRow key={i} colors={colors} item={item} />
            ))}
          {payload.notes.length > 4 && (
            <ShowAllToggle colors={colors} expanded={showAllNotes}
              total={payload.notes.length} noun="notes"
              onPress={() => setShowAllNotes(v => !v)} />
          )}
        </Section>
      )}
        {payload?.payday?.is_payday && (
          <Section colors={colors} title="Payday">
            <View style={[styles.rowCard, { backgroundColor: colors.surface, borderColor: colors.border }]}>
              <Text style={[styles.small, { color: colors.text }]}>
                {(payload.payday.buys ?? []).length > 0
                  ? `DCA buys today: ${payload.payday.buys!
                      .map((b: any) => `${b.ticker} ${fmtMoney(b.amount)}`)
                      .join(' · ')}`
                  : 'Payday — no DCA buys listed.'}
              </Text>
            </View>
          </Section>
        )}
    </View>
  );
}


// ── Road to $100K (0.8.19) ──────────────────────────────────────────────────
// Allocation segments, never a blended total alone: liquid Robinhood
// distinct from locked retirement money, every slice dated, >45-day
// slices flagged stale. All four balances are manual — edited here or
// written by Bandit from a screenshot Kareem sends. Robinhood liquid
// auto-snapshots once per business day after the close (stored, not
// live); the Roth has no robin_stocks route and the 401(k)s have no
// feed, so copy must never imply the locked slices auto-refresh.

const GOAL_SEGMENT_COLORS: Record<string, string> = {
  robinhood_liquid: '#22c55e',
  robinhood_roth: '#2dd4bf',
  voya_401k: '#f59e0b',
  trowe_401k: '#818cf8',
};

function RoadTo100kCard({ colors, query }: { colors: any; query: any }) {
  const data: GoalBalances | undefined = query.data;
  const update = useUpdateGoalBalances();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<Record<string, { amount: string; as_of_date: string }>>({});
  // Values the last save replaced (0.8.20) — one-step undo for a fat-finger
  // edit. Session-only; cleared by the next edit or an undo.
  const [lastEdit, setLastEdit] = useState<GoalBalanceUpdate[] | null>(null);

  if (!data) {
    return (
      <View style={[styles.card, { backgroundColor: colors.surface, borderColor: colors.border }]}>
        <Text style={[styles.cardLabel, { color: colors.textSecondary }]}>
          Your Book · Road to $100K
        </Text>
        <Text style={[styles.small, { color: colors.textSecondary }]}>
          {query.isLoading ? 'Loading balances…'
            : `Couldn't load balances: ${(query.error as Error)?.message ?? 'unknown error'}`}
        </Text>
      </View>
    );
  }

  const startEdit = () => {
    setDraft(Object.fromEntries(data.accounts.map(a => [a.account_key, {
      amount: String(a.amount),
      as_of_date: a.as_of_date ?? '',
    }])));
    setLastEdit(null);
    setEditing(true);
  };

  const save = async () => {
    const accounts: GoalBalanceUpdate[] = [];
    for (const a of data.accounts) {
      const d = draft[a.account_key];
      const amount = Number(String(d?.amount ?? '').replace(/[$,]/g, ''));
      if (!Number.isFinite(amount) || amount < 0) {
        Alert.alert('Check the amount', `${a.label} must be a non-negative number.`);
        return;
      }
      if (!/^\d{4}-\d{2}-\d{2}$/.test(d?.as_of_date ?? '')
          || Number.isNaN(new Date(`${d.as_of_date}T12:00:00`).getTime())) {
        Alert.alert('Check the date', `${a.label} needs an as-of date as YYYY-MM-DD.`);
        return;
      }
      // Only send what actually changed: PUT stamps every row it carries as
      // a manual edit, which would relabel an untouched Robinhood snapshot
      // as "manual" and re-date it.
      if (amount === a.amount && d.as_of_date === (a.as_of_date ?? '')) continue;
      accounts.push({ account_key: a.account_key, amount, as_of_date: d.as_of_date });
    }
    if (accounts.length === 0) {
      setEditing(false);
      return;
    }
    const previous: GoalBalanceUpdate[] = data.accounts
      .filter(a => a.as_of_date && accounts.some(u => u.account_key === a.account_key))
      .map(a => ({ account_key: a.account_key, amount: a.amount, as_of_date: a.as_of_date as string }));
    try {
      await update.mutateAsync(accounts);
      setLastEdit(previous.length ? previous : null);
      setEditing(false);
    } catch (e) {
      Alert.alert("Couldn't save", (e as Error).message);
    }
  };

  const undoLastEdit = async () => {
    if (!lastEdit) return;
    try {
      await update.mutateAsync(lastEdit);
      setLastEdit(null);
    } catch (e) {
      Alert.alert("Couldn't undo", (e as Error).message);
    }
  };

  return (
    <View style={{ gap: 6 }}>
      <View style={[styles.card, { backgroundColor: colors.surface, borderColor: colors.border }]}>
        <View style={styles.rowBetween}>
          <Text style={[styles.cardLabel, { color: colors.textSecondary }]}>
            Your Book · Road to $100K
          </Text>
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 10 }}>
            <Text style={[styles.small, { color: colors.textTertiary }]}>by Dec 2027</Text>
            {!editing && (
              <TouchableOpacity onPress={startEdit} hitSlop={10}
                accessibilityLabel="Edit balances">
                <Ionicons name="pencil-outline" size={16} color={colors.textSecondary} />
              </TouchableOpacity>
            )}
          </View>
        </View>

        <View style={{ flexDirection: 'row', alignItems: 'baseline', gap: 8 }}>
          <Text style={[styles.goalPct, { color: colors.text }]}>
            {data.goal_pct.toFixed(1)}%
          </Text>
          <Text style={{ color: colors.text, fontSize: 17, fontWeight: '600' }}>
            {fmtMoney(data.total)}
          </Text>
          <Text style={[styles.small, { color: colors.textTertiary }]}>
            of {fmtMoney(data.goal_target)}
          </Text>
        </View>

        <View style={styles.segmentBar}>
          {data.accounts.map(a => (
            <View key={a.account_key} style={{
              width: `${a.share_pct}%`,
              minWidth: a.amount > 0 ? 3 : 0,
              backgroundColor: GOAL_SEGMENT_COLORS[a.account_key],
            }} />
          ))}
        </View>

        {editing ? (
          <View style={{ gap: 10 }}>
            {data.accounts.map(a => (
              <View key={a.account_key} style={{ gap: 4 }}>
                <Text style={[styles.small, { color: colors.text, fontWeight: '600' }]}>
                  <Text style={{ color: GOAL_SEGMENT_COLORS[a.account_key] }}>● </Text>
                  {a.label} · {a.liquidity}
                </Text>
                <View style={{ flexDirection: 'row', gap: 8 }}>
                  <TextInput
                    value={draft[a.account_key]?.amount ?? ''}
                    onChangeText={v => setDraft(d => ({
                      ...d, [a.account_key]: { ...d[a.account_key], amount: v },
                    }))}
                    keyboardType="decimal-pad"
                    placeholder="Amount"
                    placeholderTextColor={colors.textTertiary}
                    style={[styles.input, { color: colors.text, borderColor: colors.border, flex: 1 }]}
                  />
                  <TextInput
                    value={draft[a.account_key]?.as_of_date ?? ''}
                    onChangeText={v => setDraft(d => ({
                      ...d, [a.account_key]: { ...d[a.account_key], as_of_date: v },
                    }))}
                    placeholder="YYYY-MM-DD"
                    placeholderTextColor={colors.textTertiary}
                    autoCapitalize="none"
                    style={[styles.input, { color: colors.text, borderColor: colors.border, width: 124 }]}
                  />
                </View>
              </View>
            ))}
            <View style={{ flexDirection: 'row', gap: 8 }}>
              <TouchableOpacity onPress={save} disabled={update.isPending}
                style={[styles.goalButton, { backgroundColor: colors.accent }]}>
                <Text style={{ color: '#fff', fontWeight: '700' }}>
                  {update.isPending ? 'Saving…' : 'Save balances'}
                </Text>
              </TouchableOpacity>
              <TouchableOpacity onPress={() => setEditing(false)}
                style={[styles.goalButton, { borderWidth: 1, borderColor: colors.border }]}>
                <Text style={{ color: colors.text, fontWeight: '600' }}>Cancel</Text>
              </TouchableOpacity>
            </View>
          </View>
        ) : (
          <View style={{ gap: 9 }}>
            {data.accounts.map(a => (
              <GoalAccountRow key={a.account_key} colors={colors} account={a} />
            ))}
          </View>
        )}

        <View style={[styles.goalFooter, { borderTopColor: colors.border }]}>
          <Text style={[styles.small, { color: colors.textSecondary }]}>
            Liquid <Text style={{ color: colors.text, fontWeight: '700' }}>{fmtMoney(data.liquid)}</Text>
            {' · '}Locked <Text style={{ color: colors.text, fontWeight: '700' }}>{fmtMoney(data.locked)}</Text>
            {' · '}<Text style={{ color: colors.text, fontWeight: '700' }}>{fmtMoney(data.to_go)}</Text> to go
          </Text>
          {data.pace?.monthly_needed != null && data.to_go > 0 ? (
            <Text style={[styles.small, { color: colors.textSecondary }]}>
              Needs about{' '}
              <Text style={{ color: colors.text, fontWeight: '700' }}>
                {fmtMoney(data.pace.monthly_needed)}/mo
              </Text>
              {' '}over the next {data.pace.months_left} months to reach {fmtMoney(data.goal_target)} by Dec 2027
              {' '}(straight-line, not a forecast).
            </Text>
          ) : null}
          {data.snapshot && ['fetch_failed', 'read_failed', 'write_failed'].includes(data.snapshot.status ?? '') ? (
            <Text style={[styles.small, { color: colors.warning, fontWeight: '700' }]}>
              Robinhood snapshot didn't update on {data.snapshot.date}
              {' '}— showing the last dated balance.
            </Text>
          ) : null}
          {lastEdit ? (
            <TouchableOpacity onPress={undoLastEdit} disabled={update.isPending} hitSlop={8}>
              <Text style={[styles.small, { color: colors.accent, fontWeight: '700' }]}>
                {update.isPending ? 'Undoing…' : 'Undo last edit'}
              </Text>
            </TouchableOpacity>
          ) : null}
          <Text style={[styles.small, { color: colors.textTertiary }]}>
            Robinhood liquid snapshots once each business day after the
            close. Roth + 401(k)s are manual — edit here or send Bandit a
            screenshot; they don't auto-refresh.
            {data.seeded ? ' Showing seed values until the migration is applied.' : ''}
          </Text>
        </View>
      </View>
      {data.last_updated ? (
        <Text style={[styles.small, { color: colors.textTertiary, paddingHorizontal: 2 }]}>
          Last updated {formatDateFull(data.last_updated)}
        </Text>
      ) : null}
    </View>
  );
}

const GOAL_SOURCE_LABELS: Record<string, string> = {
  robinhood_daily: 'Robinhood daily snapshot',
  manual: 'edited in app',
  screenshot: 'from screenshot',
  seed: 'starting value',
};

function GoalAccountRow({ colors, account }: { colors: any; account: GoalAccount }) {
  return (
    <View>
      <View style={styles.rowBetween}>
        <Text style={[styles.small, { color: colors.text, fontSize: 13 }]}>
          <Text style={{ color: GOAL_SEGMENT_COLORS[account.account_key] }}>● </Text>
          {account.label}
          <Text style={{ color: colors.textTertiary }}> · {account.liquidity}</Text>
        </Text>
        <Text style={[styles.small, { color: colors.text, fontSize: 13 }]}>
          <Text style={{ fontWeight: '700' }}>{fmtMoney(account.amount)}</Text>
          <Text style={{ color: colors.textTertiary }}> {Math.round(account.share_pct)}%</Text>
        </Text>
      </View>
      {account.as_of_date ? (
        <Text style={[styles.small, {
          color: account.stale ? colors.warning : colors.textTertiary,
          fontWeight: account.stale ? '700' : '400',
        }]}>
          as of {formatDateFull(account.as_of_date)}
          {' · '}{GOAL_SOURCE_LABELS[account.source] ?? account.source}
          {account.stale ? ' · stale — send a fresh screenshot' : ''}
        </Text>
      ) : null}
    </View>
  );
}

function DailyItemRow({ colors, item }: { colors: any; item: BriefingDailyItem }) {
  return (
    <TouchableOpacity
      disabled={!item.url}
      onPress={() => item.url && Linking.openURL(item.url)}
      style={[styles.rowCard, { backgroundColor: colors.surface, borderColor: colors.border }]}
    >
      <View style={styles.rowBetween}>
        <View style={styles.tickerRow}>
          <Text style={[styles.ticker, { color: colors.text }]}>{item.ticker}</Text>
          {item.kind === 'price_move' && <PriceMoveChip colors={colors} />}
        </View>
        {item.score != null && <ScoreBadge colors={colors} score={item.score} />}
      </View>
      <Text style={[styles.headline, { color: colors.text }]}>{item.headline}</Text>
      {item.rationale ? (
        <Text style={[styles.small, { color: colors.textSecondary }]}>{item.rationale}</Text>
      ) : null}
      {item.source ? (
        <Text style={[styles.small, { color: colors.textTertiary }]}>{item.source}</Text>
      ) : null}
    </TouchableOpacity>
  );
}

// ── News ────────────────────────────────────────────────────────────────────

function NewsView({ colors, news, highlightId, scrollRef, onHighlightDone }: any) {
  // Exact-context landing: a news push carries the item id; scroll that
  // card into view and highlight it briefly. If it isn't in the loaded
  // feed (aged out / beyond the limit), degrade to the feed top.
  const itemY = useRef<Record<string, number>>({});
  const containerY = useRef(0);
  const [layoutTick, setLayoutTick] = useState(0);
  const items: BriefingNewsItem[] = news.data ?? [];

  useEffect(() => {
    if (!highlightId || items.length === 0) return;
    const y = itemY.current[highlightId];
    if (y == null) {
      if (!news.isFetching) onHighlightDone?.();
      return;
    }
    const t = setTimeout(() => {
      scrollRef.current?.scrollTo({
        y: Math.max(0, containerY.current + y - 12), animated: true,
      });
    }, 60);
    const clear = setTimeout(() => onHighlightDone?.(), 3500);
    return () => { clearTimeout(t); clearTimeout(clear); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [highlightId, items.length, layoutTick]);

  if (news.isLoading && !news.data) {
    return <Loading colors={colors} text="Loading scored news…" />;
  }
  if (news.error && !news.data) {
    return <Empty colors={colors} icon="cloud-offline-outline"
      text={`Couldn't load news: ${(news.error as Error).message}`} />;
  }
  return (
    <View style={{ gap: 10 }}
      onLayout={e => { containerY.current = e.nativeEvent.layout.y; }}>
      <View style={[styles.card, { backgroundColor: colors.surface, borderColor: colors.border }]}>
        <Text style={[styles.small, { color: colors.textSecondary }]}>
          Pertinence 1–10, judged against your position and thesis.{'\n'}
          <Text style={{ color: colors.error, fontWeight: '700' }}>9–10</Text> always pushes ·{' '}
          <Text style={{ color: colors.warning, fontWeight: '700' }}>7–8</Text> pushes (held overnight) ·{' '}
          <Text style={{ color: colors.accent, fontWeight: '700' }}>4–6</Text> Daily notes ·{' '}
          <Text style={{ color: colors.textTertiary, fontWeight: '700' }}>1–3</Text> noise
          {'\n'}Price-move items are ±7% intraday moves scored even with no headline.
        </Text>
      </View>
      {items.length === 0 ? (
        <Empty colors={colors} icon="newspaper-outline"
          text="No scored news yet. The watcher checks your names through the day — 7+ pushes immediately, the rest lands here and in the Daily notes." />
      ) : items.map(item => (
        <TouchableOpacity
          key={item.id}
          disabled={!item.url}
          onPress={() => item.url && Linking.openURL(item.url)}
          onLayout={e => {
            const y = e.nativeEvent.layout.y;
            if (itemY.current[item.id] !== y) {
              itemY.current[item.id] = y;
              if (item.id === highlightId) setLayoutTick(n => n + 1);
            }
          }}
          style={[styles.rowCard, {
            backgroundColor: item.id === highlightId ? colors.accent + '1A' : colors.surface,
            borderColor: item.id === highlightId ? colors.accent : colors.border,
            borderWidth: item.id === highlightId ? 1.5 : 1,
          }]}
        >
          <View style={styles.rowBetween}>
            <View style={styles.tickerRow}>
              <Text style={[styles.ticker, { color: colors.text }]}>{item.ticker}</Text>
              {item.kind === 'price_move' && <PriceMoveChip colors={colors} />}
            </View>
            <ScoreBadge colors={colors} score={item.score} />
          </View>
          <Text style={[styles.headline, { color: colors.text }]}>{item.headline}</Text>
          {item.rationale ? (
            <Text style={[styles.small, { color: colors.textSecondary }]}>{item.rationale}</Text>
          ) : null}
          <View style={styles.rowBetween}>
            <Text style={[styles.small, { color: colors.textTertiary }]}>
              {[item.source, fmtTime(item.published_at ?? item.created_at)]
                .filter(Boolean).join(' · ')}
            </Text>
            <Text style={[styles.stateLabel, {
              color: item.notified ? colors.warning
                : item.held ? colors.error : colors.textTertiary,
            }]}>
              {item.notified ? 'Notified' : item.held ? 'Held for Daily' : 'In daily notes'}
            </Text>
          </View>
        </TouchableOpacity>
      ))}
    </View>
  );
}

// ── Settings ────────────────────────────────────────────────────────────────

function SettingsView({ colors, settings, tracked, daily }: any) {
  const update = useUpdateBriefingSettings();
  const addName = useAddTrackedName();
  const removeName = useRemoveTrackedName();
  const [newTicker, setNewTicker] = useState('');
  const [newKind, setNewKind] = useState<TrackedNameKind>('holding');
  const [replaces, setReplaces] = useState('');

  if (settings.isLoading && !settings.data) {
    return <Loading colors={colors} text="Loading settings…" />;
  }
  const s = settings.data ?? {
    pertinence_threshold: 7, quiet_hours_start: '22:00',
    quiet_hours_end: '07:00', daily_time: '08:00',
  };
  const save = (patch: object) =>
    update.mutate(patch, {
      onError: (e) => Alert.alert('Couldn’t save', (e as Error).message),
    });

  const holdings = (tracked.data ?? []).filter((t: any) => t.kind === 'holding');
  const candidates = (tracked.data ?? []).filter((t: any) => t.kind === 'swap_candidate');
  // Rich row data (avg/price/direction/H-B-S) comes from the latest Daily
  // payload by ticker; before the first Daily the rows render as before.
  const dailyPayload = daily?.data?.payload;
  const holdingData = new Map<string, BriefingHolding>(
    (dailyPayload?.holdings ?? []).map((h: BriefingHolding) => [h.ticker, h]),
  );
  const candidateData = new Map<string, BriefingSwapWatch>(
    (dailyPayload?.swap_watch ?? []).map(
      (sw: BriefingSwapWatch) => [sw.candidate_ticker, sw]),
  );

  return (
    <View style={{ gap: 14 }}>
      <Text style={[styles.small, { color: colors.textSecondary }]}>
        Your Book settings — what pushes, when it's quiet, and which names are tracked.
      </Text>
      <Section colors={colors} title="Notifications">
        <View style={[styles.rowCard, { backgroundColor: colors.surface, borderColor: colors.border }]}>
          <View style={styles.rowBetween}>
            <Text style={[styles.headline, { color: colors.text }]}>
              Notify me at {s.pertinence_threshold} and above
            </Text>
            <View style={{ flexDirection: 'row', gap: 8 }}>
              <Stepper colors={colors} label="−"
                onPress={() => save({ pertinence_threshold: Math.max(1, s.pertinence_threshold - 1) })} />
              <Stepper colors={colors} label="+"
                onPress={() => save({ pertinence_threshold: Math.min(10, s.pertinence_threshold + 1) })} />
            </View>
          </View>
          <View style={styles.thresholdTrack}>
            {[1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map(n => (
              <TouchableOpacity
                key={n}
                onPress={() => save({ pertinence_threshold: n })}
                style={[styles.thresholdCell, {
                  backgroundColor: n >= s.pertinence_threshold
                    ? scoreColor(n, colors) : colors.border,
                }]}
              >
                <Text style={{
                  fontSize: 11, fontWeight: '700',
                  color: n >= s.pertinence_threshold ? '#fff' : colors.textTertiary,
                }}>{n}</Text>
              </TouchableOpacity>
            ))}
          </View>
          <Text style={[styles.small, { color: colors.textSecondary }]}>
            Below {s.pertinence_threshold}, stories become notes in the next Daily. 9–10 always comes through, even in quiet hours.
          </Text>
        </View>

        <TimeRow colors={colors} label="Quiet hours start (ET)"
          value={s.quiet_hours_start}
          onSave={v => save({ quiet_hours_start: v })} />
        <TimeRow colors={colors} label="Quiet hours end (ET)"
          value={s.quiet_hours_end}
          onSave={v => save({ quiet_hours_end: v })} />
        <TimeRow colors={colors} label="Daily publishes (ET, weekdays)"
          value={s.daily_time}
          onSave={v => save({ daily_time: v })} />
      </Section>

      <Section colors={colors} title="Tracked names">
        {tracked.isLoading && !tracked.data ? (
          <Loading colors={colors} text="Loading tracked names…" />
        ) : (
          <>
            {dailyPayload && (
              <Text style={[styles.small, { color: colors.textTertiary }]}>{VERDICT_LEGEND}</Text>
            )}
            <Text style={[styles.small, { color: colors.textTertiary }]}>Holdings</Text>
            {holdings.map((t: any) => (
              <TrackedRow key={`h-${t.ticker}`} colors={colors} name={t}
                data={holdingData.get(t.ticker)}
                onRemove={() => removeName.mutate({ ticker: t.ticker, kind: 'holding' })} />
            ))}
            <Text style={[styles.small, { color: colors.textTertiary, marginTop: 6 }]}>
              Swap Watch candidates
            </Text>
            {candidates.map((t: any) => (
              <TrackedRow key={`s-${t.ticker}`} colors={colors} name={t}
                data={candidateData.get(t.ticker)}
                onRemove={() => removeName.mutate({ ticker: t.ticker, kind: 'swap_candidate' })} />
            ))}
          </>
        )}

        <View style={[styles.rowCard, { backgroundColor: colors.surface, borderColor: colors.border }]}>
          <Text style={[styles.headline, { color: colors.text }]}>Add a name</Text>
          <View style={{ flexDirection: 'row', gap: 8 }}>
            <TextInput
              value={newTicker}
              onChangeText={v => setNewTicker(v.toUpperCase())}
              placeholder="Ticker"
              placeholderTextColor={colors.textTertiary}
              autoCapitalize="characters"
              style={[styles.input, { color: colors.text, borderColor: colors.border, flex: 1 }]}
            />
            {newKind === 'swap_candidate' && (
              <TextInput
                value={replaces}
                onChangeText={v => setReplaces(v.toUpperCase())}
                placeholder="Replaces"
                placeholderTextColor={colors.textTertiary}
                autoCapitalize="characters"
                style={[styles.input, { color: colors.text, borderColor: colors.border, flex: 1 }]}
              />
            )}
          </View>
          <View style={{ flexDirection: 'row', gap: 8 }}>
            {(['holding', 'swap_candidate'] as TrackedNameKind[]).map(kind => (
              <TouchableOpacity
                key={kind}
                onPress={() => setNewKind(kind)}
                style={[styles.kindChip, {
                  backgroundColor: newKind === kind ? colors.accent : colors.surface,
                  borderColor: colors.border,
                }]}
              >
                <Text style={{
                  fontSize: 12, fontWeight: '700',
                  color: newKind === kind ? colors.accentForeground : colors.textSecondary,
                }}>
                  {kind === 'holding' ? 'Holding' : 'Swap candidate'}
                </Text>
              </TouchableOpacity>
            ))}
            <TouchableOpacity
              disabled={!newTicker.trim() || addName.isPending}
              onPress={() => addName.mutate(
                {
                  ticker: newTicker.trim(), kind: newKind,
                  replaces_ticker: newKind === 'swap_candidate' && replaces.trim()
                    ? replaces.trim() : undefined,
                },
                {
                  onSuccess: () => { setNewTicker(''); setReplaces(''); },
                  onError: (e) => Alert.alert('Couldn’t add', (e as Error).message),
                },
              )}
              style={[styles.kindChip, { backgroundColor: colors.accent, borderColor: colors.accent }]}
            >
              <Text style={{ fontSize: 12, fontWeight: '700', color: colors.accentForeground }}>
                Add
              </Text>
            </TouchableOpacity>
          </View>
        </View>
      </Section>
    </View>
  );
}

function TrackedRow({ colors, name, data, onRemove }: any) {
  return (
    <View style={[styles.rowCard, { backgroundColor: colors.surface, borderColor: colors.border }]}>
      <View style={styles.rowBetween}>
        <View style={styles.tickerRow}>
          <Text style={[styles.ticker, { color: colors.text }]}>
            {name.ticker}
            {name.replaces_ticker ? (
              <Text style={{ color: colors.textSecondary, fontWeight: '500' }}>
                {'  '}replaces {name.replaces_ticker}
              </Text>
            ) : null}
          </Text>
          <VerdictChip colors={colors} verdict={data?.verdict} confluence={data?.confluence} />
        </View>
        <TouchableOpacity onPress={onRemove} hitSlop={10}>
          <Ionicons name="trash-outline" size={17} color={colors.textTertiary} />
        </TouchableOpacity>
      </View>
      {data && (data.avg_cost != null || data.price != null || data.direction) ? (
        <View style={styles.rowBetween}>
          <AvgPriceLine colors={colors} avgCost={data.avg_cost} price={data.price} />
          <DirectionText colors={colors} holding={data} />
        </View>
      ) : null}
      {data?.why ? (
        <Text style={[styles.small, { color: colors.textSecondary }]}>{data.why}</Text>
      ) : null}
      {name.start_price != null && (
        <Text style={[styles.small, { color: colors.textTertiary }]}>
          Scoreboard start ${name.start_price}
          {name.start_date ? ` · ${formatDate(name.start_date)}` : ''}
        </Text>
      )}
      {name.reasoning ? (
        <Text style={[styles.small, { color: colors.textSecondary }]}>{name.reasoning}</Text>
      ) : null}
    </View>
  );
}

function TimeRow({ colors, label, value, onSave }: {
  colors: any; label: string; value: string; onSave: (v: string) => void;
}) {
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  const commit = () => {
    if (/^([01]\d|2[0-3]):[0-5]\d$/.test(draft) && draft !== value) onSave(draft);
    else setDraft(value);
  };
  return (
    <View style={[styles.rowCard, styles.rowBetween,
      { backgroundColor: colors.surface, borderColor: colors.border }]}>
      <Text style={[styles.small, { color: colors.text, flex: 1 }]}>{label}</Text>
      <TextInput
        value={draft}
        onChangeText={setDraft}
        onBlur={commit}
        onSubmitEditing={commit}
        keyboardType="numbers-and-punctuation"
        placeholder="HH:MM"
        placeholderTextColor={colors.textTertiary}
        style={[styles.input, styles.timeInput,
          { color: colors.text, borderColor: colors.border }]}
      />
    </View>
  );
}

function Stepper({ colors, label, onPress }: any) {
  return (
    <TouchableOpacity
      onPress={onPress}
      style={[styles.stepper, { borderColor: colors.border, backgroundColor: colors.background }]}
    >
      <Text style={{ color: colors.text, fontWeight: '700', fontSize: 15 }}>{label}</Text>
    </TouchableOpacity>
  );
}

// ── Shared bits ─────────────────────────────────────────────────────────────

function ShowAllToggle({ colors, expanded, total, noun, onPress }: any) {
  return (
    <TouchableOpacity onPress={onPress} hitSlop={8}
      style={{ flexDirection: 'row', alignItems: 'center', gap: 4, paddingVertical: 4 }}>
      <Text style={[styles.mono, { fontSize: 11, fontWeight: '700', color: colors.accent }]}>
        {expanded ? 'SHOW FEWER' : `SHOW ALL ${total} ${noun.toUpperCase()}`}
      </Text>
      <Ionicons name={expanded ? 'chevron-up' : 'chevron-down'} size={14} color={colors.accent} />
    </TouchableOpacity>
  );
}

function Section({ colors, title, children }: any) {
  return (
    <View style={{ gap: 8 }}>
      <Text style={[styles.sectionTitle, { color: colors.textSecondary }]}>{title}</Text>
      {children}
    </View>
  );
}

const VERDICT_LEGEND =
  'H/B/S = Hold/Buy/Sell, score = how imperative (checkpoints, news, '
  + 'price vs avg, swap gap) — not probability.';

/**
 * H/B/S confluence chip, "H 7/10" exactly. B = success tint, S = error
 * tint, H = neutral; tint deepens with the score. Renders nothing when
 * the payload carries no (valid) verdict — old Dailies stay clean.
 */
function VerdictChip({ colors, verdict, confluence }: {
  colors: any; verdict?: string; confluence?: number;
}) {
  if ((verdict !== 'H' && verdict !== 'B' && verdict !== 'S')
      || confluence == null || confluence < 1 || confluence > 10) {
    return null;
  }
  const color = verdict === 'B' ? colors.success
    : verdict === 'S' ? colors.error : colors.textSecondary;
  const alpha = Math.round((0.08 + confluence * 0.02) * 255)
    .toString(16).padStart(2, '0');
  return (
    <View style={[styles.verdictChip, {
      backgroundColor: verdict === 'H' && confluence <= 3
        ? colors.surfaceTertiary : color + alpha,
      borderColor: color + '66',
    }]}>
      <Text style={[styles.verdictChipText, { color }]}>
        {verdict} {confluence}/10
      </Text>
    </View>
  );
}

/** "avg 9.72 → 3.73  −62% vs avg" mono; price only when avg is unknown. */
function AvgPriceLine({ colors, avgCost, price }: {
  colors: any; avgCost?: number | null; price?: number;
}) {
  if (price == null) return <View />;
  if (avgCost == null || avgCost <= 0) {
    return (
      <Text style={[styles.mono, styles.small, { color: colors.textSecondary }]}>
        ${fmtPrice(price)}
      </Text>
    );
  }
  const vsAvg = (price / avgCost - 1) * 100;
  return (
    <Text style={[styles.mono, styles.small, { color: colors.textSecondary }]}>
      avg {fmtPrice(avgCost)} → {fmtPrice(price)}
      <Text style={{ color: pctColor(vsAvg, colors), fontWeight: '700' }}>
        {'  '}{fmtPct(vsAvg)} vs avg
      </Text>
    </Text>
  );
}

/** Direction arrow + label + day %; falls back to bare day/week change. */
function DirectionText({ colors, holding }: { colors: any; holding: any }) {
  const dayPct = holding.day_pct ?? holding.day_change_pct;
  if (holding.direction) {
    const arrow = holding.direction === 'rising' ? '↗'
      : holding.direction === 'falling' ? '↘' : '→';
    const color = holding.direction === 'rising' ? colors.success
      : holding.direction === 'falling' ? colors.error : colors.textTertiary;
    return (
      <Text style={[styles.small, { color }]}>
        {arrow} {holding.direction_label ?? holding.direction}
        {dayPct != null && (
          <Text style={{ fontWeight: '700' }}>{'  '}{fmtPct(dayPct)}</Text>
        )}
      </Text>
    );
  }
  if (dayPct != null) {
    return (
      <Text style={[styles.mono, { color: pctColor(dayPct, colors), fontWeight: '700', fontSize: 12 }]}>
        {fmtPct(dayPct)}
      </Text>
    );
  }
  if (holding.week_change_pct != null) {
    return (
      <Text style={[styles.small, { color: colors.textTertiary }]}>
        {fmtPct(holding.week_change_pct)} this week
      </Text>
    );
  }
  return <View />;
}

function fmtPrice(n: number): string {
  return n.toLocaleString(undefined, {
    minimumFractionDigits: 2, maximumFractionDigits: 2,
  });
}

function ScoreBadge({ colors, score }: { colors: any; score: number }) {
  return (
    <View style={[styles.scoreBadge, { backgroundColor: scoreColor(score, colors) }]}>
      <Text style={styles.scoreBadgeText}>{score}/10</Text>
    </View>
  );
}

function SinceStartRow({ colors, swap }: { colors: any; swap: BriefingSwapWatch }) {
  const h = swap.holding_since_start_pct;
  const c = swap.candidate_since_start_pct;
  const winner = h != null && c != null && h !== c
    ? (c > h ? 'candidate' : 'holding') : null;
  const side = (label: string, pct?: number, isWinner?: boolean) => (
    pct == null ? null : (
      <Text style={{
        color: isWinner ? colors.success : colors.textSecondary,
        fontWeight: isWinner ? '800' : '600',
        textDecorationLine: isWinner ? 'underline' : 'none',
      }}>
        {label} {fmtPct(pct)}{isWinner ? ' ▲' : ''}
      </Text>
    )
  );
  return (
    <Text style={[styles.small, { color: colors.textTertiary }]}>
      Since {swap.start_date ? formatDate(swap.start_date) : 'start'}:{' '}
      {side(swap.holding_ticker, h, winner === 'holding')}
      {h != null && c != null ? ' vs ' : ''}
      {side(swap.candidate_ticker, c, winner === 'candidate')}
    </Text>
  );
}

function CheckpointChip({ colors, status }: { colors: any; status: string }) {
  const color = status === 'pass' ? colors.success
    : status === 'fail' ? colors.error : colors.accent;
  const label = status === 'pass' ? 'Pass' : status === 'fail' ? 'Fail' : 'Pending';
  return (
    <View style={[styles.thesisChip, { borderColor: color }]}>
      <Text style={{ color, fontSize: 11, fontWeight: '700' }}>{label}</Text>
    </View>
  );
}

function PriceMoveChip({ colors }: { colors: any }) {
  return (
    <View style={[styles.priceMoveChip, { borderColor: colors.warning }]}>
      <Ionicons name="pulse-outline" size={12} color={colors.warning} />
      <Text style={{ color: colors.warning, fontSize: 11, fontWeight: '700' }}>
        Price move
      </Text>
    </View>
  );
}

function ThesisChip({ colors, status }: { colors: any; status: string }) {
  const lower = status.toLowerCase();
  const color = lower.includes('broken') || lower.includes('watch')
    ? colors.warning
    : lower.includes('proof') || lower.includes('pending')
      ? colors.accent
      : colors.success;
  return (
    <View style={[styles.thesisChip, { borderColor: color }]}>
      <Text style={{ color, fontSize: 11, fontWeight: '700' }}>{status}</Text>
    </View>
  );
}

function Loading({ colors, text }: any) {
  return (
    <View style={styles.emptyWrap}>
      <ActivityIndicator color={colors.accent} />
      <Text style={[styles.emptyText, { color: colors.textSecondary }]}>{text}</Text>
    </View>
  );
}

function Empty({ colors, icon, text }: any) {
  return (
    <View style={styles.emptyWrap}>
      <Ionicons name={icon} size={32} color={colors.tabBarInactive} />
      <Text style={[styles.emptyText, { color: colors.textSecondary }]}>{text}</Text>
    </View>
  );
}

function scoreColor(score: number, colors: any): string {
  if (score >= 9) return colors.error;
  if (score >= 7) return colors.warning;
  // textSecondary, not accent: accent is off-white in dark theme and the
  // badge text is white — 4-6 scores were white-on-white.
  if (score >= 4) return colors.textSecondary;
  return colors.textTertiary;
}

function pctColor(pct: number, colors: any): string {
  return pct >= 0 ? colors.success : colors.error;
}

function fmtMoney(n: number): string {
  return `$${n.toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
}

function fmtPct(pct: number): string {
  return `${pct >= 0 ? '+' : ''}${pct.toFixed(1)}%`;
}

function formatDate(iso: string): string {
  const d = new Date(`${iso}T12:00:00`);
  return Number.isNaN(d.getTime())
    ? iso
    : d.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' });
}

function formatDateFull(iso: string): string {
  const d = new Date(`${iso}T12:00:00`);
  return Number.isNaN(d.getTime())
    ? iso
    : d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
}

function isTodayEt(iso: string): boolean {
  const today = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
  }).format(new Date());
  return iso === today;
}

function fmtTime(iso?: string | null): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleString('en-US', {
    timeZone: 'America/New_York', month: 'short', day: 'numeric',
    hour: 'numeric', minute: '2-digit',
  }) + ' ET';
}

const styles = StyleSheet.create({
  mono: { fontFamily: 'Menlo' },
  header: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', paddingHorizontal: 16, paddingVertical: 12, borderBottomWidth: StyleSheet.hairlineWidth },
  title: { fontSize: 20, fontWeight: '700' },
  subTabs: { flexDirection: 'row', justifyContent: 'flex-end', gap: 20, paddingHorizontal: 16, marginTop: 2 },
  subTab: { paddingTop: 8, paddingBottom: 7, borderBottomWidth: 2 },
  content: { padding: 16, gap: 14 },
  card: { borderRadius: 12, borderWidth: 1, padding: 14, gap: 8 },
  cardLabel: { fontSize: 12, fontWeight: '700', textTransform: 'uppercase' },
  portfolioValue: { fontSize: 28, fontWeight: '800', fontFamily: 'Menlo' },
  goalPct: { fontSize: 34, fontWeight: '800', fontFamily: 'Menlo' },
  segmentBar: { flexDirection: 'row', height: 14, borderRadius: 7, overflow: 'hidden' },
  goalFooter: { borderTopWidth: StyleSheet.hairlineWidth, paddingTop: 10, gap: 4 },
  goalButton: { borderRadius: 8, paddingHorizontal: 14, paddingVertical: 10, alignItems: 'center' },
  sectionTitle: { fontSize: 12, fontWeight: '700', textTransform: 'uppercase' },
  rowCard: { borderRadius: 12, borderWidth: 1, padding: 12, gap: 6 },
  rowBetween: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 10 },
  ticker: { fontSize: 15, fontWeight: '800', fontFamily: 'Menlo' },
  headline: { fontSize: 14, fontWeight: '600', lineHeight: 19 },
  small: { fontSize: 12, lineHeight: 17 },
  scoreBadge: { borderRadius: 999, paddingHorizontal: 8, paddingVertical: 3 },
  scoreBadgeText: { color: '#fff', fontSize: 11, fontWeight: '800', fontFamily: 'Menlo' },
  thesisChip: { borderWidth: 1, borderRadius: 999, paddingHorizontal: 8, paddingVertical: 3 },
  verdictChip: { borderWidth: 1, borderRadius: 999, paddingHorizontal: 8, paddingVertical: 3 },
  verdictChipText: { fontSize: 11, fontWeight: '800', fontFamily: 'Menlo' },
  tickerRow: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  priceMoveChip: { flexDirection: 'row', alignItems: 'center', gap: 4, borderWidth: 1, borderRadius: 999, paddingHorizontal: 8, paddingVertical: 3 },
  upcomingRow: { flexDirection: 'row', gap: 12, alignItems: 'baseline', paddingVertical: 2 },
  upcomingDate: { fontSize: 12, fontWeight: '700', width: 92, fontFamily: 'Menlo' },
  stateLabel: { fontSize: 11, fontWeight: '700' },
  thresholdTrack: { flexDirection: 'row', gap: 4 },
  thresholdCell: { flex: 1, alignItems: 'center', paddingVertical: 8, borderRadius: 6 },
  stepper: { width: 34, height: 34, borderRadius: 8, borderWidth: 1, alignItems: 'center', justifyContent: 'center' },
  input: { borderWidth: 1, borderRadius: 8, paddingHorizontal: 10, paddingVertical: 9, fontSize: 14 },
  timeInput: { width: 84, textAlign: 'center' },
  kindChip: { borderWidth: 1, borderRadius: 999, paddingHorizontal: 12, paddingVertical: 8 },
  emptyWrap: { alignItems: 'center', paddingVertical: 36, gap: 10, paddingHorizontal: 24 },
  emptyText: { fontSize: 13, textAlign: 'center', lineHeight: 19 },
});
