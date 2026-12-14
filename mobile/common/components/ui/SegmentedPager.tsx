import React, { useState, useEffect, useCallback } from 'react';
import { View, Text, TouchableOpacity, StyleSheet, Animated, useWindowDimensions } from 'react-native';
import { TabView, type NavigationState, type SceneRendererProps } from 'react-native-tab-view';
import { useThemeColors } from '@/lib/useColorScheme';

export interface SegmentedPagerRoute {
  key: string;
  label: string;
}

interface Props {
  routes: SegmentedPagerRoute[];
  renderScene: (key: string) => React.ReactNode;
  /**
   * Externally-driven active page (e.g. from a `?section=` deep link). When
   * this changes to a key not currently active, the pager jumps to it.
   * Uncontrolled otherwise — normal swipe/tap navigation is all internal state.
   */
  activeKey?: string | null;
  onIndexChange?: (key: string) => void;
}

/**
 * Shared swipeable "top tabs" pager — slim text tabs with an animated
 * underline indicator (Header C, Kareem's pick Dec 14, 2026, replacing the
 * pill segment row) + real swipe-gesture paging (react-native-tab-view).
 * Used identically by the ORB and Accounts bottom tabs to page between
 * their sub-screens, so the header reads as one typographic system
 * app-wide instead of stacked pill menus.
 */
export function SegmentedPager({ routes, renderScene, activeKey, onIndexChange }: Props) {
  const colors = useThemeColors();
  const layout = useWindowDimensions();
  const [index, setIndex] = useState(0);

  // Jump to the externally-requested page (deep link) whenever it names a
  // route not already active — e.g. Menu → "ORB / Trade Log".
  useEffect(() => {
    if (!activeKey) return;
    const targetIndex = routes.findIndex(r => r.key === activeKey);
    if (targetIndex >= 0 && targetIndex !== index) setIndex(targetIndex);
  // Only re-sync when the requested key changes, not on every local swipe.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeKey, routes]);

  const handleIndexChange = useCallback((next: number) => {
    setIndex(next);
    onIndexChange?.(routes[next]?.key);
  }, [routes, onIndexChange]);

  const navigationState: NavigationState<SegmentedPagerRoute> = { index, routes };

  return (
    <TabView
      navigationState={navigationState}
      onIndexChange={handleIndexChange}
      initialLayout={{ width: layout.width, height: 0 }}
      lazy
      lazyPreloadDistance={1}
      renderScene={({ route }) => <>{renderScene(route.key)}</>}
      renderTabBar={props => (
        <UnderlineTabBar {...props} colors={colors} onSelect={handleIndexChange} />
      )}
      style={{ backgroundColor: colors.background }}
    />
  );
}

function UnderlineTabBar({
  navigationState, position, colors, onSelect,
}: SceneRendererProps & {
  navigationState: NavigationState<SegmentedPagerRoute>;
  colors: ReturnType<typeof useThemeColors>;
  onSelect: (index: number) => void;
}) {
  const [rowWidth, setRowWidth] = useState(0);
  const count = navigationState.routes.length;
  const segmentWidth = count > 0 ? rowWidth / count : 0;

  // `position` tracks the swipe continuously (e.g. 1.35 mid-swipe between
  // pages 1 and 2) — interpolating it directly is what makes the underline
  // slide in real time with the gesture instead of snapping at release.
  const translateX = position.interpolate({
    inputRange: navigationState.routes.map((_, i) => i),
    outputRange: navigationState.routes.map((_, i) => i * segmentWidth),
  });

  return (
    <View style={[styles.wrap, { borderBottomColor: colors.border }]}>
      <View
        style={styles.tabRow}
        onLayout={e => setRowWidth(e.nativeEvent.layout.width)}
      >
        {navigationState.routes.map((route, i) => {
          const active = i === navigationState.index;
          return (
            <TouchableOpacity
              key={route.key}
              onPress={() => onSelect(i)}
              activeOpacity={0.8}
              style={styles.tab}
              accessibilityRole="tab"
              accessibilityState={{ selected: active }}
            >
              <Text
                style={[
                  styles.tabText,
                  { color: active ? colors.text : colors.textTertiary, fontWeight: active ? '700' : '600' },
                ]}
                numberOfLines={1}
                adjustsFontSizeToFit
                minimumFontScale={0.75}
              >
                {route.label}
              </Text>
            </TouchableOpacity>
          );
        })}
        {segmentWidth > 0 && (
          <Animated.View
            pointerEvents="none"
            style={[
              styles.underlineTrack,
              { width: segmentWidth, transform: [{ translateX }] },
            ]}
          >
            <View style={[styles.underline, { backgroundColor: colors.accent }]} />
          </Animated.View>
        )}
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  wrap: {
    paddingHorizontal: 16,
    borderBottomWidth: StyleSheet.hairlineWidth,
  },
  // No padding/gap — each tab is exactly rowWidth/count wide and contiguous,
  // so `index * segmentWidth` lines up exactly with the animated underline.
  tabRow: {
    flexDirection: 'row',
  },
  tab: {
    flex: 1,
    alignItems: 'center',
    justifyContent: 'center',
    paddingTop: 12,
    paddingBottom: 10,
    paddingHorizontal: 2,
  },
  tabText: {
    fontSize: 13,
  },
  // Full-segment track sliding with the swipe; the visible bar is inset so
  // neighbouring tabs don't read as one continuous line.
  underlineTrack: {
    position: 'absolute',
    bottom: 0,
    left: 0,
    paddingHorizontal: 12,
  },
  underline: {
    height: 2,
    borderRadius: 1,
  },
});
