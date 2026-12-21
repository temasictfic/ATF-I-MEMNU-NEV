import { create } from 'zustand'
import type { AppSettings, DatabaseConfig, ExcludableCategory, MlExclusionPrediction } from '../api/types'
import { api } from '../api/rest-client'
import {
  SETTINGS_ERROR_FLASH_MS,
  SETTINGS_SAVED_FLASH_MS,
} from '../constants/timings'
import i18n from '../i18n'
import { parseExclusionList, type ExclusionEntry } from '../utils/exclusion-list'
import {
  buildExclusionConfig,
  DEFAULT_EXCLUSION_CATEGORIES,
  normalizeExclusionCacheKey,
} from '../verification/exclusion'
import { hostAPI } from '../host/bridge'

export const DEFAULT_EXCLUSION_LIST_URL =
  'https://docs.google.com/spreadsheets/d/e/2PACX-1vS-DWUY4jAnn2b-DSVeLw7-kVT3pE77ZP-lnP47yt73WojeJJuUTmUPDoxLQQ3lIc0kvdUV8c87fWAY/pub?gid=355872624&single=true&output=tsv'
export const DEFAULT_EXCLUSION_EDIT_URL =
  'https://docs.google.com/spreadsheets/d/1-d9yoAdZJAD64XZOIPy2vMc314s9jsUGVwZV5uqnx1E/edit?usp=sharing'

// Must mirror backend `AppSettings.default().databases` in
// `backend/models/settings.py`. The backend is authoritative — these are
// only the seed values shown until the initial /settings GET resolves.
export const defaultDatabases: DatabaseConfig[] = [
  { id: 'crossref', name: 'Crossref', enabled: true },
  { id: 'openalex', name: 'OpenAlex', enabled: true },
  { id: 'openaire', name: 'OpenAIRE', enabled: true },
  { id: 'europe_pmc', name: 'Europe PMC', enabled: true },
  { id: 'arxiv', name: 'arXiv', enabled: true },
  { id: 'pubmed', name: 'PubMed', enabled: true },
  { id: 'semantic_scholar', name: 'Semantic Scholar', enabled: true },
  { id: 'trdizin', name: 'TRDizin', enabled: true },
  { id: 'open_library', name: 'Open Library', enabled: true },
  { id: 'base', name: 'BASE', enabled: false },
  { id: 'wos', name: 'Web of Science', enabled: false },
]

export const defaultDatabaseIds: ReadonlySet<string> = new Set(
  defaultDatabases.map(db => db.id),
)

interface SettingsState {
  settings: AppSettings
  // True once loadSettings has finished (success or failure). Mutators
  // gate the autosave on this flag so user edits made before the initial
  // load resolves don't get persisted as partial-defaults; the load's
  // set() will overwrite with server values, and from then on edits
  // autosave normally.
  settingsLoaded: boolean
  saveStatus: 'idle' | 'saving' | 'saved' | 'error'
  // Parsed contents of the exclusion list (renderer-only — not persisted
  // to backend). Fetched from the configured URL on startup and on
  // explicit update from the settings page. Falls back to local cache
  // when the URL is unreachable.
  exclusionEntries: ExclusionEntry[]
  exclusionLoadError: string | null
  exclusionFromCache: boolean
  exclusionLastUpdated: string | null
  // Lightweight ONNX citation-type exclusion classifier state (renderer-only).
  mlExclusionReady: boolean
  mlExclusionLoading: boolean
  mlExclusionError: string | null
  mlPredictions: Record<string, MlExclusionPrediction>
  mlInFlightKeys: ReadonlySet<string>
  loadSettings: () => Promise<void>
  updateSetting: <K extends keyof AppSettings>(key: K, value: AppSettings[K]) => void
  toggleExclusionCategory: (category: ExcludableCategory) => void
  refreshExclusionModelStatus: () => Promise<void>
  classifyExclusionTexts: (texts: string[]) => Promise<void>
  toggleDatabase: (dbId: string) => void
  removeDatabase: (dbId: string) => void
  reorderDatabases: (fromIdx: number, toIdx: number) => void
  updateApiKey: (key: string, value: string) => void
  connectOpenaire: (refreshToken: string) => Promise<{ ok: boolean; error?: string }>
  disconnectOpenaire: () => Promise<void>
  reloadExclusionList: (options?: { cacheOnly?: boolean }) => Promise<void>
  resetExclusionDefaults: () => void
}

// Auto-save debounce. Two durations: a short one for cheap, idempotent
// settings (database toggles, dropdowns) where the user wants quick
// feedback, and a longer one for api_keys / secrets where each keystroke
// would otherwise persist a half-typed token to disk + trigger an OpenAIRE
// cache invalidation. Timer is single-shot — the most recent caller's
// requested delay wins, which is the behaviour we want (a secret edit
// resets the cooldown to the longer interval).
const SETTINGS_AUTOSAVE_DEBOUNCE_MS = 500
const SECRETS_AUTOSAVE_DEBOUNCE_MS = 1500

let _saveTimer: ReturnType<typeof setTimeout> | null = null
let _savedTimer: ReturnType<typeof setTimeout> | null = null
// Fields that have changed since the last successful save. The debounced
// save reads the current value of each pending field from the store and
// PATCHes only those — never a full settings dump. This is the safety
// invariant: the backend only ever overwrites fields the renderer
// deliberately touched.
const _pendingFields = new Set<keyof AppSettings>()
// Database operations are applied optimistically and confirmed by the
// server. Only the newest operation's response may replace the list; an
// older one resolving late used to roll the list back (rapid toggles or
// reorders appeared to "undo" themselves).
let _dbOpSeq = 0
let _dbOpsInFlight = 0

// Merge a server echo into the local settings without clobbering what the
// user changed after the request was sent. The old code replaced the whole
// object, so characters typed into a field (e.g. an API key) while a save was
// in flight were lost, and the next save then persisted the reverted value.
function _mergeServerSettings(server: AppSettings): AppSettings {
  const local = useSettingsStore.getState().settings
  const merged: AppSettings = { ...server }
  for (const field of _pendingFields) {
    if (field === 'api_keys') {
      // Per key: keep the user's in-progress values, but take keys only the
      // server manages (the OpenAIRE token is set via connect/disconnect,
      // never typed into api_keys locally).
      const { openaire: _localOpenaire, ...localKeys } = local.api_keys ?? {}
      merged.api_keys = { ...(server.api_keys ?? {}), ...localKeys }
      continue
    }
    ;(merged as unknown as Record<string, unknown>)[field] = local[field]
  }
  if (_dbOpsInFlight > 0) merged.databases = local.databases
  return merged
}
function _debouncedSave(
  get: () => SettingsState,
  field: keyof AppSettings,
  delayMs: number = SETTINGS_AUTOSAVE_DEBOUNCE_MS,
) {
  // Skip autosave entirely until the initial load has resolved. Without
  // this, a user edit made during the load's in-flight window would race
  // with the load's set({ settings: s }) and the server's response could
  // either overwrite the user's edit (if it lands second) or persist a
  // mostly-default settings object (if the save fires first).
  if (!get().settingsLoaded) return

  _pendingFields.add(field)

  if (_saveTimer) clearTimeout(_saveTimer)
  if (_savedTimer) clearTimeout(_savedTimer)
  useSettingsStore.setState({ saveStatus: 'saving' })
  _saveTimer = setTimeout(async () => {
    if (_pendingFields.size === 0) return
    const fields = Array.from(_pendingFields)
    _pendingFields.clear()
    const settings = get().settings
    const patch: Partial<AppSettings> = {}
    for (const f of fields) {
      if (f === 'api_keys') {
        // OpenAIRE token is managed exclusively via /settings/openaire/{validate,disconnect}.
        // Stripping it here prevents an in-flight API-key edit from resurrecting a disconnected token.
        const { openaire: _ignored, ...otherKeys } = settings.api_keys ?? {}
        patch.api_keys = otherKeys
      } else {
        ;(patch as Record<string, unknown>)[f] = settings[f]
      }
    }
    try {
      const s = await api.updateSettings(patch)
      const hasPending = _pendingFields.size > 0
      useSettingsStore.setState({
        settings: _mergeServerSettings(s),
        saveStatus: hasPending ? 'saving' : 'saved',
      })
      if (!hasPending) {
        _savedTimer = setTimeout(() => {
          if (_pendingFields.size === 0) {
            useSettingsStore.setState({ saveStatus: 'idle' })
          }
        }, SETTINGS_SAVED_FLASH_MS)
      }
    } catch (e) {
      console.error('Failed to auto-save settings:', e)
      // Re-queue the fields so the next edit (or retry) tries again.
      for (const f of fields) _pendingFields.add(f)
      useSettingsStore.setState({ saveStatus: 'error' })
      _savedTimer = setTimeout(() => useSettingsStore.setState({ saveStatus: 'idle' }), SETTINGS_ERROR_FLASH_MS)
    }
  }, delayMs)
}

let _exclusionReloadSeq = 0
let _exclusionRevalidateTimer: ReturnType<typeof setTimeout> | null = null
let _exclusionEventBound = false
let _exclusionStatusPollTimer: ReturnType<typeof setTimeout> | null = null
const _mlInFlightPromises = new Map<string, Promise<void>>()

// Runs a granular database operation: surfaces save status flashes and
// syncs the renderer state to the backend's authoritative response. The
// backend applies each operation to its own current list, so a stale
// renderer can't replace the on-disk order with the seed.
async function _runDatabaseOp(call: () => Promise<AppSettings>) {
  if (_savedTimer) clearTimeout(_savedTimer)
  const prevDatabases = useSettingsStore.getState().settings.databases
  useSettingsStore.setState({ saveStatus: 'saving' })
  const seq = ++_dbOpSeq
  _dbOpsInFlight++
  try {
    const s = await call()
    _dbOpsInFlight--
    // A newer operation is (or was) in flight: its optimistic state and its
    // own response are authoritative, so drop this stale echo.
    if (seq !== _dbOpSeq) return
    const hasPending = _pendingFields.size > 0
    useSettingsStore.setState({
      settings: _mergeServerSettings(s),
      saveStatus: hasPending ? 'saving' : 'saved',
    })
    if (!hasPending) {
      _savedTimer = setTimeout(
        () => {
          if (_pendingFields.size === 0) useSettingsStore.setState({ saveStatus: 'idle' })
        },
        SETTINGS_SAVED_FLASH_MS,
      )
    }
  } catch (e) {
    _dbOpsInFlight--
    console.error('Failed database settings op:', e)
    if (seq === _dbOpSeq) {
      useSettingsStore.setState(state => ({
        settings: { ...state.settings, databases: prevDatabases },
        saveStatus: 'error',
      }))
    } else {
      useSettingsStore.setState({ saveStatus: 'error' })
    }
    _savedTimer = setTimeout(
      () => useSettingsStore.setState({ saveStatus: 'idle' }),
      SETTINGS_ERROR_FLASH_MS,
    )
  }
}

let _loadSettingsInFlight: Promise<void> | null = null

export const useSettingsStore = create<SettingsState>()((set, get) => ({
  saveStatus: 'idle' as const,
  settingsLoaded: false,
  exclusionEntries: [],
  exclusionLoadError: null,
  exclusionFromCache: false,
  exclusionLastUpdated: null,
  mlExclusionReady: false,
  mlExclusionLoading: false,
  mlExclusionError: null,
  mlPredictions: {},
  mlInFlightKeys: new Set<string>(),
  settings: {
    exported_pdf_dir: '',
    exclusion_list_url: DEFAULT_EXCLUSION_LIST_URL,
    exclusion_edit_url: DEFAULT_EXCLUSION_EDIT_URL,
    exclusion_enabled: true,
    exclusion_mode: 'ml',
    exclusion_categories: { ...DEFAULT_EXCLUSION_CATEGORIES },
    exclusion_confidence_threshold: 0.70,
    exclusion_year_before_enabled: true,
    exclusion_year_before: 2001,
    exclusion_non_doi_url_enabled: true,
    databases: defaultDatabases,
    api_keys: {},
    polite_pool_email: '',
    search_timeout: 20,
    max_concurrent_apis: 5,
    max_concurrent_sources_per_pdf: 3,
    strong_match_enabled: true,
    auto_database_order: true,
    language: 'tr',
    auto_callout_text_fabricated: 'Literatürde bulunmamaktadır.',
    auto_callout_text_citation:
      'Künye bilgilerinde eksik/hatalı bilgiler bulunmaktadır.',
  },

  loadSettings: async () => {
    // Idempotent and deduplicated: concurrent callers share one fetch so a
    // late duplicate response cannot overwrite live user edits.
    if (get().settingsLoaded) return
    if (_loadSettingsInFlight) return _loadSettingsInFlight
    _loadSettingsInFlight = (async () => {
      try {
        const s = await api.getSettings()
        if (get().settingsLoaded) return
        set({ settings: s, settingsLoaded: true })
        if (s.language && i18n.language !== s.language) {
          i18n.changeLanguage(s.language)
        }
        if (s.exclusion_enabled !== false) {
          // Hydrate from local disk cache immediately (zero network/TLS work on
          // cold start) and conditionally revalidate against Google Sheets once
          // the app has settled so startup and quick closes stay instant.
          void get().reloadExclusionList({ cacheOnly: true }).then(() => {
            if (_exclusionRevalidateTimer) clearTimeout(_exclusionRevalidateTimer)
            _exclusionRevalidateTimer = setTimeout(() => {
              _exclusionRevalidateTimer = null
              if (get().settings.exclusion_enabled !== false) {
                void get().reloadExclusionList()
              }
            }, 3000)
          })
        }
        void get().refreshExclusionModelStatus()
        if (!_exclusionEventBound) {
          _exclusionEventBound = true
          hostAPI.onExclusionModelStatus(st => {
            if (st.state === 'ready') {
              void get().refreshExclusionModelStatus()
            } else if (st.state === 'downloading' || st.state === 'verifying') {
              set({ mlExclusionLoading: true })
            } else if (st.state === 'error') {
              set({ mlExclusionLoading: false, mlExclusionError: st.message ?? 'download_failed' })
            }
          })
        }
      } catch {
        // Don't flip settingsLoaded on failure.
      } finally {
        _loadSettingsInFlight = null
      }
    })()
    return _loadSettingsInFlight
  },

  updateSetting: (key, value) => {
    set(state => ({ settings: { ...state.settings, [key]: value } }))
    if (key === 'language' && typeof value === 'string') {
      i18n.changeLanguage(value)
    }
    _debouncedSave(get, key)
    // Re-fetch the exclusion list whenever its URL changes so word/reason
    // matches stay in sync without needing an explicit Update click.
    if (key === 'exclusion_list_url') {
      void get().reloadExclusionList()
    }
    if (key === 'exclusion_enabled' && value === true && get().exclusionEntries.length === 0) {
      void get().reloadExclusionList()
    }
    if (
      (key === 'exclusion_mode' && value === 'ml')
      || (key === 'exclusion_enabled' && value === true && get().settings.exclusion_mode !== 'sheet')
    ) {
      void get().refreshExclusionModelStatus()
    }
  },

  toggleExclusionCategory: (category) => {
    set(state => {
      const current = buildExclusionConfig(state.settings, state.mlExclusionReady).categories
      return {
        settings: {
          ...state.settings,
          exclusion_categories: { ...current, [category]: !current[category] },
        },
      }
    })
    _debouncedSave(get, 'exclusion_categories')
  },

  refreshExclusionModelStatus: async () => {
    try {
      const [st, hostSt] = await Promise.all([
        api.getExclusionStatus(),
        hostAPI.getExclusionModelStatus().catch(() => null),
      ])
      const hostDownloading = hostSt?.state === 'downloading' || hostSt?.state === 'verifying'
      const hostError = hostSt?.state === 'error' ? (hostSt.message ?? 'download_failed') : null
      const loading = !st.ready && (st.loading || hostDownloading)
      set({
        mlExclusionReady: st.ready,
        mlExclusionLoading: loading,
        mlExclusionError: st.ready ? null : (hostError ?? st.error),
      })
      if (_exclusionStatusPollTimer) {
        clearTimeout(_exclusionStatusPollTimer)
        _exclusionStatusPollTimer = null
      }
      // If the backend is actively loading the ONNX pipeline in memory (no host
      // download event will fire), re-poll briefly until preload settles.
      if (!st.ready && st.loading) {
        _exclusionStatusPollTimer = setTimeout(() => {
          _exclusionStatusPollTimer = null
          void get().refreshExclusionModelStatus()
        }, 500)
      }
    } catch {
      // Backend might still be warming up; keep current state.
    }
  },

  classifyExclusionTexts: async (texts) => {
    const state = get()
    if (state.settings.exclusion_enabled === false || state.settings.exclusion_mode === 'sheet') return
    const existing = state.mlPredictions
    const missing: Record<string, string> = {}
    const claimed: string[] = []
    const inFlightToAwait = new Set<Promise<void>>()
    for (const raw of texts) {
      const key = normalizeExclusionCacheKey(raw)
      if (!key || key in existing || key in missing) continue
      const inFlight = _mlInFlightPromises.get(key)
      if (inFlight) {
        inFlightToAwait.add(inFlight)
        continue
      }
      missing[key] = raw
      claimed.push(key)
    }

    if (claimed.length > 0) {
      const batchPromise = (async () => {
        try {
          const res = await api.classifyExclusion(missing, true)
          for (const k of claimed) _mlInFlightPromises.delete(k)
          if (!res.ready) {
            set({ mlExclusionReady: false, mlInFlightKeys: new Set(_mlInFlightPromises.keys()) })
            return
          }
          set(prev => ({
            mlExclusionReady: true,
            mlExclusionLoading: false,
            mlExclusionError: null,
            mlPredictions: { ...prev.mlPredictions, ...res.predictions },
            mlInFlightKeys: new Set(_mlInFlightPromises.keys()),
          }))
        } catch (err) {
          for (const k of claimed) _mlInFlightPromises.delete(k)
          set({ mlInFlightKeys: new Set(_mlInFlightPromises.keys()) })
          console.warn('Exclusion classification request failed:', err)
        }
      })()
      for (const k of claimed) _mlInFlightPromises.set(k, batchPromise)
      set({ mlInFlightKeys: new Set(_mlInFlightPromises.keys()) })
      inFlightToAwait.add(batchPromise)
    }

    if (inFlightToAwait.size > 0) {
      await Promise.all(inFlightToAwait)
    }
  },

  reloadExclusionList: async (options?: { cacheOnly?: boolean }) => {
    const cacheOnly = options?.cacheOnly === true
    if (!cacheOnly && _exclusionRevalidateTimer) {
      clearTimeout(_exclusionRevalidateTimer)
      _exclusionRevalidateTimer = null
    }
    const seq = ++_exclusionReloadSeq
    const url = get().settings.exclusion_list_url
    if (!url) {
      set({ exclusionEntries: [], exclusionLoadError: null, exclusionFromCache: false })
      return
    }
    try {
      const result = await hostAPI.fetchExclusionList(url, cacheOnly)
      if (seq !== _exclusionReloadSeq) return
      if (result.text !== null) {
        set({
          exclusionEntries: parseExclusionList(result.text),
          exclusionLoadError: result.error || null,
          exclusionFromCache: result.fromCache,
          exclusionLastUpdated:
            result.lastUpdated
            ?? (result.fromCache ? get().exclusionLastUpdated : new Date().toISOString()),
        })
      } else if (!cacheOnly) {
        set({
          exclusionEntries: [],
          exclusionLoadError: result.error || 'fetch_failed',
          exclusionFromCache: false,
        })
      }
    } catch (err) {
      if (seq !== _exclusionReloadSeq || cacheOnly) return
      console.error('Failed to fetch exclusion list:', err)
      set({ exclusionEntries: [], exclusionLoadError: 'fetch_failed', exclusionFromCache: false })
    }
  },

  toggleDatabase: (dbId: string) => {
    if (!get().settingsLoaded) return
    const current = get().settings.databases.find(d => d.id === dbId)
    if (!current) return
    const newEnabled = !current.enabled
    set(state => ({
      settings: {
        ...state.settings,
        databases: state.settings.databases.map(db =>
          db.id === dbId ? { ...db, enabled: newEnabled } : db
        ),
      },
    }))
    _runDatabaseOp(() => api.setDatabaseEnabled(dbId, newEnabled))
  },

  removeDatabase: (dbId: string) => {
    if (!get().settingsLoaded) return
    set(state => ({
      settings: {
        ...state.settings,
        databases: state.settings.databases.filter(db => db.id !== dbId),
      },
    }))
    _runDatabaseOp(() => api.removeDatabase(dbId))
  },

  reorderDatabases: (fromIdx: number, toIdx: number) => {
    if (!get().settingsLoaded) return
    let movedId: string | null = null
    let afterId: string | null = null
    set(state => {
      const dbs = [...state.settings.databases]
      if (
        fromIdx < 0 ||
        toIdx < 0 ||
        fromIdx >= dbs.length ||
        toIdx >= dbs.length ||
        fromIdx === toIdx
      ) {
        return state
      }
      const [moved] = dbs.splice(fromIdx, 1)
      dbs.splice(toIdx, 0, moved)
      movedId = moved.id
      afterId = toIdx > 0 ? dbs[toIdx - 1].id : null
      return { settings: { ...state.settings, databases: dbs } }
    })
    if (!movedId) return
    const id = movedId
    const after = afterId
    _runDatabaseOp(() => api.reorderDatabase(id, after))
  },

  updateApiKey: (key: string, value: string) => {
    set(state => ({
      settings: {
        ...state.settings,
        api_keys: { ...(state.settings.api_keys || {}), [key]: value },
      },
    }))
    // Longer debounce on secrets so a typing burst doesn't persist a
    // dozen partial-key states to disk (and, for OpenAIRE, doesn't keep
    // re-invalidating the access-token cache between keystrokes).
    _debouncedSave(get, 'api_keys', SECRETS_AUTOSAVE_DEBOUNCE_MS)
  },

  connectOpenaire: async (refreshToken: string) => {
    // The OpenAIRE exchange is authoritative: we only persist a token that
    // already traded for an access token, so a successful return means the
    // user is truly connected and the backend has the rotated value.
    try {
      const res = await api.validateOpenaireToken(refreshToken)
      if (res.valid && res.settings) {
        set({ settings: _mergeServerSettings(res.settings) })
        return { ok: true }
      }
      return { ok: false, error: res.error ?? 'Validation failed.' }
    } catch (err) {
      return {
        ok: false,
        error: err instanceof Error ? err.message : 'Network error.',
      }
    }
  },

  disconnectOpenaire: async () => {
    try {
      const updated = await api.disconnectOpenaire()
      set({ settings: _mergeServerSettings(updated) })
    } catch (err) {
      console.error('Failed to disconnect OpenAIRE:', err)
    }
  },

  resetExclusionDefaults: () => {
    set(state => ({
      settings: {
        ...state.settings,
        exclusion_list_url: DEFAULT_EXCLUSION_LIST_URL,
        exclusion_edit_url: DEFAULT_EXCLUSION_EDIT_URL,
      },
    }))
    _debouncedSave(get, 'exclusion_list_url')
    _debouncedSave(get, 'exclusion_edit_url')
    void get().reloadExclusionList()
  },
}))
