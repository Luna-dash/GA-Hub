/** Single registry of browser-storage keys owned by the web UI.
 *
 * Every localStorage key (and the sessionStorage namespace) lives here so
 * duplicates and collisions are visible in one place (review: scattered key
 * literals). Values are frozen historical names — two predate the `gahub.`
 * prefix convention and must not change, because renaming would orphan
 * saved user preferences.
 */
export const storageKeys = {
  /** LiveChat: last active session id, restored on boot. */
  currentSessionId: 'gahub.currentSessionId',
  /** SidebarNav: '1' = navigation sidebar collapsed. */
  sidebarCollapsed: 'gahub.sidebar.collapsed',
  /** ConversationIndexRail: 'true' = conversation index rail collapsed. */
  conversationIndexCollapsed: 'gahub.conversationIndexCollapsed',
  /** SessionRail: per-session completed-run bookkeeping (JSON object). */
  sessionRailSeenCompletedRuns: 'gahub.sessionRailSeenCompletedRuns',
  /** SessionRail: per-session unread terminal runs (JSON object). */
  sessionRailUnreadRuns: 'gahub.sessionRailUnreadRuns',
  /** SessionRail: terminal state per session id (JSON object). */
  sessionRailTerminalState: 'gahub.sessionRailTerminalState',
  /** SessionRail: collapsed rail groups (JSON object). */
  sessionRailGroupCollapse: 'gahub.sessionRailGroupCollapse',
  /** SessionRail: groups in "show all" state — v3 tri-state companion of
   * sessionRailGroupCollapse (JSON object; the two flags are written mutually
   * exclusively, absent = default three-item preview). */
  sessionRailGroupShowAll: 'gahub.sessionRailGroupShowAll',
  /** SessionRail: pinned group keys in pin order (JSON string array). */
  sessionRailGroupPinned: 'gahub.sessionRailGroupPinned',
  /** LEGACY: pre-terminal-state recent-activity list, removed on boot. */
  sessionRailLegacyRecentActivity: 'gahub.sessionRailRecentActivity',
  /** Conductor: 'true' = subagent model switcher locked to engine default. */
  conductorSubagentModelLocked: 'gahub.conductor.subagentModelLocked.v1',
  /** config/navigation.ts: ordering/visibility preferences (JSON). */
  navPreferences: 'gahub.nav.preferences.v1',
  /** useSharedModelSelection: preferred LLM bindings (string keys). */
  modelSelectionMainLlm: 'gahub.modelSelection.mainLlmKey.v1',
  modelSelectionSubagentLlm: 'gahub.modelSelection.subagentLlmKey.v1',
  /** chatAppearance: chat font-scale percent (number-as-string). */
  chatFontScale: 'gahub.chat-font-scale',
  /** Relative to the desktop baseline (legacy chat scale 90%). */
  chatFontScaleRelative: 'gahub.chat-font-scale.relative.v2',
  /** railAppearance: rail title font-scale percent (number-as-string). */
  railTitleScale: 'gahub.rail-title-scale',
  /** Relative to the desktop baseline (legacy title scale 60%). */
  railTitleScaleRelative: 'gahub.rail-title-scale.relative.v2',
  /** fontLoader: cached font pack mode & bold strategy for zero-flash boot. */
  fontAppearanceCache: 'gahub.fontAppearance.v1',
  /** themeAppearance: selected UI palette preset id. */
  uiTheme: 'gahub.uiTheme.v1',
  /** themeAppearance: selected paper texture mode ('fiber' | 'cotton' | 'none'). */
  uiPaperTexture: 'gahub.uiPaperTexture.v1',
  /** chatPerformance: '1' = performance mode enabled. */
  chatPerformance: 'gahub.chatPerformance',
  /** AntiTaskProgress: 'summary' | 'bilingual' | 'original' for Agy thought blocks. */
  agyThoughtTranslationMode: 'gahub.agyThoughtTranslationMode.v1',
  /** AntiTaskProgress: persisted summary/bilingual thought translations LRU. */
  agyThoughtTranslations: 'gahub.agyThoughtTranslations.v1',
  /** AntiTaskChecklistDock: persisted Chinese progress step/focus translations LRU. */
  agyProgressTranslations: 'gahub.agyProgressTranslations.v1',
  /** ThemeTasks: per-session report expanded state ('open'/'closed'). */
  themeCompletions: 'gahub.themeCompletions.v1',
  themeReportPrefix: 'gahub.theme-report:',
  themeInstructionsPrefix: 'gahub.theme-instructions:',
  /** LEGACY pre-`gahub.` prefixes — frozen so saved prefs keep working. */
  desktopNotifications: 'ga.desktopNotifications.v1',
  /** main.tsx: dynamic-import chunk reload guard (epoch timestamp). */
  chunkReloadAt: 'ga-hub:chunk-reload-at',
} as const

/** pageState.ts namespace prefix (sessionStorage, per-page key/values). */
export const pageStatePrefix = 'gahub.pageState.v1:'

/** Historical ThemeTasks key, retained only for backwards-compatible reads. */
const legacyThemeReportPrefix = 'theme-report:'

export function readThemeReportExpanded(sessionId: string): boolean {
  try {
    const key = storageKeys.themeReportPrefix + sessionId
    const current = localStorage.getItem(key)
    if (current !== null) return current !== 'closed'
    const legacy = localStorage.getItem(legacyThemeReportPrefix + sessionId)
    if (legacy !== null) {
      try { localStorage.setItem(key, legacy) } catch { /* keep reading legacy if storage is full */ }
    }
    return legacy !== 'closed'
  } catch { return true }
}

export function writeThemeReportExpanded(sessionId: string, expanded: boolean): void {
  try {
    localStorage.setItem(storageKeys.themeReportPrefix + sessionId, expanded ? 'open' : 'closed')
  } catch { /* optional preference */ }
}
