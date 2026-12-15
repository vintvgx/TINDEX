import React, { useState, useEffect, useRef } from 'react';
import {
  Modal, View, Text, TextInput, TouchableOpacity,
  SafeAreaView, ScrollView, Alert, Switch,
} from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { useThemeColors } from '@/lib/useColorScheme';

// ── Types ─────────────────────────────────────────────────────────────────────

export type ExitEditMode = 'orb';

/** 5/10/15-minute grace timer, or Hard Stop (immediate). Mirrors StopTypeSelector's
 *  StopType but with 15 added — see EditExitsModal's own header comment for why
 *  entry only offers 5/10 while Edit additionally offers 15. */
type EditStopMode = 'HARD' | 'TIMER';
type GraceMinutes = 5 | 10 | 15;

export interface CurrentExits {
  hard_stop: number;       // absolute premium price
  tp1: number;             // absolute premium price
  tp2?: number;            // absolute premium price (optional)
  entry_premium: number;   // for display/validation
  tp1_hit?: boolean;
  tp2_hit?: boolean;
  /** Contracts still open — drives the inline per-level qty stepper below
   *  (only shown when there's more than 1 to split). */
  qty_remaining?: number;
  /** False for a 1-contract entry regardless of profile — hides the TP2
   *  section entirely since it can never fire. */
  use_tp2?: boolean;
  /** Current stop-type configuration — see ExitManager.to_dict(). */
  sl_grace_enabled?: boolean;
  sl_grace_minutes?: number | null;
  /** Current runner/cascade configuration for THIS open trade — see
   *  ExitManager.to_dict(). */
  runner_mode?: 'trail' | 'be_hold' | 'none';
  cascade_enabled?: boolean;
  /** Runner hold-to-EOD override (0.8.17) — see ExitManager.to_dict(). */
  runner_hold_eod?: boolean;
  /** Whether the hard stop-loss / TP1+TP2 exits are currently active for
   *  this trade — see ExitManager.to_dict(). Defaults true when absent. */
  sl_enabled?: boolean;
  tp_enabled?: boolean;
}

interface Props {
  visible: boolean;
  onClose: () => void;
  mode: ExitEditMode;
  positionId: string;       // strategy_id for ORB
  ticker: string;
  current: CurrentExits;
  onSubmit: (payload: {
    hard_stop?: number;
    tp1?: number;
    tp2?: number;
    sl_qty?: number;
    tp1_qty?: number;
    tp2_qty?: number;
    sl_grace_minutes?: number | null;
    runner_mode?: 'trail' | 'be_hold' | 'none';
    cascade_enabled?: boolean;
    runner_hold_eod?: boolean;
    sl_enabled?: boolean;
    tp_enabled?: boolean;
  }) => Promise<void>;
  isLoading?: boolean;
  /** Whether this position is currently hidden from the Dashboard/Live
   *  Positions default view — flips the Hide button to "Unhide". */
  hidden?: boolean;
  /** Toggles the hidden state (e.g. a contract that expired worthless).
   *  Omit to hide the Hide/Unhide action entirely. */
  onToggleHidden?: () => Promise<void>;
  isTogglingHidden?: boolean;
}

const GRACE_OPTIONS: GraceMinutes[] = [5, 10, 15];
const RUNNER_MODE_OPTIONS: { key: 'trail' | 'be_hold' | 'none'; label: string }[] = [
  { key: 'trail', label: 'Trail' },
  { key: 'be_hold', label: 'BE Hold' },
  { key: 'none', label: 'No Trail' },
];

// ── Component ─────────────────────────────────────────────────────────────────

export function EditExitsModal({
  visible, onClose, mode, ticker, current, onSubmit, isLoading,
  hidden, onToggleHidden, isTogglingHidden,
}: Props) {
  const colors = useThemeColors();

  const [stopVal, setStopVal] = useState('');
  const [tp1Val, setTp1Val] = useState('');
  const [tp2Val, setTp2Val] = useState('');

  // Stop type — an independent choice from the price itself (see
  // StopTypeSelector for the entry-time equivalent; Edit additionally offers
  // a 15-min tier since there's no need to keep the post-entry picker as
  // minimal as the entry flow).
  const [stopMode, setStopMode] = useState<EditStopMode>('HARD');
  const [graceMinutes, setGraceMinutes] = useState<GraceMinutes>(5);
  const initialStopRef = useRef<{ mode: EditStopMode; minutes: GraceMinutes }>({ mode: 'HARD', minutes: 5 });

  // Per-level qty overrides — how many of qty_remaining to sell at that
  // level, instead of the profile's fixed close percentage. Only meaningful
  // (and only shown) when there's more than 1 contract to split. Lives
  // inline in each level's own card now, not a separate collapsed section —
  // everything about one exit level lives in one place.
  const [slQtyVal, setSlQtyVal]   = useState('');
  const [tp1QtyVal, setTp1QtyVal] = useState('');
  const [tp2QtyVal, setTp2QtyVal] = useState('');
  const canSplit = (current.qty_remaining ?? 0) > 1;

  // Runner management — only meaningful once there's an actual runner to
  // manage (qty_remaining > 1); a 1-contract entry closes in full at TP1
  // regardless (see exit_manager.py), so this section is hidden entirely
  // below when !canSplit rather than offering a toggle that does nothing.
  const [runnerModeVal, setRunnerModeVal] = useState<'trail' | 'be_hold' | 'none'>('trail');
  const [cascadeEnabledVal, setCascadeEnabledVal] = useState(true);
  const [runnerHoldEodVal, setRunnerHoldEodVal] = useState(false);
  const initialRunnerRef = useRef<{ mode: 'trail' | 'be_hold' | 'none'; cascade: boolean; holdEod: boolean }>({ mode: 'trail', cascade: true, holdEod: false });

  // SL/TP enable — lets a runner run its course (or hold into close) on an
  // already-open position, same convention as the entry-time toggle. Default
  // true whenever `current` doesn't say otherwise (older cached data).
  const [slEnabledVal, setSlEnabledVal] = useState(true);
  const [tpEnabledVal, setTpEnabledVal] = useState(true);
  const initialEnabledRef = useRef<{ sl: boolean; tp: boolean }>({ sl: true, tp: true });

  // TP2 is unreachable for this trade (1-contract entry, or a profile that
  // opts out, e.g. NO_STOP_LOSS's sentinel 999x-entry tp1/tp2) — its section
  // is never rendered (see below), so it must never be pre-filled or
  // validated either. Without this gate, a NO_STOP_LOSS position's hidden
  // tp2Val still got pre-filled from its real (but meaningless) sentinel
  // tp2, which then equalled tp1 and tripped "TP2 must be above TP1" on
  // every submit — including a plain stop-loss-only edit.
  const tp2Editable = current.use_tp2 !== false;

  // Reset fields to current values only on the closed→open transition — `current`
  // comes from a polling query and gets a new object reference on every refetch,
  // so keying this effect on `current` too would wipe out in-progress edits every
  // few seconds while the sheet is open, before the user can hit submit.
  const wasVisibleRef = useRef(false);
  useEffect(() => {
    if (visible && !wasVisibleRef.current) {
      setStopVal(current.hard_stop > 0 ? current.hard_stop.toFixed(2) : '');
      setTp1Val(current.tp1 > 0 ? current.tp1.toFixed(2) : '');
      setTp2Val(tp2Editable && current.tp2 && current.tp2 > 0 ? current.tp2.toFixed(2) : '');
      const startMode: EditStopMode = current.sl_grace_enabled ? 'TIMER' : 'HARD';
      const startMinutes = (current.sl_grace_minutes === 5 || current.sl_grace_minutes === 10 || current.sl_grace_minutes === 15)
        ? current.sl_grace_minutes : 5;
      setStopMode(startMode);
      setGraceMinutes(startMinutes);
      initialStopRef.current = { mode: startMode, minutes: startMinutes };
      setSlQtyVal('');
      setTp1QtyVal('');
      setTp2QtyVal('');
      const startRunnerMode = current.runner_mode ?? 'trail';
      const startCascade = current.cascade_enabled ?? true;
      const startHoldEod = current.runner_hold_eod ?? false;
      setRunnerModeVal(startRunnerMode);
      setCascadeEnabledVal(startCascade);
      setRunnerHoldEodVal(startHoldEod);
      initialRunnerRef.current = { mode: startRunnerMode, cascade: startCascade, holdEod: startHoldEod };
      const startSl = current.sl_enabled !== false;
      const startTp = current.tp_enabled !== false;
      setSlEnabledVal(startSl);
      setTpEnabledVal(startTp);
      initialEnabledRef.current = { sl: startSl, tp: startTp };
    }
    wasVisibleRef.current = visible;
  }, [visible, current]);

  const entry = current.entry_premium;

  const validateAndSubmit = async () => {
    const stop = stopVal ? parseFloat(stopVal) : undefined;
    const tp1 = tp1Val ? parseFloat(tp1Val) : undefined;
    const tp2 = tp2Val ? parseFloat(tp2Val) : undefined;

    if (stop !== undefined && (isNaN(stop) || stop <= 0)) {
      Alert.alert('Invalid', 'Stop loss must be a positive price.');
      return;
    }
    // TP1/TP2 inputs are locked (non-editable) once that target has already
    // been hit, but they still carry their pre-filled value into this
    // validation — so without these hit-checks, raising the stop past an
    // already-filled target (e.g. trailing SL up to lock in TP1 profit)
    // would be rejected using a TP value the user isn't even editing.
    if (!current.tp1_hit && tp1 !== undefined && !isNaN(tp1) && tp1 <= (stop ?? current.hard_stop)) {
      Alert.alert('Invalid', 'TP1 must be above the stop loss.');
      return;
    }
    if (tp1 !== undefined && !isNaN(tp1) && entry > 0 && tp1 <= entry) {
      Alert.alert('Invalid', 'TP1 must be above your entry premium.');
      return;
    }
    if (tp2Editable && !current.tp2_hit && tp2 !== undefined && !isNaN(tp2) && tp2 <= (stop ?? current.hard_stop)) {
      Alert.alert('Invalid', 'TP2 must be above the stop loss.');
      return;
    }
    if (tp2Editable && tp2 !== undefined && tp1 !== undefined && !isNaN(tp2) && !isNaN(tp1) && tp2 <= tp1) {
      Alert.alert('Invalid', 'TP2 must be above TP1.');
      return;
    }

    const qtyRemaining = current.qty_remaining ?? 0;
    const parseQty = (raw: string): number | undefined => raw ? parseInt(raw, 10) : undefined;
    const slQty  = parseQty(slQtyVal);
    const tp1Qty = parseQty(tp1QtyVal);
    const tp2Qty = parseQty(tp2QtyVal);
    for (const [label, qty] of [['Stop-loss', slQty], ['TP1', tp1Qty], ['TP2', tp2Qty]] as const) {
      if (qty !== undefined && (isNaN(qty) || qty < 1 || qty > qtyRemaining)) {
        Alert.alert('Invalid', `${label} quantity must be between 1 and ${qtyRemaining}.`);
        return;
      }
    }

    // Turning Stop Loss/Take Profit back ON needs a real, reachable price —
    // either typed in this same edit, or already set from before it was
    // disabled (backend re-validates this too, see ExitManager.apply_
    // overrides, but catching it here avoids a round-trip for the common case).
    const slChanged = slEnabledVal !== initialEnabledRef.current.sl;
    const tpChanged = tpEnabledVal !== initialEnabledRef.current.tp;
    if (slChanged && slEnabledVal && stop === undefined && !(current.hard_stop > 0)) {
      Alert.alert('Stop Loss Price Required', 'Enter a stop-loss price to turn Stop Loss back on.');
      return;
    }
    if (tpChanged && tpEnabledVal && tp1 === undefined && !(current.tp1 > entry)) {
      Alert.alert('Take Profit Price Required', 'Enter a TP1 price to turn Take Profit back on.');
      return;
    }

    const payload: Parameters<typeof onSubmit>[0] = {};
    if (stop !== undefined && !isNaN(stop)) payload.hard_stop = stop;
    if (tp1 !== undefined && !isNaN(tp1)) payload.tp1 = tp1;
    if (tp2Editable && tp2 !== undefined && !isNaN(tp2)) payload.tp2 = tp2;
    if (slQty !== undefined) payload.sl_qty = slQty;
    if (tp1Qty !== undefined) payload.tp1_qty = tp1Qty;
    if (tp2Editable && tp2Qty !== undefined) payload.tp2_qty = tp2Qty;
    if (slChanged) payload.sl_enabled = slEnabledVal;
    if (tpChanged) payload.tp_enabled = tpEnabledVal;

    // Only send sl_grace_minutes if the stop type actually changed from what
    // it was when the sheet opened — same "sparse payload" convention as
    // every other field here.
    const initial = initialStopRef.current;
    const stopTypeChanged = initial.mode !== stopMode || (stopMode === 'TIMER' && initial.minutes !== graceMinutes);
    if (stopTypeChanged) {
      payload.sl_grace_minutes = stopMode === 'TIMER' ? graceMinutes : null;
    }

    const initialRunner = initialRunnerRef.current;
    const runnerModeChanged = canSplit && runnerModeVal !== initialRunner.mode;
    const cascadeChanged = canSplit && cascadeEnabledVal !== initialRunner.cascade;
    const holdEodChanged = runnerHoldEodVal !== initialRunner.holdEod;
    if (runnerModeChanged) payload.runner_mode = runnerModeVal;
    if (cascadeChanged) payload.cascade_enabled = cascadeEnabledVal;
    if (holdEodChanged) payload.runner_hold_eod = runnerHoldEodVal;

    if (!Object.keys(payload).length) {
      Alert.alert('No changes', 'Enter at least one value to update.');
      return;
    }

    // Runner/cascade changes affect how this live position exits from here
    // on — confirm explicitly rather than letting it slip through alongside
    // an otherwise-routine stop/TP price edit.
    if (runnerModeChanged || cascadeChanged || holdEodChanged) {
      Alert.alert(
        'Change Exit Behavior?',
        `This changes how ${ticker}'s remaining runner is managed for the rest of this trade.`,
        [
          { text: 'Cancel', style: 'cancel' },
          { text: 'Confirm', onPress: () => onSubmit(payload) },
        ],
      );
      return;
    }

    await onSubmit(payload);
  };

  const handleToggleHidden = () => {
    if (!onToggleHidden) return;
    if (hidden) {
      onToggleHidden();
      return;
    }
    Alert.alert(
      'Hide This Trade?',
      `${ticker} will no longer show on the Dashboard or Live Positions until you unhide it from this same Edit menu.`,
      [
        { text: 'Cancel', style: 'cancel' },
        { text: 'Hide', onPress: () => onToggleHidden() },
      ],
    );
  };

  const pctLabel = (abs: number | undefined) => {
    if (!abs || !entry) return '';
    const pct = ((abs - entry) / entry) * 100;
    return `${pct >= 0 ? '+' : ''}${pct.toFixed(1)}%`;
  };

  return (
    <Modal visible={visible} animationType="slide" presentationStyle="pageSheet" onRequestClose={onClose}>
      <SafeAreaView style={{ flex: 1, backgroundColor: colors.background }}>
        {/* Header — Update button lives here too so a change can be
            submitted without scrolling all the way down past every
            section. Bottom button stays for the natural end-of-form flow. */}
        <View style={{ flexDirection: 'row', alignItems: 'center', padding: 16, borderBottomWidth: 1, borderColor: colors.border }}>
          <TouchableOpacity onPress={onClose} style={{ marginRight: 12 }}>
            <Ionicons name="close" size={24} color={colors.text} />
          </TouchableOpacity>
          <View style={{ flex: 1 }}>
            <Text style={{ color: colors.text, fontSize: 17, fontWeight: '700' }}>Edit Stop / Target</Text>
            <Text style={{ color: colors.textSecondary, fontSize: 12, marginTop: 1 }}>
              {ticker} · entry ${entry.toFixed(2)}
              {current.qty_remaining != null ? ` · ${current.qty_remaining} contract${current.qty_remaining !== 1 ? 's' : ''}` : ''}
            </Text>
          </View>
          <TouchableOpacity
            onPress={validateAndSubmit}
            disabled={isLoading}
            style={{
              backgroundColor: isLoading ? colors.border : colors.accent,
              borderRadius: 10,
              paddingHorizontal: 14,
              paddingVertical: 9,
              marginLeft: 10,
            }}
          >
            <Text style={{ color: colors.accentForeground ?? '#fff', fontSize: 14, fontWeight: '700' }}>
              {isLoading ? 'Updating…' : 'Update'}
            </Text>
          </TouchableOpacity>
        </View>

        <ScrollView contentContainerStyle={{ padding: 16 }}>

          {/* Stop Type — Hard Stop fires the instant price touches the stop;
              SL Timer waits 5/10/15 min to see if it recovers first. Lives
              above the Stop Loss price section since it governs how that
              price actually behaves. */}
          <Text style={{ color: colors.textSecondary, fontSize: 11, fontWeight: '600', letterSpacing: 0.8, marginBottom: 10 }}>
            STOP TYPE
          </Text>
          <View style={{ backgroundColor: colors.surface, borderRadius: 12, padding: 14, marginBottom: 20, borderWidth: 1, borderColor: colors.border, gap: 12 }}>
            <View style={{ flexDirection: 'row', borderRadius: 10, borderWidth: 1, borderColor: colors.border, padding: 3, gap: 3 }}>
              {([['HARD', 'Hard Stop'], ['TIMER', 'SL Timer']] as const).map(([m, label]) => {
                const active = stopMode === m;
                return (
                  <TouchableOpacity
                    key={m}
                    onPress={() => setStopMode(m)}
                    activeOpacity={0.75}
                    style={{ flex: 1, alignItems: 'center', paddingVertical: 9, borderRadius: 8, backgroundColor: active ? colors.accent + '22' : 'transparent' }}
                  >
                    <Text style={{ fontSize: 13, fontWeight: '700', color: active ? colors.accent : colors.textSecondary }}>
                      {label}
                    </Text>
                  </TouchableOpacity>
                );
              })}
            </View>
            {stopMode === 'TIMER' && (
              <View style={{ flexDirection: 'row', gap: 8 }}>
                {GRACE_OPTIONS.map(m => {
                  const active = graceMinutes === m;
                  return (
                    <TouchableOpacity
                      key={m}
                      onPress={() => setGraceMinutes(m)}
                      activeOpacity={0.75}
                      style={{
                        flex: 1, alignItems: 'center', paddingVertical: 8, borderRadius: 8,
                        borderWidth: 1, borderColor: active ? colors.accent : colors.border,
                        backgroundColor: active ? colors.accent + '14' : colors.background,
                      }}
                    >
                      <Text style={{ fontSize: 13, fontWeight: '700', color: active ? colors.accent : colors.text }}>
                        {m} min
                      </Text>
                    </TouchableOpacity>
                  );
                })}
              </View>
            )}
            {stopMode === 'TIMER' && (
              <Text style={{ color: colors.textSecondary, fontSize: 11, lineHeight: 15 }}>
                Stop still fires at the price below, but waits {graceMinutes} min to see if it recovers before force-selling.
              </Text>
            )}
          </View>

          {/* Stop Loss */}
          <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 }}>
            <Text style={{ color: colors.textSecondary, fontSize: 11, fontWeight: '600', letterSpacing: 0.8 }}>
              STOP LOSS
            </Text>
            <View style={{ flexDirection: 'row', alignItems: 'center', gap: 6 }}>
              <Text style={{ color: colors.textSecondary, fontSize: 11, fontWeight: '600' }}>
                {slEnabledVal ? 'Enabled' : 'Disabled'}
              </Text>
              <Switch
                value={slEnabledVal}
                onValueChange={setSlEnabledVal}
                trackColor={{ false: colors.border, true: '#FF453A55' }}
                thumbColor={slEnabledVal ? '#FF453A' : undefined}
              />
            </View>
          </View>
          <View style={{
            backgroundColor: colors.surface, borderRadius: 12, padding: 14, marginBottom: 20,
            borderWidth: 1, borderColor: colors.border, gap: 12, opacity: slEnabledVal ? 1 : 0.5,
          }}>
            {!slEnabledVal && (
              <Text style={{ color: colors.textSecondary, fontSize: 12, lineHeight: 16 }}>
                No stop loss — this runner rides its own course, including into close. Set a price below and toggle back on any time.
              </Text>
            )}
            <View>
              <View style={{ flexDirection: 'row', justifyContent: 'space-between', marginBottom: 6 }}>
                <Text style={{ color: colors.textSecondary, fontSize: 12 }}>Current: ${current.hard_stop.toFixed(2)}</Text>
                <Text style={{ color: '#FF453A', fontSize: 12 }}>{pctLabel(current.hard_stop)}</Text>
              </View>
              <View style={{ flexDirection: 'row', alignItems: 'center', gap: 10 }}>
                <TextInput
                  value={stopVal}
                  onChangeText={setStopVal}
                  keyboardType="decimal-pad"
                  placeholder={current.hard_stop.toFixed(2)}
                  placeholderTextColor={colors.textTertiary}
                  style={{
                    flex: 1,
                    backgroundColor: colors.background,
                    borderRadius: 10,
                    padding: 12,
                    color: '#FF453A',
                    fontSize: 18,
                    fontWeight: '700',
                    borderWidth: 1,
                    borderColor: stopVal ? '#FF453A44' : colors.border,
                  }}
                />
                {stopVal && entry > 0 && (
                  <Text style={{ color: '#FF453A', fontSize: 13, fontWeight: '600', minWidth: 52, textAlign: 'right' }}>
                    {pctLabel(parseFloat(stopVal))}
                  </Text>
                )}
              </View>
            </View>
            {canSplit && (
              <AdvancedQtyRow
                label="Qty to sell"
                value={slQtyVal}
                onChangeText={setSlQtyVal}
                max={current.qty_remaining ?? 0}
                color="#FF453A"
                colors={colors}
              />
            )}
          </View>

          {/* TP1 — the enable toggle here governs Take Profit as a whole
              (TP1 + TP2 both), same convention as the entry-time toggle:
              TP2 can never fire without TP1 first, so one flag covers both. */}
          <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 }}>
            <Text style={{ color: colors.textSecondary, fontSize: 11, fontWeight: '600', letterSpacing: 0.8 }}>
              TAKE PROFIT{current.tp1_hit ? '  ✓ TP1 HIT' : ''}
            </Text>
            {!current.tp1_hit && (
              <View style={{ flexDirection: 'row', alignItems: 'center', gap: 6 }}>
                <Text style={{ color: colors.textSecondary, fontSize: 11, fontWeight: '600' }}>
                  {tpEnabledVal ? 'Enabled' : 'Disabled'}
                </Text>
                <Switch
                  value={tpEnabledVal}
                  onValueChange={setTpEnabledVal}
                  trackColor={{ false: colors.border, true: '#10B98155' }}
                  thumbColor={tpEnabledVal ? '#10B981' : undefined}
                />
              </View>
            )}
          </View>
          <View style={{
            backgroundColor: colors.surface, borderRadius: 12, padding: 14, marginBottom: 20, gap: 12,
            borderWidth: 1, borderColor: current.tp1_hit ? '#10B98133' : colors.border,
            opacity: current.tp1_hit ? 0.6 : (tpEnabledVal ? 1 : 0.5),
          }}>
            {!tpEnabledVal && !current.tp1_hit && (
              <Text style={{ color: colors.textSecondary, fontSize: 12, lineHeight: 16 }}>
                No take profit — this runner rides its own course, including into close. Set a TP1 price below and toggle back on any time.
              </Text>
            )}
            <View>
              <View style={{ flexDirection: 'row', justifyContent: 'space-between', marginBottom: 6 }}>
                <Text style={{ color: colors.textSecondary, fontSize: 12 }}>Current: ${current.tp1.toFixed(2)}</Text>
                <Text style={{ color: '#10B981', fontSize: 12 }}>{pctLabel(current.tp1)}</Text>
              </View>
              <View style={{ flexDirection: 'row', alignItems: 'center', gap: 10 }}>
                <TextInput
                  value={tp1Val}
                  onChangeText={setTp1Val}
                  keyboardType="decimal-pad"
                  placeholder={current.tp1.toFixed(2)}
                  placeholderTextColor={colors.textTertiary}
                  editable={!current.tp1_hit}
                  style={{
                    flex: 1,
                    backgroundColor: colors.background,
                    borderRadius: 10,
                    padding: 12,
                    color: '#10B981',
                    fontSize: 18,
                    fontWeight: '700',
                    borderWidth: 1,
                    borderColor: tp1Val ? '#10B98144' : colors.border,
                  }}
                />
                {tp1Val && entry > 0 && (
                  <Text style={{ color: '#10B981', fontSize: 13, fontWeight: '600', minWidth: 52, textAlign: 'right' }}>
                    {pctLabel(parseFloat(tp1Val))}
                  </Text>
                )}
              </View>
            </View>
            {canSplit && (
              <AdvancedQtyRow
                label="Qty to sell"
                value={tp1QtyVal}
                onChangeText={setTp1QtyVal}
                max={current.qty_remaining ?? 0}
                color="#10B981"
                colors={colors}
                disabled={current.tp1_hit}
              />
            )}
          </View>

          {/* TP2 — hidden entirely when unreachable (1-contract entry, or a
              profile that opts out), same gate the position card itself uses. */}
          {tp2Editable && (
            <>
              <Text style={{ color: colors.textSecondary, fontSize: 11, fontWeight: '600', letterSpacing: 0.8, marginBottom: 10 }}>
                TAKE PROFIT 2 (OPTIONAL){current.tp2_hit ? '  ✓ HIT' : ''}
              </Text>
              <View style={{
                backgroundColor: colors.surface, borderRadius: 12, padding: 14, marginBottom: 28, gap: 12,
                borderWidth: 1, borderColor: current.tp2_hit ? '#10B98133' : colors.border,
                opacity: current.tp2_hit ? 0.6 : 1,
              }}>
                <View>
                  <View style={{ flexDirection: 'row', justifyContent: 'space-between', marginBottom: 6 }}>
                    <Text style={{ color: colors.textSecondary, fontSize: 12 }}>
                      Current: {current.tp2 ? `$${current.tp2.toFixed(2)}` : 'Not set'}
                    </Text>
                    {current.tp2 && (
                      <Text style={{ color: '#F59E0B', fontSize: 12 }}>{pctLabel(current.tp2)}</Text>
                    )}
                  </View>
                  <View style={{ flexDirection: 'row', alignItems: 'center', gap: 10 }}>
                    <TextInput
                      value={tp2Val}
                      onChangeText={setTp2Val}
                      keyboardType="decimal-pad"
                      placeholder={current.tp2 ? current.tp2.toFixed(2) : 'e.g. 0.65'}
                      placeholderTextColor={colors.textTertiary}
                      editable={!current.tp2_hit}
                      style={{
                        flex: 1,
                        backgroundColor: colors.background,
                        borderRadius: 10,
                        padding: 12,
                        color: '#F59E0B',
                        fontSize: 18,
                        fontWeight: '700',
                        borderWidth: 1,
                        borderColor: tp2Val ? '#F59E0B44' : colors.border,
                      }}
                    />
                    {tp2Val && entry > 0 && (
                      <Text style={{ color: '#F59E0B', fontSize: 13, fontWeight: '600', minWidth: 52, textAlign: 'right' }}>
                        {pctLabel(parseFloat(tp2Val))}
                      </Text>
                    )}
                  </View>
                </View>
                {canSplit && (
                  <AdvancedQtyRow
                    label="Qty to sell"
                    value={tp2QtyVal}
                    onChangeText={setTp2QtyVal}
                    max={current.qty_remaining ?? 0}
                    color="#F59E0B"
                    colors={colors}
                    disabled={current.tp2_hit}
                  />
                )}
              </View>
            </>
          )}

          {/* Runner / Cascade — only shown once there's an actual runner to
              manage (qty_remaining > 1); see canSplit above. Placed above
              Hide This Trade, same spot the request asked for. */}
          {(current.qty_remaining ?? 0) >= 1 && (
            <>
              <Text style={{ color: colors.textSecondary, fontSize: 11, fontWeight: '600', letterSpacing: 0.8, marginBottom: 10 }}>
                RUNNER MANAGEMENT
              </Text>
              <View style={{ backgroundColor: colors.surface, borderRadius: 12, padding: 14, marginBottom: 20, borderWidth: 1, borderColor: colors.border, gap: 14 }}>
                {canSplit && (<>
                <View>
                  <Text style={{ color: colors.textSecondary, fontSize: 12, marginBottom: 8 }}>
                    Runner exit style — how the last contract is protected once TP1 hits.
                  </Text>
                  <View style={{ flexDirection: 'row', borderRadius: 10, borderWidth: 1, borderColor: colors.border, padding: 3, gap: 3 }}>
                    {RUNNER_MODE_OPTIONS.map(({ key, label }) => {
                      const active = runnerModeVal === key;
                      return (
                        <TouchableOpacity
                          key={key}
                          onPress={() => setRunnerModeVal(key)}
                          activeOpacity={0.75}
                          style={{ flex: 1, alignItems: 'center', paddingVertical: 9, borderRadius: 8, backgroundColor: active ? '#A855F722' : 'transparent' }}
                        >
                          <Text style={{ fontSize: 13, fontWeight: '700', color: active ? '#A855F7' : colors.textSecondary }}>
                            {label}
                          </Text>
                        </TouchableOpacity>
                      );
                    })}
                  </View>
                </View>
                <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', borderTopWidth: 1, borderTopColor: colors.border, paddingTop: 12 }}>
                  <View style={{ flex: 1, marginRight: 10 }}>
                    <Text style={{ color: colors.text, fontSize: 13, fontWeight: '600' }}>Cascade Exit</Text>
                    <Text style={{ color: colors.textSecondary, fontSize: 11, marginTop: 1 }}>
                      Partial-sell on consecutive against-the-trade candles. Never sells the last runner contract.
                    </Text>
                  </View>
                  <Switch
                    value={cascadeEnabledVal}
                    onValueChange={setCascadeEnabledVal}
                    trackColor={{ false: colors.border, true: '#A855F755' }}
                    thumbColor={cascadeEnabledVal ? '#A855F7' : undefined}
                  />
                </View>
                </>)}
                <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', borderTopWidth: canSplit ? 1 : 0, borderTopColor: colors.border, paddingTop: canSplit ? 12 : 0 }}>
                  <View style={{ flex: 1, marginRight: 10 }}>
                    <Text style={{ color: colors.text, fontSize: 13, fontWeight: '600' }}>Hold Runner to EOD</Text>
                    <Text style={{ color: colors.textSecondary, fontSize: 11, marginTop: 1 }}>
                      After TP1, trail / cascade / breakeven stop won't sell the runner — it rides to the EOD close. Outer floor and manual sell still apply.
                    </Text>
                  </View>
                  <Switch
                    value={runnerHoldEodVal}
                    onValueChange={setRunnerHoldEodVal}
                    trackColor={{ false: colors.border, true: '#A855F755' }}
                    thumbColor={runnerHoldEodVal ? '#A855F7' : undefined}
                  />
                </View>
              </View>
            </>
          )}

          {onToggleHidden && (
            <TouchableOpacity
              onPress={handleToggleHidden}
              disabled={isTogglingHidden}
              style={{
                marginTop: 4,
                borderRadius: 12,
                padding: 14,
                alignItems: 'center',
                borderWidth: 1,
                borderColor: colors.border,
                backgroundColor: isTogglingHidden ? colors.border : 'transparent',
              }}
            >
              <Text style={{ color: colors.textSecondary, fontSize: 14, fontWeight: '600' }}>
                {isTogglingHidden
                  ? (hidden ? 'Unhiding…' : 'Hiding…')
                  : (hidden ? 'Unhide This Trade' : 'Hide This Trade')}
              </Text>
            </TouchableOpacity>
          )}
        </ScrollView>
      </SafeAreaView>
    </Modal>
  );
}

function AdvancedQtyRow({ label, value, onChangeText, max, color, colors, disabled }: {
  label: string;
  value: string;
  onChangeText: (v: string) => void;
  max: number;
  color: string;
  colors: any;
  disabled?: boolean;
}) {
  return (
    <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 10, borderTopWidth: 1, borderTopColor: colors.border, paddingTop: 12, opacity: disabled ? 0.5 : 1 }}>
      <Text style={{ color: colors.textSecondary, fontSize: 12, flex: 1 }}>{label}</Text>
      <TextInput
        value={value}
        onChangeText={onChangeText}
        keyboardType="number-pad"
        editable={!disabled}
        placeholder={`of ${max}`}
        placeholderTextColor={colors.textTertiary}
        style={{
          width: 70,
          textAlign: 'center',
          backgroundColor: colors.background,
          borderRadius: 8,
          paddingVertical: 8,
          color,
          fontSize: 15,
          fontWeight: '700',
          borderWidth: 1,
          borderColor: value ? color + '55' : colors.border,
        }}
      />
    </View>
  );
}
