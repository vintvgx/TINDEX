import { useState } from 'react';
import { SafeAreaView, Text, View, TouchableOpacity, ScrollView, Alert } from 'react-native';
import { router } from 'expo-router';
import { ORBAdminModal } from '@/common/components/admin/ORBAdminModal';
import { ServiceStatusModal } from '@/common/components/admin/ServiceStatusModal';
import { LogViewerModal } from '@/common/components/orb/LogViewerModal';
import { DiagnosticsModal } from '@/common/components/diagnostics/DiagnosticsModal';
import { SimPositionModal } from '@/common/components/profile/SimPositionModal';
import { useThemeColors } from '@/lib/useColorScheme';
import { Ionicons } from '@expo/vector-icons';
import { useToast } from '@/common/components/ui/Toast';
import { useAccountMode } from '@/hooks/useAccountMode';
import { useLiveEquity } from '@/hooks/queries/strategy/useLiveEquity';
import { useRestartServer } from '@/hooks/mutations/services/useRestartServer';

/**
 * Developer & Server — admin tools, reached from Settings. Moved here from
 * the old Profile tab (0.8.12), which was a settings menu wearing a
 * profile's name. Nothing here trades; the Restart Server action below is
 * the only one that touches the backend deployment.
 */
const DeveloperServerScreen = () => {
  const colors = useThemeColors();
  const toast = useToast();
  const [adminModalVisible, setAdminModalVisible] = useState(false);
  const [logViewerVisible, setLogViewerVisible] = useState(false);
  const [diagnosticsOpen, setDiagnosticsOpen] = useState(false);
  const [simOpen, setSimOpen] = useState(false);
  const [serviceStatusVisible, setServiceStatusVisible] = useState(false);

  // Open-position count across both accounts, for the restart warning.
  const { mode } = useAccountMode();
  const { positionCount: liveCount } = useLiveEquity('live');
  const { positionCount: paperCount } = useLiveEquity('paper');
  const openCount = liveCount + paperCount;
  const restart = useRestartServer();

  const handleRestartPress = () => {
    const warning = openCount > 0
      ? `You have ${openCount} open position${openCount === 1 ? '' : 's'} (${mode === 'paper' ? 'paper' : 'live'} mode is active). Restarting pauses exit evaluation briefly and drops in-memory state — avoid it while a trade is open if you can.`
      : 'Restarting pauses exit evaluation briefly and drops in-memory state — avoid it while a trade is open if you can.';
    Alert.alert(
      'Restart Server?',
      `This restarts the test-eng backend on Railway. It does not rebuild or redeploy code — it just restarts the running deployment.\n\n${warning}`,
      [
        { text: 'Cancel', style: 'cancel' },
        {
          text: 'Restart',
          style: 'destructive',
          onPress: () =>
            restart.mutate(undefined, {
              onSuccess: (data) => toast.success(data.message ?? 'Server restart requested'),
              onError: (e) => toast.error((e as Error).message),
            }),
        },
      ],
    );
  };

  const menuItems = [
    { icon: 'pulse-outline' as const, label: 'Service Status', sub: 'test-eng · Master', onPress: () => setServiceStatusVisible(true) },
    { icon: 'shield-outline' as const, label: 'Admin Panel', onPress: () => setAdminModalVisible(true) },
    { icon: 'document-text-outline' as const, label: 'View Logs', onPress: () => setLogViewerVisible(true) },
    { icon: 'terminal-outline' as const, label: 'Diagnostics', onPress: () => setDiagnosticsOpen(true) },
    // Deep-links to Monitor and opens the same ORBMenu modal in place,
    // rather than duplicating its state here as a second copy.
    { icon: 'ellipsis-horizontal-outline' as const, label: 'ORB Menu', onPress: () => router.push('/(app)/(tabs)/orb?section=monitor&openMenu=true' as never) },
    // Client-only fake open position for previewing position cards, exits
    // and the limit sell ladder without a real trade (lib/devSim).
    { icon: 'flask-outline' as const, label: 'Simulated Position', onPress: () => setSimOpen(true) },
  ];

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
              Developer & Server
            </Text>
            <Text style={{ color: colors.textSecondary, fontSize: 13, fontWeight: '500', marginTop: 2 }}>
              Admin tools — not for trading
            </Text>
          </View>
        </View>

        {/* Service section */}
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
            Service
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
            {menuItems.map((item, index) => (
              <TouchableOpacity
                key={item.label}
                onPress={item.onPress}
                activeOpacity={0.7}
                style={{
                  flexDirection: 'row',
                  alignItems: 'center',
                  paddingHorizontal: 16,
                  paddingVertical: 14,
                  borderBottomWidth: index < menuItems.length - 1 ? 1 : 0,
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
                <View style={{ flex: 1 }}>
                  <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>
                    {item.label}
                  </Text>
                  {item.sub ? (
                    <Text style={{ color: colors.textTertiary, fontSize: 12, marginTop: 1 }}>{item.sub}</Text>
                  ) : null}
                </View>
                <Ionicons name="chevron-forward" size={15} color={colors.textTertiary} />
              </TouchableOpacity>
            ))}
          </View>
        </View>

        {/* Server section */}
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
            Server
          </Text>
          <View
            style={{
              backgroundColor: colors.surface,
              borderRadius: 16,
              borderWidth: 1,
              borderColor: colors.border,
              padding: 16,
            }}
          >
            <Text style={{ color: colors.text, fontSize: 15, fontWeight: '600', marginBottom: 6 }}>
              Restart Server
            </Text>
            <Text style={{ color: colors.textSecondary, fontSize: 13, lineHeight: 18, marginBottom: 14 }}>
              Restarts the test-eng backend on Railway. It does not rebuild or redeploy code — it just
              restarts the running deployment. Exit evaluation pauses briefly while the server comes back.
            </Text>
            <TouchableOpacity
              onPress={handleRestartPress}
              disabled={restart.isPending}
              activeOpacity={0.7}
              style={{
                alignItems: 'center',
                paddingVertical: 13,
                borderRadius: 12,
                backgroundColor: restart.isPending ? colors.border : colors.error,
                opacity: restart.isPending ? 0.7 : 1,
              }}
            >
              <Text style={{ color: '#fff', fontSize: 15, fontWeight: '700' }}>
                {restart.isPending ? 'Restarting…' : 'Restart Server'}
              </Text>
            </TouchableOpacity>
            <Text style={{ color: colors.textTertiary, fontSize: 12, lineHeight: 16, marginTop: 10 }}>
              The Railway token lives on the backend — it never reaches this app.
            </Text>
          </View>
        </View>
      </ScrollView>

      <ORBAdminModal
        visible={adminModalVisible}
        onClose={() => setAdminModalVisible(false)}
        onViewLogs={() => setLogViewerVisible(true)}
      />
      <LogViewerModal
        visible={logViewerVisible}
        onClose={() => setLogViewerVisible(false)}
      />
      <DiagnosticsModal
        visible={diagnosticsOpen}
        onClose={() => setDiagnosticsOpen(false)}
      />
      <ServiceStatusModal
        visible={serviceStatusVisible}
        onClose={() => setServiceStatusVisible(false)}
      />
      <SimPositionModal visible={simOpen} onClose={() => setSimOpen(false)} />
    </SafeAreaView>
  );
};

export default DeveloperServerScreen;
