import { SafeAreaView, Text, View, TouchableOpacity, ScrollView, Switch } from 'react-native';
import { router } from 'expo-router';
import { ThemeToggle } from '@/common/components/ThemeToggle';
import { useThemeColors } from '@/lib/useColorScheme';
import { Ionicons } from '@expo/vector-icons';
import { useNotificationHistory } from '@/hooks/queries/notifications/useNotificationHistory';
import { useSearchBarVisibility } from '@/hooks/useSearchBarVisibility';
import { useCardTintDarkMode } from '@/hooks/useCardTintDarkMode';
import { useChartPriceSource } from '@/hooks/useChartPriceSource';
import { useChartDisplayPrefs } from '@/hooks/useChartDisplayPrefs';
import { useAccountMode } from '@/hooks/useAccountMode';
import { LiveModeToggle } from '@/common/components/strategy/LiveModeToggle';
import { PERIOD_STOPS, intervalCycleFor } from '@/common/components/ticker/TimeframeChips';
import { ALLOWED_INTERVALS, DEFAULT_INTERVAL, INTERVAL_LABEL } from '@/lib/chartIntervals';
import type { PricePeriod } from '@/common/types/blogPosts/ticker';

/**
 * Settings — grouped, reached from Profile (0.8.12). The old Profile tab
 * held all of this on one long scroll; now each group lives here and the
 * dense Developer & Server group has its own screen. The global Paper /
 * Live toggle sits at the top, not buried under Chart.
 */
const SettingsScreen = () => {
  const colors = useThemeColors();
  const { unreadCount } = useNotificationHistory();
  const { hidden: searchBarHidden, setHidden: setSearchBarHidden } = useSearchBarVisibility();
  const { enabled: cardTintDarkMode, setEnabled: setCardTintDarkMode } = useCardTintDarkMode();
  const { source: chartPriceSource, setSource: setChartPriceSource } = useChartPriceSource();
  const { mode: accountMode, setMode: setAccountMode } = useAccountMode();
  // Home dynamic card chart timeframe (default 1D · 15m).
  const { prefs: chartPrefs, setPref: setChartPref } = useChartDisplayPrefs();
  const homeIntervals = intervalCycleFor(ALLOWED_INTERVALS[chartPrefs.homeChartPeriod]);
  const homeInterval = homeIntervals.includes(chartPrefs.homeChartInterval)
    ? chartPrefs.homeChartInterval
    : DEFAULT_INTERVAL[chartPrefs.homeChartPeriod];
  const setHomePeriod = (p: PricePeriod) => {
    setChartPref('homeChartPeriod', p);
    const allowed = intervalCycleFor(ALLOWED_INTERVALS[p]);
    if (!allowed.includes(chartPrefs.homeChartInterval)) {
      setChartPref('homeChartInterval', allowed.includes(DEFAULT_INTERVAL[p]) ? DEFAULT_INTERVAL[p] : allowed[0]);
    }
  };

  const go = (route: string) => router.push(route as never);

  return (
    <SafeAreaView style={{ flex: 1, backgroundColor: colors.background }}>
      <ScrollView contentContainerStyle={{ paddingBottom: 40 }} showsVerticalScrollIndicator={false}>
        {/* Header */}
        <View
          style={{
            paddingHorizontal: 16,
            paddingVertical: 12,
            borderBottomWidth: 1,
            borderBottomColor: colors.separator,
            flexDirection: 'row',
            alignItems: 'center',
            gap: 4,
          }}
        >
          <TouchableOpacity onPress={() => router.back()} hitSlop={12} style={{ padding: 4 }}>
            <Ionicons name="chevron-back" size={24} color={colors.text} />
          </TouchableOpacity>
          <View style={{ flex: 1 }}>
            <Text style={{ color: colors.text, fontSize: 26, fontWeight: '800', letterSpacing: -0.5 }}>
              Settings
            </Text>
            <Text style={{ color: colors.textSecondary, fontSize: 13, fontWeight: '500', marginTop: 2 }}>
              How the app looks and behaves
            </Text>
          </View>
        </View>

        {/* Account — the global Paper / Live mode, prominent, not buried */}
        <View style={{ paddingHorizontal: 20, marginTop: 20, marginBottom: 24 }}>
          <Text
            style={{
              color: colors.textTertiary,
              fontSize: 12,
              fontWeight: '600',
              textTransform: 'uppercase',
              letterSpacing: 0.8,
              marginBottom: 8,
              paddingHorizontal: 4,
            }}
          >
            Account
          </Text>
          <View
            style={{
              backgroundColor: colors.surface,
              borderRadius: 16,
              borderWidth: 1,
              borderColor: colors.border,
              overflow: 'hidden',
            }}
          >
            <View style={{ paddingHorizontal: 16, paddingVertical: 14 }}>
              <View style={{ flexDirection: 'row', alignItems: 'center', marginBottom: 10 }}>
                <View
                  style={{
                    width: 34,
                    height: 34,
                    borderRadius: 10,
                    backgroundColor: colors.iconButton,
                    alignItems: 'center',
                    justifyContent: 'center',
                    marginRight: 12,
                  }}
                >
                  <Ionicons name="wallet-outline" size={17} color={colors.textSecondary} />
                </View>
                <View style={{ flex: 1 }}>
                  <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>
                    Trading Account
                  </Text>
                  <Text style={{ color: colors.textTertiary, fontSize: 12, marginTop: 1 }}>
                    Paper or Live — the whole app shows this account first
                  </Text>
                </View>
              </View>
              <LiveModeToggle mode={accountMode} onChange={setAccountMode} colors={colors} />
            </View>
          </View>
        </View>

        {/* Appearance */}
        <View style={{ paddingHorizontal: 20, marginBottom: 24 }}>
          <Text
            style={{
              color: colors.textTertiary,
              fontSize: 12,
              fontWeight: '600',
              textTransform: 'uppercase',
              letterSpacing: 0.8,
              marginBottom: 8,
              paddingHorizontal: 4,
            }}
          >
            Appearance
          </Text>
          <View
            style={{
              backgroundColor: colors.surface,
              borderRadius: 16,
              borderWidth: 1,
              borderColor: colors.border,
              overflow: 'hidden',
            }}
          >
            <View
              style={{
                flexDirection: 'row',
                alignItems: 'center',
                paddingHorizontal: 16,
                paddingVertical: 14,
              }}
            >
              <View
                style={{
                  width: 34,
                  height: 34,
                  borderRadius: 10,
                  backgroundColor: colors.iconButton,
                  alignItems: 'center',
                  justifyContent: 'center',
                  marginRight: 12,
                }}
              >
                <Ionicons name="contrast-outline" size={17} color={colors.textSecondary} />
              </View>
              <View style={{ flex: 1 }}>
                <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>Theme</Text>
                <Text style={{ color: colors.textTertiary, fontSize: 12, marginTop: 1 }}>
                  Light, dark, or system
                </Text>
              </View>
              <ThemeToggle />
            </View>
            <View
              style={{
                flexDirection: 'row',
                alignItems: 'center',
                paddingHorizontal: 16,
                paddingVertical: 14,
                borderTopWidth: 1,
                borderTopColor: colors.separator,
              }}
            >
              <View
                style={{
                  width: 34,
                  height: 34,
                  borderRadius: 10,
                  backgroundColor: colors.iconButton,
                  alignItems: 'center',
                  justifyContent: 'center',
                  marginRight: 12,
                }}
              >
                <Ionicons name="search-outline" size={17} color={colors.textSecondary} />
              </View>
              <View style={{ flex: 1 }}>
                <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>
                  Hide Search Bar
                </Text>
                <Text style={{ color: colors.textTertiary, fontSize: 12, marginTop: 1 }}>
                  Hides the floating search bar above the tab bar
                </Text>
              </View>
              <Switch
                value={searchBarHidden}
                onValueChange={setSearchBarHidden}
                trackColor={{ false: colors.border, true: colors.accent }}
              />
            </View>
            <View
              style={{
                flexDirection: 'row',
                alignItems: 'center',
                paddingHorizontal: 16,
                paddingVertical: 14,
                borderTopWidth: 1,
                borderTopColor: colors.separator,
              }}
            >
              <View
                style={{
                  width: 34,
                  height: 34,
                  borderRadius: 10,
                  backgroundColor: colors.iconButton,
                  alignItems: 'center',
                  justifyContent: 'center',
                  marginRight: 12,
                }}
              >
                <Ionicons name="color-palette-outline" size={17} color={colors.textSecondary} />
              </View>
              <View style={{ flex: 1 }}>
                <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>
                  Tint Cards in Dark Mode
                </Text>
                <Text style={{ color: colors.textTertiary, fontSize: 12, marginTop: 1 }}>
                  Applies the green/red position card tint in dark mode too (on by default in light mode)
                </Text>
              </View>
              <Switch
                value={cardTintDarkMode}
                onValueChange={setCardTintDarkMode}
                trackColor={{ false: colors.border, true: colors.accent }}
              />
            </View>
          </View>
        </View>

        {/* Chart */}
        <View style={{ paddingHorizontal: 20, marginBottom: 24 }}>
          <Text
            style={{
              color: colors.textTertiary,
              fontSize: 12,
              fontWeight: '600',
              textTransform: 'uppercase',
              letterSpacing: 0.8,
              marginBottom: 8,
              paddingHorizontal: 4,
            }}
          >
            Chart
          </Text>
          <View
            style={{
              backgroundColor: colors.surface,
              borderRadius: 16,
              borderWidth: 1,
              borderColor: colors.border,
              overflow: 'hidden',
            }}
          >
            <View
              style={{
                paddingHorizontal: 16,
                paddingVertical: 14,
              }}
            >
              <View style={{ flexDirection: 'row', alignItems: 'center', marginBottom: 10 }}>
                <View
                  style={{
                    width: 34,
                    height: 34,
                    borderRadius: 10,
                    backgroundColor: colors.iconButton,
                    alignItems: 'center',
                    justifyContent: 'center',
                    marginRight: 12,
                  }}
                >
                  <Ionicons name="pulse-outline" size={17} color={colors.textSecondary} />
                </View>
                <View style={{ flex: 1 }}>
                  <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>
                    Chart Live Price Source
                  </Text>
                  <Text style={{ color: colors.textTertiary, fontSize: 12, marginTop: 1 }}>
                    Fall back to Yahoo polling if the Alpaca stream acts up mid-day
                  </Text>
                </View>
              </View>
              <View style={{ flexDirection: 'row', borderRadius: 10, borderWidth: 1, borderColor: colors.border, padding: 3, backgroundColor: colors.background }}>
                {([['alpaca', 'Alpaca Stream'], ['yfinance', 'Yahoo Polling']] as const).map(([key, label]) => {
                  const active = chartPriceSource === key;
                  return (
                    <TouchableOpacity
                      key={key}
                      onPress={() => setChartPriceSource(key)}
                      activeOpacity={0.75}
                      style={{
                        flex: 1,
                        alignItems: 'center',
                        paddingVertical: 8,
                        borderRadius: 8,
                        backgroundColor: active ? colors.accent : 'transparent',
                      }}
                    >
                      <Text style={{ fontSize: 13, fontWeight: '600', color: active ? colors.accentForeground : colors.textSecondary }}>
                        {label}
                      </Text>
                    </TouchableOpacity>
                  );
                })}
              </View>
            </View>
            {/* Home chart timeframe — the dynamic card's chart page */}
            <View
              style={{
                paddingHorizontal: 16,
                paddingVertical: 14,
                borderTopWidth: 1,
                borderTopColor: colors.separator,
              }}
            >
              <View style={{ flexDirection: 'row', alignItems: 'center', marginBottom: 10 }}>
                <View
                  style={{
                    width: 34,
                    height: 34,
                    borderRadius: 10,
                    backgroundColor: colors.iconButton,
                    alignItems: 'center',
                    justifyContent: 'center',
                    marginRight: 12,
                  }}
                >
                  <Ionicons name="time-outline" size={17} color={colors.textSecondary} />
                </View>
                <View style={{ flex: 1 }}>
                  <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>
                    Home chart timeframe
                  </Text>
                  <Text style={{ color: colors.textTertiary, fontSize: 12, marginTop: 1 }}>
                    Date range and bar size for the charts on Home ({chartPrefs.homeChartPeriod} · {INTERVAL_LABEL[homeInterval] ?? homeInterval})
                  </Text>
                </View>
              </View>
              {[
                { options: PERIOD_STOPS as readonly string[], value: chartPrefs.homeChartPeriod as string,
                  label: (v: string) => v, onPick: (v: string) => setHomePeriod(v as PricePeriod) },
                { options: homeIntervals, value: homeInterval,
                  label: (v: string) => INTERVAL_LABEL[v] ?? v, onPick: (v: string) => setChartPref('homeChartInterval', v) },
              ].map((row, ri) => (
                <View
                  key={ri}
                  style={{ flexDirection: 'row', flexWrap: 'wrap', borderRadius: 10, borderWidth: 1, borderColor: colors.border, padding: 3, backgroundColor: colors.background, marginTop: ri ? 8 : 0 }}
                >
                  {row.options.map((opt) => {
                    const active = row.value === opt;
                    return (
                      <TouchableOpacity
                        key={opt}
                        onPress={() => row.onPick(opt)}
                        activeOpacity={0.75}
                        style={{ flexGrow: 1, alignItems: 'center', paddingVertical: 7, paddingHorizontal: 6, borderRadius: 8, backgroundColor: active ? colors.accent : 'transparent' }}
                      >
                        <Text style={{ fontSize: 12.5, fontWeight: '600', color: active ? colors.accentForeground : colors.textSecondary }}>
                          {row.label(opt)}
                        </Text>
                      </TouchableOpacity>
                    );
                  })}
                </View>
              ))}
            </View>
          </View>
        </View>

        {/* Notifications — the toggles live in the Notifications tab (PR #130);
            this row links there instead of duplicating them. */}
        <View style={{ paddingHorizontal: 20, marginBottom: 24 }}>
          <Text
            style={{
              color: colors.textTertiary,
              fontSize: 12,
              fontWeight: '600',
              textTransform: 'uppercase',
              letterSpacing: 0.8,
              marginBottom: 8,
              paddingHorizontal: 4,
            }}
          >
            Notifications
          </Text>
          <View
            style={{
              backgroundColor: colors.surface,
              borderRadius: 16,
              borderWidth: 1,
              borderColor: colors.border,
              overflow: 'hidden',
            }}
          >
            <TouchableOpacity
              onPress={() => go('/(app)/(tabs)/notifications')}
              activeOpacity={0.7}
              style={{ flexDirection: 'row', alignItems: 'center', paddingHorizontal: 16, paddingVertical: 14 }}
            >
              <View
                style={{
                  width: 34,
                  height: 34,
                  borderRadius: 10,
                  backgroundColor: colors.iconButton,
                  alignItems: 'center',
                  justifyContent: 'center',
                  marginRight: 12,
                }}
              >
                <Ionicons name="notifications-outline" size={17} color={colors.textSecondary} />
              </View>
              <View style={{ flex: 1 }}>
                <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>
                  Notification Preferences
                </Text>
                <Text style={{ color: colors.textTertiary, fontSize: 12, marginTop: 1 }}>
                  Critical always on · General & Info toggleable
                </Text>
              </View>
              {!!unreadCount && (
                <View
                  style={{
                    backgroundColor: colors.badge,
                    borderRadius: 9,
                    minWidth: 18,
                    height: 18,
                    alignItems: 'center',
                    justifyContent: 'center',
                    paddingHorizontal: 5,
                    marginRight: 8,
                  }}
                >
                  <Text style={{ color: '#fff', fontSize: 10, fontWeight: '700' }}>
                    {unreadCount > 99 ? '99+' : unreadCount}
                  </Text>
                </View>
              )}
              <Ionicons name="chevron-forward" size={15} color={colors.textTertiary} />
            </TouchableOpacity>
          </View>
        </View>

        {/* Developer & Server */}
        <View style={{ paddingHorizontal: 20, marginBottom: 24 }}>
          <Text
            style={{
              color: colors.textTertiary,
              fontSize: 12,
              fontWeight: '600',
              textTransform: 'uppercase',
              letterSpacing: 0.8,
              marginBottom: 8,
              paddingHorizontal: 4,
            }}
          >
            Developer & Server
          </Text>
          <View
            style={{
              backgroundColor: colors.surface,
              borderRadius: 16,
              borderWidth: 1,
              borderColor: colors.border,
              overflow: 'hidden',
            }}
          >
            <TouchableOpacity
              onPress={() => go('/(app)/settings-developer')}
              activeOpacity={0.7}
              style={{ flexDirection: 'row', alignItems: 'center', paddingHorizontal: 16, paddingVertical: 14 }}
            >
              <View
                style={{
                  width: 34,
                  height: 34,
                  borderRadius: 10,
                  backgroundColor: colors.iconButton,
                  alignItems: 'center',
                  justifyContent: 'center',
                  marginRight: 12,
                }}
              >
                <Ionicons name="terminal-outline" size={17} color={colors.textSecondary} />
              </View>
              <View style={{ flex: 1 }}>
                <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>
                  Developer & Server
                </Text>
                <Text style={{ color: colors.textTertiary, fontSize: 12, marginTop: 1 }}>
                  Service status, admin, logs, restart server
                </Text>
              </View>
              <Ionicons name="chevron-forward" size={15} color={colors.textTertiary} />
            </TouchableOpacity>
          </View>
        </View>
      </ScrollView>
    </SafeAreaView>
  );
};

export default SettingsScreen;
