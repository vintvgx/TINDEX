import { useAuth } from '@/common/utils/context/auth/AuthContext';
import { SafeAreaView, Text, View, TouchableOpacity, ScrollView, Alert } from 'react-native';
import { router } from 'expo-router';
import { useThemeColors } from '@/lib/useColorScheme';
import { Ionicons } from '@expo/vector-icons';
import { useNotificationHistory } from '@/hooks/queries/notifications/useNotificationHistory';
import { useAccountMode } from '@/hooks/useAccountMode';
import { LiveModeToggle } from '@/common/components/strategy/LiveModeToggle';
import { useLiveEquity } from '@/hooks/queries/strategy/useLiveEquity';
import { signOut } from '@/common/utils/auth/function';

const money = (v: number | null | undefined) =>
  v == null ? '—' : `$${v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const signedMoney = (v: number | null | undefined) =>
  v == null ? '—' : `${v >= 0 ? '+' : '-'}$${Math.abs(v).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

/**
 * Profile — the person, not a settings menu (0.8.12). Identity + a trading
 * snapshot for the active account + the quick links actually used. All
 * settings moved to the Settings screen; developer tools to Developer &
 * Server. The global Paper / Live toggle lives in the snapshot.
 */
const ProfileScreen = () => {
  const { authState: { isAuthenticated, user } } = useAuth();
  const colors = useThemeColors();
  const { unreadCount } = useNotificationHistory();
  const { mode, setMode } = useAccountMode();
  const { account, displayEquity, positionCount, resyncing } = useLiveEquity(mode);

  const email = user?.email || 'User';
  const initials = email.substring(0, 2).toUpperCase();

  const go = (route: string) => router.push(route as never);

  const handleSignOut = () => {
    Alert.alert('Sign Out', 'Are you sure you want to sign out?', [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Sign Out',
        style: 'destructive',
        onPress: async () => {
          try { await signOut(); }
          catch { Alert.alert('Sign Out Failed', 'Please try again.'); }
        },
      },
    ]);
  };

  const pnlToday = account?.pnl_today;
  const pnlPct = account?.pnl_today_pct;
  const pnlColor = pnlToday == null ? colors.textSecondary : pnlToday >= 0 ? colors.success : colors.error;
  const modeColor = mode === 'live' ? colors.success : colors.warning;
  const unavailable = account != null && !account.available;

  const quickLinks = [
    { icon: 'bookmark-outline' as const, label: 'Watchlists', onPress: () => go('/(app)/(tabs)/watchlists') },
    { icon: 'briefcase-outline' as const, label: 'Track Portfolio', onPress: () => go('/(app)/(tabs)/track') },
    { icon: 'notifications-outline' as const, label: 'Notifications', onPress: () => go('/(app)/(tabs)/notifications'), badge: unreadCount },
    { icon: 'list-outline' as const, label: 'Trade Log', onPress: () => go('/(app)/(tabs)/tradelog') },
    { icon: 'calendar-outline' as const, label: 'Daily Review', onPress: () => go('/(app)/(tabs)/daily_review') },
  ];

  return (
    <SafeAreaView style={{ flex: 1, backgroundColor: colors.background }}>
      <ScrollView contentContainerStyle={{ paddingBottom: 170 }} showsVerticalScrollIndicator={false}>
        {/* Header */}
        <View
          style={{
            paddingHorizontal: 24,
            paddingVertical: 16,
            borderBottomWidth: 1,
            borderBottomColor: colors.separator,
          }}
        >
          <Text style={{ color: colors.text, fontSize: 36, fontWeight: '800', letterSpacing: -0.5 }}>
            Profile
          </Text>
          <Text style={{ color: colors.textSecondary, fontSize: 13, fontWeight: '500', marginTop: 2 }}>
            Your trading identity
          </Text>
        </View>

        {/* User avatar + info */}
        <View style={{ alignItems: 'center', paddingVertical: 28 }}>
          <View
            style={{
              width: 80,
              height: 80,
              borderRadius: 40,
              backgroundColor: colors.accent + '18',
              alignItems: 'center',
              justifyContent: 'center',
              marginBottom: 14,
              borderWidth: 2,
              borderColor: colors.accent + '30',
            }}
          >
            <Text style={{ color: colors.accent, fontSize: 28, fontWeight: '800' }}>{initials}</Text>
          </View>
          <Text style={{ color: colors.text, fontSize: 18, fontWeight: '700', marginBottom: 4 }}>
            {email.split('@')[0]}
          </Text>
          <Text style={{ color: colors.textSecondary, fontSize: 14 }}>{email}</Text>
        </View>

        {/* Trading snapshot — the active account at a glance */}
        <View style={{ paddingHorizontal: 20, marginBottom: 24 }}>
          <View
            style={{
              backgroundColor: colors.surface,
              borderRadius: 16,
              borderWidth: 1,
              borderColor: colors.border,
              overflow: 'hidden',
            }}
          >
            <LiveModeToggle mode={mode} onChange={setMode} colors={colors} />
            <View style={{ flexDirection: 'row', flexWrap: 'wrap', padding: 8 }}>
              <View style={{ width: '50%', padding: 8 }}>
                <Text style={{ color: colors.textTertiary, fontSize: 11, fontWeight: '600', letterSpacing: 0.5 }}>
                  {mode === 'paper' ? 'PAPER EQUITY' : 'LIVE EQUITY'}
                </Text>
                <Text style={{ color: colors.text, fontSize: 18, fontWeight: '800', marginTop: 4 }} numberOfLines={1}>
                  {unavailable ? '—' : account && !resyncing ? money(displayEquity) : '…'}
                </Text>
              </View>
              <View style={{ width: '50%', padding: 8 }}>
                <Text style={{ color: colors.textTertiary, fontSize: 11, fontWeight: '600', letterSpacing: 0.5 }}>
                  DAY P&L
                </Text>
                <Text style={{ color: pnlColor, fontSize: 18, fontWeight: '800', marginTop: 4 }} numberOfLines={1}>
                  {signedMoney(pnlToday)}
                  {pnlPct != null ? (
                    <Text style={{ fontSize: 11, fontWeight: '600' }}>{` ${pnlPct >= 0 ? '+' : ''}${pnlPct.toFixed(2)}%`}</Text>
                  ) : null}
                </Text>
              </View>
              <View style={{ width: '50%', padding: 8 }}>
                <Text style={{ color: colors.textTertiary, fontSize: 11, fontWeight: '600', letterSpacing: 0.5 }}>
                  MODE
                </Text>
                <Text style={{ color: modeColor, fontSize: 18, fontWeight: '800', marginTop: 4 }}>
                  {mode === 'live' ? '● Live' : '● Paper'}
                </Text>
              </View>
              <View style={{ width: '50%', padding: 8 }}>
                <Text style={{ color: colors.textTertiary, fontSize: 11, fontWeight: '600', letterSpacing: 0.5 }}>
                  OPEN POSITIONS
                </Text>
                <Text style={{ color: colors.text, fontSize: 18, fontWeight: '800', marginTop: 4 }}>
                  {positionCount}
                </Text>
              </View>
            </View>
          </View>
        </View>

        {/* Quick links */}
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
            Quick Links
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
            {quickLinks.map((item, index) => (
              <TouchableOpacity
                key={item.label}
                onPress={item.onPress}
                activeOpacity={0.7}
                style={{
                  flexDirection: 'row',
                  alignItems: 'center',
                  paddingHorizontal: 16,
                  paddingVertical: 14,
                  borderBottomWidth: index < quickLinks.length - 1 ? 1 : 0,
                  borderBottomColor: colors.separator,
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
                  <Ionicons name={item.icon} size={17} color={colors.textSecondary} />
                </View>
                <Text style={{ flex: 1, color: colors.text, fontSize: 15, fontWeight: '500' }}>
                  {item.label}
                </Text>
                {!!item.badge && (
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
                      {item.badge > 99 ? '99+' : item.badge}
                    </Text>
                  </View>
                )}
                <Ionicons name="chevron-forward" size={15} color={colors.textTertiary} />
              </TouchableOpacity>
            ))}
          </View>
        </View>

        {/* Settings */}
        <View style={{ paddingHorizontal: 20, marginBottom: 24 }}>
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
              onPress={() => go('/(app)/settings')}
              activeOpacity={0.7}
              accessibilityRole="button"
              accessibilityLabel="Settings"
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
                <Ionicons name="settings-outline" size={17} color={colors.textSecondary} />
              </View>
              <View style={{ flex: 1 }}>
                <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>Settings</Text>
                <Text style={{ color: colors.textSecondary, fontSize: 12, marginTop: 1 }}>
                  Appearance, chart, notifications, server
                </Text>
              </View>
              <Ionicons name="chevron-forward" size={15} color={colors.textTertiary} />
            </TouchableOpacity>
          </View>
        </View>

        {/* Sign out */}
        <View style={{ paddingHorizontal: 20, marginBottom: 24 }}>
          {isAuthenticated ? (
            <TouchableOpacity
              onPress={handleSignOut}
              activeOpacity={0.7}
              style={{
                alignItems: 'center',
                paddingVertical: 14,
                borderRadius: 16,
                borderWidth: 1,
                backgroundColor: colors.surface,
                borderColor: colors.border,
              }}
            >
              <Text style={{ color: colors.error, fontSize: 15, fontWeight: '600' }}>Sign Out</Text>
            </TouchableOpacity>
          ) : (
            <TouchableOpacity
              onPress={() => go('/(public)/auth')}
              activeOpacity={0.7}
              style={{
                alignItems: 'center',
                paddingVertical: 14,
                borderRadius: 16,
                borderWidth: 1,
                backgroundColor: colors.surface,
                borderColor: colors.border,
              }}
            >
              <Text style={{ color: colors.text, fontSize: 15, fontWeight: '600' }}>Login</Text>
            </TouchableOpacity>
          )}
        </View>

        {/* App version */}
        <Text style={{ textAlign: 'center', color: colors.textTertiary, fontSize: 12, marginTop: 8 }}>
          TINDEX • Market Intelligence
        </Text>
      </ScrollView>
    </SafeAreaView>
  );
};

export default ProfileScreen;
