import {
  useState,
  useMemo,
  useEffect,
  useLayoutEffect,
  useRef,
  useCallback,
} from "react";
import { useTranslation } from "react-i18next";
import type { PDFDocumentProxy } from "pdfjs-dist/types/src/display/api";
import { usePdfStore } from "../../stores/pdf-store";
import { useSessionPdfsStore } from "../../stores/session-pdfs-store";
import {
  useSourcesStore,
  loadSources,
  addRectangle,
  removeRectangle,
  updateRectangle,
  beginEdit,
  updateRectangleSilent,
  revert,
  revertToOriginal,
  saveSources,
  approveSources,
  unapproveSources,
  clearSourcesForPdf,
  mergeWithPrevious,
} from "../../stores/sources-store";
import {
  clearVerificationForPdf,
  useVerificationStore,
} from "../../stores/verification-store";
import type { SourceRectangle, PageData, ParsedSource } from "../../api/types";
import { api } from "../../api/rest-client";
import { extractTextInBbox } from "../../pdf/extract-text";
import { getOrLoadDocument, pinDocument } from "../../pdf/document-cache";
import {
  addNote,
  beginNoteEdit,
  clearNotesForPdf,
  getNotes,
  removeNote,
  resetNotes,
  revertNotes,
  setActiveColor,
  setActiveKind,
  setCalloutBold,
  setCalloutFontSize,
  setCalloutOpacity,
  setCalloutTextColor,
  updateNote,
  useNotesStore,
  DEFAULT_CALLOUT_FONT_SIZE,
  DEFAULT_CALLOUT_TEXT_COLOR,
  DEFAULT_CALLOUT_OPACITY,
} from "../../stores/notes-store";
import { generateAutoNotesForPdf } from "../../notes/auto-notes";
import { effectiveDecisionTag } from "../../verification/tagState";
import { useSettingsStore } from "../../stores/settings-store";
import { NotesLayer } from "./NotesLayer";
import { PdfPageCanvas } from "./PdfPageCanvas";
import { ParsingPdfSidebar } from "./ParsingPdfSidebar";
import { ParsingNotesPanel } from "./ParsingNotesPanel";
import { ParsingSourceDetailPanel } from "./ParsingSourceDetailPanel";
import { buildDefaultSavePath } from "../../utils/path";
import { PARSE_FIELD_DEBOUNCE_MS } from "../../constants/timings";
import styles from "./ParsingPage.module.css";
import { hostAPI } from "../../host/bridge";

// Stable empty lists so selectors & NotesLayer props don't change identity per render.
const EMPTY_NOTES: never[] = [];
const EMPTY_SOURCES: SourceRectangle[] = [];

const statusOrder: Record<string, number> = {
  approved: 0,
  parsed: 1,
  parsing: 2,
  pending: 3,
  error: 4,
};



export default function ParsingPage() {
  const { t } = useTranslation();
  const allPdfs = usePdfStore((s) => s.pdfs);
  const pdfPathsById = usePdfStore((s) => s.pathsById);
  const selectedPdfId = usePdfStore((s) => s.selectedPdfId);
  const loading = usePdfStore((s) => s.loading);
  const selectPdf = usePdfStore((s) => s.selectPdf);
  const removePdf = usePdfStore((s) => s.removePdf);
  const sortKey = usePdfStore((s) => s.parsingSortKey);
  const sortAsc = usePdfStore((s) => s.parsingSortAsc);
  const { toggleParsingSort } = usePdfStore.getState();

  const lastSessionPdfsRaw = useSessionPdfsStore((s) => s.lastSessionPdfs);
  const lastSessionPdfs = useMemo(
    () => [...lastSessionPdfsRaw].sort((a, b) => a.name.localeCompare(b.name)),
    [lastSessionPdfsRaw],
  );
  const recordSessionImport = useSessionPdfsStore((s) => s.recordImport);
  const removeFromLastSession = useSessionPdfsStore((s) => s.removeFromLastSession);
  const [isDragOver, setIsDragOver] = useState(false);
  // Track drag enter/leave at counter level — child elements fire enter/leave
  // as the cursor moves over them, so we count to know when we've truly left.
  const dragCounterRef = useRef(0);

  const sources = useSourcesStore((s) =>
    selectedPdfId ? (s.sourcesByPdf[selectedPdfId] ?? EMPTY_SOURCES) : EMPTY_SOURCES,
  );
  const canRevertSources = useSourcesStore((s) =>
    selectedPdfId ? (s.historyByPdf[selectedPdfId]?.length ?? 0) > 0 : false,
  );

  const notes = useNotesStore((s) =>
    selectedPdfId ? (s.notesByPdf[selectedPdfId] ?? EMPTY_NOTES) : EMPTY_NOTES,
  );
  const canRevertNotesForCurrent = useNotesStore((s) =>
    selectedPdfId ? (s.notesHistoryByPdf[selectedPdfId]?.length ?? 0) > 0 : false,
  );
  const activeNoteKind = useNotesStore((s) => s.activeKind);
  const activeNoteColor = useNotesStore((s) => s.activeColor);
  const calloutOpacity = useNotesStore((s) => s.calloutOpacity);
  const calloutTextColor = useNotesStore((s) => s.calloutTextColor);
  const calloutDefaultFontSize = useNotesStore((s) => s.calloutFontSize);
  const calloutDefaultBold = useNotesStore((s) => s.calloutBold);
  const autoCalloutTextFabricated = useSettingsStore(
    (s) => s.settings.auto_callout_text_fabricated ?? "",
  );
  const autoCalloutTextCitation = useSettingsStore(
    (s) => s.settings.auto_callout_text_citation ?? "",
  );
  const updateSetting = useSettingsStore((s) => s.updateSetting);
  const [selectedNoteId, setSelectedNoteId] = useState<string | null>(null);
  // Bumped every time the user clicks a note (even re-clicks the same one),
  // so the focus effect below re-runs and returns focus to the text editor.
  const [noteFocusNonce, setNoteFocusNonce] = useState(0);
  const [exportingPdf, setExportingPdf] = useState(false);
  // Transient success flag — set for ~1.8 s after a successful export so
  // the Export PDF button can pulse a confirmation.
  const [exportSuccess, setExportSuccess] = useState(false);
  const noteEditorRef = useRef<HTMLTextAreaElement | null>(null);

  const handleSelectNote = useCallback((id: string) => {
    setSelectedNoteId(id);
    setNoteFocusNonce((n) => n + 1);
    // Switch the right-panel tool to match the clicked note's kind so
    // the "Highlight" / "Callout" sub-tabs, the default color, and the
    // callout-only controls all reflect what the user just selected.
    const s = useNotesStore.getState();
    const pdfId = usePdfStore.getState().selectedPdfId;
    if (!pdfId) return;
    const note = s.notesByPdf[pdfId]?.find((n) => n.id === id);
    if (!note) return;
    if (s.activeKind !== note.kind) {
      setActiveKind(note.kind);
    }
    // Sync the store defaults to the selected note's values. The right
    // panel already DISPLAYS those values (see displayNoteColor etc.),
    // but the store defaults are what auto-annotate and new-note
    // creation read. Without this sync the user can see one color in
    // the panel while auto-annotate applies a previously-chosen one.
    setActiveColor(note.color);
    if (note.kind === "callout") {
      if (note.textColor !== undefined) setCalloutTextColor(note.textColor);
      if (note.fontSize !== undefined) setCalloutFontSize(note.fontSize);
      if (note.bold !== undefined) setCalloutBold(note.bold);
      if (note.opacity !== undefined) setCalloutOpacity(note.opacity);
    }
  }, []);

  // Focus the callout text editor whenever a callout becomes selected (or
  // the user re-clicks the same one). Highlights have no text editor, so
  // they never steal focus. The textarea doesn't exist until after the
  // next render, so the effect runs in post-commit.
  useEffect(() => {
    if (!selectedNoteId) return;
    const note = useNotesStore.getState().notesByPdf[selectedPdfId ?? ""]?.find(
      (n) => n.id === selectedNoteId,
    );
    if (note?.kind !== "callout") return;
    noteEditorRef.current?.focus();
  }, [noteFocusNonce, selectedNoteId, selectedPdfId]);

  // Document-level Delete handler for notes. Runs in the capture phase
  // so we intercept the key *before* the callout textarea performs its
  // forward-delete on a character, and call preventDefault. Only armed
  // while Notes mode is active so it doesn't hijack Delete elsewhere.
  //
  // Del = remove the selected note entirely, even while typing in the
  // callout text editor. Backspace is not intercepted, so it keeps
  // working as a per-character delete inside the textarea.
  useEffect(() => {
    if (!selectedPdfId || !selectedNoteId || activeNoteKind === null) return;
    const onDocKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Delete") return;
      // ParsingPage stays mounted (display:none) while another tab is
      // shown; don't delete a note from there (e.g. while editing a
      // Verification card).
      if (!pageRootRef.current || pageRootRef.current.getClientRects().length === 0) return;
      // Do not hijack Delete when the user is editing another input/textarea
      // (e.g. Font Size or Auto-Annotate template textareas).
      const target = e.target as HTMLElement | null;
      if (
        target
        && target !== noteEditorRef.current
        && (
          target instanceof HTMLInputElement
          || target instanceof HTMLTextAreaElement
          || target instanceof HTMLSelectElement
          || target.isContentEditable
        )
      ) {
        return;
      }
      e.preventDefault();
      beginNoteEdit(selectedPdfId);
      removeNote(selectedPdfId, selectedNoteId);
      setSelectedNoteId(null);
    };
    document.addEventListener("keydown", onDocKeyDown, true);
    return () =>
      document.removeEventListener("keydown", onDocKeyDown, true);
  }, [selectedPdfId, selectedNoteId, activeNoteKind]);

  // Blur the note text editor when the user clicks anywhere that isn't
  // the note's own element or the editor itself. Runs in the capture
  // phase so React handlers calling stopPropagation on mousedown (e.g.
  // NotesLayer draw/drag gestures) can't suppress it. The click still
  // bubbles through normal handlers, which re-select the note and the
  // focus-on-select effect above refocuses the textarea.
  useEffect(() => {
    if (!selectedNoteId) return;
    const onDocMouseDown = (e: MouseEvent) => {
      const target = e.target as HTMLElement | null;
      if (!target) return;
      const editor = noteEditorRef.current;
      if (editor && editor.contains(target)) return;
      // Data-attribute set on the rendered note element in NotesLayer.
      if (target.closest(`[data-note-id="${selectedNoteId}"]`)) return;
      if (editor && document.activeElement === editor) editor.blur();
    };
    document.addEventListener("mousedown", onDocMouseDown, true);
    return () =>
      document.removeEventListener("mousedown", onDocMouseDown, true);
  }, [selectedNoteId]);

  const selectedPdf = useMemo(
    () => allPdfs.find((p) => p.id === selectedPdfId),
    [allPdfs, selectedPdfId],
  );
  // Which history the Undo/Reset buttons act on depends on the active
  // right-panel tab: Notes mode → notes history, Source Detail → sources.
  const canRevertCurrent =
    activeNoteKind !== null ? canRevertNotesForCurrent : canRevertSources;
  const canResetCurrent =
    activeNoteKind !== null ? notes.length > 0 : sources.length > 0;
  const isApproved = selectedPdf?.status === "approved";

  // Local state
  const [pages, setPages] = useState<PageData[]>([]);
  const [loadingPages, setLoadingPages] = useState(false);
  const [pdfDoc, setPdfDoc] = useState<PDFDocumentProxy | null>(null);
  const [scale, setScale] = useState(1);
  const [containerWidth, setContainerWidth] = useState(0);
  const [selectedSourceId, setSelectedSourceId] = useState<string | null>(null);
  // A ref, not state: onMouseUp is a useCallback([]) and read a stale 0, so
  // every drawn rectangle got the id `…_ref_manual_1`.
  const manualCounterRef = useRef(0);
  const [parsedFields, setParsedFields] = useState<ParsedSource | null>(null);
  const [parsedFieldsLoading, setParsedFieldsLoading] = useState(false);
  // Keyed by the raw source text, NOT the source ID. When the user edits a
  // rectangle (draws, moves, resizes, manually re-extracts) the text
  // changes, so keying by text means edits naturally miss the cache and
  // we re-run NER extraction. Re-selecting the same source still hits.
  const parsedFieldsCache = useRef<Record<string, ParsedSource>>({});
  const [rawTextExpanded, setRawTextExpanded] = useState(true);

  // Refs for interaction state (not reactive, no re-render needed)
  const viewerRef = useRef<HTMLDivElement>(null);
  const pageRootRef = useRef<HTMLDivElement>(null);
  const loadedPdfIdRef = useRef<string | null>(null);
  // Monotonic counter bumped on every `loadPdfPages` call. Each load captures
  // its own generation at entry and re-checks after every `await`; if the
  // ref moves ahead, a newer load has started and the older one must abort
  // and destroy any pdfjs-dist objects it's already created. Without this,
  // rapid PDF switches leak PDFDocumentProxy instances into the pdfjs worker.
  const loadGenerationRef = useRef(0);
  // Set by loadPdfPages when a new batch of pages is about to mount; the
  // useLayoutEffect below consumes it to apply fit-to-width before paint.
  const pendingFitRef = useRef(false);
  const suppressPageClickRef = useRef(false);
  const dragIntentRef = useRef<{
    pdfId: string;
    sourceId: string;
    startX: number;
    startY: number;
    origBbox: { x0: number; y0: number; x1: number; y1: number; page: number };
  } | null>(null);
  const dragStartedRef = useRef(false);
  const resizingRef = useRef<{
    pdfId: string;
    sourceId: string;
    handle: string;
    startX: number;
    startY: number;
    origBbox: { x0: number; y0: number; x1: number; y1: number; page: number };
  } | null>(null);
  const drawingRef = useRef<{
    pdfId: string;
    page: number;
    startX: number;
    startY: number;
    currentX: number;
    currentY: number;
  } | null>(null);
  const pendingScrollRef = useRef<{ left: number; top: number } | null>(null);
  const [drawingState, setDrawingState] = useState<{
    page: number;
    startX: number;
    startY: number;
    currentX: number;
    currentY: number;
  } | null>(null);

  // Sorting
  const toggleSort = toggleParsingSort;

  const sortedPdfs = useMemo(() => {
    // While an import batch is running, preserve insertion order (which
    // matches the user's alphabetical file selection). The default sort key
    // is `numbered`, and parse completions flip PDFs from unnumbered to
    // numbered one by one, which caused the list to jump around mid-import.
    if (loading) return allPdfs;

    const list = [...allPdfs];
    const dir = sortAsc ? 1 : -1;
    list.sort((a, b) => {
      if (sortKey === "name") return dir * a.name.localeCompare(b.name);
      if (sortKey === "status")
        return (
          dir * ((statusOrder[a.status] ?? 9) - (statusOrder[b.status] ?? 9))
        );
      if (sortKey === "numbered") {
        // Unnumbered first (ascending): unnumbered=0, numbered=1
        const diff = (a.numbered ? 1 : 0) - (b.numbered ? 1 : 0);
        if (diff !== 0) return dir * diff;
        return a.name.localeCompare(b.name);
      }
      return dir * (a.source_count - b.source_count);
    });
    return list;
  }, [allPdfs, sortKey, sortAsc, loading]);

  // Scroll-based virtualisation: only mount page canvases and overlays for
  // pages whose scaled bounds intersect the visible viewport (plus a 1-page
  // buffer). `scrollTop` state only changes when that set of pages changes,
  // so scrolling within a page doesn't re-render the whole page tree.
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(0);
  const visibleKeyRef = useRef("");
  const visibleKeyForScrollRef = useRef<(scrollTop: number) => string>(() => "");

  useEffect(() => {
    const el = viewerRef.current;
    if (!el) return;
    setViewportHeight(el.clientHeight);
    const onScroll = () => {
      const st = el.scrollTop;
      if (visibleKeyForScrollRef.current(st) !== visibleKeyRef.current) setScrollTop(st);
    };
    el.addEventListener('scroll', onScroll, { passive: true });
    return () => el.removeEventListener('scroll', onScroll);
  }, [selectedPdfId, pages.length, loadingPages]);

  // Page layout computations
  const maxPageWidth = useMemo(
    () => (pages.length > 0 ? Math.max(...pages.map((p) => p.width)) : 0),
    [pages],
  );
  const fitScale = useMemo(
    () =>
      containerWidth > 0 && maxPageWidth > 0
        ? Math.min((containerWidth - 40) / maxPageWidth, 2)
        : 1,
    [containerWidth, maxPageWidth],
  );
  const pageOffsets = useMemo(() => {
    const offsets: number[] = [0];
    for (let i = 0; i < pages.length - 1; i++) {
      offsets.push(offsets[i] + pages[i].height);
    }
    return offsets;
  }, [pages]);
  const totalHeight = useMemo(
    () => pages.reduce((sum, p) => sum + p.height, 0),
    [pages],
  );
  const zoomPercent = Math.round(scale * 100);

  // Determine which page indices are within the visible scroll viewport
  // (plus a 1-page buffer above/below) so we can skip rendering off-screen
  // pages entirely.
  const computeVisiblePages = (top: number): Set<number> => {
    if (pages.length === 0 || viewportHeight === 0) return new Set<number>();
    const vTop = top / scale;
    const vBottom = (top + viewportHeight) / scale;
    const visible = new Set<number>();
    for (let i = 0; i < pages.length; i++) {
      const pTop = pageOffsets[i];
      const pBottom = pTop + pages[i].height;
      // 1-page buffer: include neighbouring pages so they're ready when
      // the user scrolls a little further.
      const bufferAbove = i > 0 ? pages[i - 1].height : 0;
      const bufferBelow = i < pages.length - 1 ? pages[i + 1].height : 0;
      if (pBottom + bufferBelow >= vTop && pTop - bufferAbove <= vBottom) {
        visible.add(i);
      }
    }
    return visible;
  };
  visibleKeyForScrollRef.current = (top) => [...computeVisiblePages(top)].join(",");
  const visiblePageIndices = useMemo(() => {
    // The live scroll position: `scrollTop` state lags while scrolling
    // within the same set of pages, and zooming changes the set without a
    // scroll event.
    const visible = computeVisiblePages(viewerRef.current?.scrollTop ?? scrollTop);
    visibleKeyRef.current = [...visible].join(",");
    return visible;
  }, [pages, pageOffsets, scrollTop, viewportHeight, scale]);

  // Auto fit-to-width on new PDF load. Must be useLayoutEffect (not useEffect)
  // so the setScale flush happens *before* the browser paints — otherwise
  // React commits the new pages at the previous scale, paints once, then
  // re-renders with the corrected scale, producing a visible "100% → fit"
  // jump. Only runs when pendingFitRef is set (i.e. right after loadPdfPages
  // commits new pages), so user-initiated zoom isn't overwritten.
  useLayoutEffect(() => {
    if (!pendingFitRef.current) return;
    if (pages.length === 0) return;
    const container = viewerRef.current;
    if (!container) return;
    const cw = container.clientWidth;
    const maxW = Math.max(...pages.map((p) => p.width));
    if (cw > 0 && maxW > 0) {
      setScale(Math.min((cw - 40) / maxW, 2));
      pendingFitRef.current = false;
    }
    // If cw is still 0 (container not laid out yet), leave the flag set so
    // the next render triggered by containerWidth changing will retry.
  }, [pages, containerWidth]);

  // ResizeObserver
  useEffect(() => {
    const el = viewerRef.current;
    if (!el) {
      setContainerWidth(0);
      return;
    }
    if (el.clientWidth > 0) setContainerWidth(el.clientWidth);
    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        // Ignore 0×0 notifications fired while this tab is hidden (display:none)
        // so switching tabs doesn't unmount and re-rasterize all PDF canvases.
        if (entry.contentRect.width === 0 || entry.contentRect.height === 0) continue;
        setContainerWidth(entry.contentRect.width);
        setViewportHeight(entry.contentRect.height);
      }
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [selectedPdfId, pages.length, loadingPages]);

  // Load pages when selected PDF changes
  useEffect(() => {
    const pdfId = selectedPdfId;
    const status = selectedPdf?.status;
    if (pdfId && status !== "pending" && status !== "parsing") {
      if (pdfId !== loadedPdfIdRef.current) {
        loadedPdfIdRef.current = pdfId;
        void loadPdfPages(pdfId);
      }
    } else {
      loadGenerationRef.current++;
      setLoadingPages(false);
      setPages([]);
      setPdfDoc(null);
      pinDocument(null);
      setSelectedSourceId(null);
      setSelectedNoteId(null);
      loadedPdfIdRef.current = null;
    }
  }, [selectedPdfId, selectedPdf?.status]);

  // On unmount we just drop our source — the doc itself is owned by
  // document-cache.ts, which manages its lifetime via the LRU. Destroying
  // it here would evict a potentially-cached doc out from under the cache.
  useEffect(() => {
    return () => {
      setPdfDoc(null);
      pinDocument(null);
    };
  }, []);

  async function loadPdfPages(pdfId: string) {
    const myGen = ++loadGenerationRef.current;
    const isStale = () => loadGenerationRef.current !== myGen;

    setLoadingPages(true);
    setSelectedSourceId(null);
    setSelectedNoteId(null);
    // NOTE: we do NOT clear pdfDoc/pages here. Leaving the previous view
    // mounted avoids a blank-flash on switch and lets React.memo preserve
    // unrelated children. When the new doc is ready we swap in a single
    // state update below.
    try {
      const localPath = pdfPathsById[pdfId];
      if (!localPath) {
        console.warn(
          `[ParsingPage] no local path for ${pdfId}; cannot render`,
        );
        if (!isStale()) {
          setPages([]);
          setPdfDoc(null);
        }
        return;
      }

      // Pull the doc from the LRU cache — on a cache hit this resolves
      // synchronously from memory with no IPC / no worker round-trip, so
      // switching between recently-viewed PDFs feels instant. On a miss
      // it reads the file, parses, and probes first+last page dimensions
      // in parallel with the pdfjs worker.
      const entry = await getOrLoadDocument(localPath);

      // Guard against rapid PDF switches — if a newer load has started, or
      // the store has moved to a different PDF entirely, leave the cached
      // entry alone (the cache owns its lifetime) and bail.
      if (isStale() || usePdfStore.getState().selectedPdfId !== pdfId) {
        return;
      }
      pinDocument(localPath);

      // Uniform-page fast path. If the first and last pages match (the
      // common case for academic papers), every page uses the first-page
      // dimensions. If they differ, we set the last page to its actual
      // size and leave the interior pages at the first-page size — a
      // minor layout inaccuracy only visible for genuinely non-uniform
      // documents, which this app rarely encounters.
      const pageDataList: PageData[] = Array.from(
        { length: entry.numPages },
        (_, i) => ({
          page_num: i,
          width: entry.firstPageWidth,
          height: entry.firstPageHeight,
        }),
      );
      if (entry.lastPageDimensions && entry.numPages > 1) {
        pageDataList[entry.numPages - 1] = {
          page_num: entry.numPages - 1,
          width: entry.lastPageDimensions.width,
          height: entry.lastPageDimensions.height,
        };
      }

      // Mark this load as needing an initial fit; the useLayoutEffect below
      // picks it up after React commits the new pages to the DOM and applies
      // the fit-to-width scale before the browser paints — so there is no
      // visible "100% then fit" jump when switching PDFs.
      pendingFitRef.current = true;
      // Reset virtualization scroll state so page 0 is inside the visible
      // viewport on first paint. Without this, stale scrollTop from the
      // previous PDF can leave page 0 outside visiblePageIndices, so
      // PdfPageCanvas never mounts while source-rect overlays render
      // unconditionally — leaving yellow boxes on a blank background until
      // the user scrolls.
      if (viewerRef.current) viewerRef.current.scrollTop = 0;
      setScrollTop(0);
      setPages(pageDataList);
      setPdfDoc(entry.doc);

      // Sources: the orchestrator has already populated the local store on
      // import, but if the user opens a PDF that was imported in a prior
      // session the store may be empty — fall back to the cache endpoint
      // in that case. This mirrors the old `getSources` seeding.
      if (!isStale() && !useSourcesStore.getState().sourcesByPdf[pdfId]) {
        await loadSources(pdfId);
      }
    } catch (e) {
      console.error("Failed to load PDF pages:", e);
      if (!isStale()) {
        setPages([]);
        setPdfDoc(null);
        // Surface the error to the user instead of a silent blank viewer.
        window.alert(
          t("parsing.openPdfFailed", {
            error: e instanceof Error ? e.message : String(e),
          }),
        );
      }
    } finally {
      if (!isStale()) setLoadingPages(false);
    }
  }

  async function handleImport() {
    try {
      const files = await hostAPI.selectPdfs();
      if (files.length > 0) {
        await usePdfStore.getState().loadFiles(files);
        recordSessionImport(files);
      }
    } catch {
      const dir = prompt(t("parsing.enterPdfDirPrompt"));
      if (dir) await usePdfStore.getState().loadDirectory(dir);
    }
  }

  async function importPdfPaths(paths: string[]) {
    if (paths.length === 0) return;
    await usePdfStore.getState().loadFiles(paths);
    recordSessionImport(paths);
  }

  // Dropped File objects carry no filesystem path in WebView2; the host
  // resolves them (postMessageWithAdditionalObjects), so this is async now.
  async function extractPdfPathsFromDrop(dt: DataTransfer): Promise<string[]> {
    const pdfs = Array.from(dt.files).filter((file) =>
      file.name.toLowerCase().endsWith(".pdf"),
    );
    try {
      return await hostAPI.getPathsForFiles(pdfs);
    } catch (err) {
      console.error("[Drop] Could not resolve dropped file paths:", err);
      return [];
    }
  }

  function handleDragEnter(e: React.DragEvent) {
    if (!e.dataTransfer.types.includes("Files")) return;
    e.preventDefault();
    dragCounterRef.current += 1;
    setIsDragOver(true);
  }

  function handleDragOver(e: React.DragEvent) {
    if (!e.dataTransfer.types.includes("Files")) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
  }

  function handleDragLeave(e: React.DragEvent) {
    if (!e.dataTransfer.types.includes("Files")) return;
    dragCounterRef.current = Math.max(0, dragCounterRef.current - 1);
    if (dragCounterRef.current === 0) setIsDragOver(false);
  }

  async function handleDrop(e: React.DragEvent) {
    if (!e.dataTransfer.types.includes("Files")) return;
    e.preventDefault();
    dragCounterRef.current = 0;
    setIsDragOver(false);
    const paths = await extractPdfPathsFromDrop(e.dataTransfer);
    await importPdfPaths(paths);
  }

  // Prevent the renderer from navigating to a dropped file when the user
  // misses the panel. Without these handlers, the browser's default
  // behavior is to navigate the window to file:// of the first dropped file.
  useEffect(() => {
    const prevent = (ev: DragEvent) => ev.preventDefault();
    window.addEventListener("dragover", prevent);
    window.addEventListener("drop", prevent);
    return () => {
      window.removeEventListener("dragover", prevent);
      window.removeEventListener("drop", prevent);
    };
  }, []);

  function handleRemovePdf(pdfId: string) {
    const pdf = allPdfs.find((p) => p.id === pdfId);
    if (!pdf) return;

    if (selectedPdfId === pdfId) {
      setSelectedSourceId(null);
    }

    clearSourcesForPdf(pdfId);
    clearVerificationForPdf(pdfId);
    clearNotesForPdf(pdfId);
    removePdf(pdfId);
  }

  async function handleApprove() {
    if (!selectedPdfId) return;
    await toggleApproval(selectedPdfId);
  }

  async function handleToggleAllApproval() {
    const pdfs = usePdfStore
      .getState()
      .pdfs.filter((p) => p.status !== "pending" && p.status !== "parsing");
    if (pdfs.length === 0) return;
    // If every eligible PDF is already approved, unapprove them all.
    // Otherwise approve every eligible PDF that isn't already approved.
    const allApproved = pdfs.every((p) => p.status === "approved");
    const targets = allApproved
      ? pdfs
      : pdfs.filter((p) => p.status !== "approved");
    // Run sequentially — toggleApproval writes to the sources store per PDF,
    // and parallel execution could race on the save endpoint.
    for (const pdf of targets) {
      try {
        await toggleApproval(pdf.id);
      } catch (err) {
        console.error(`Failed to toggle approval for ${pdf.id}:`, err);
      }
    }
  }

  async function toggleApproval(pdfId: string) {
    const pdf = usePdfStore.getState().pdfs.find((p) => p.id === pdfId);
    if (!pdf || pdf.status === "pending" || pdf.status === "parsing") return;
    if (pdf.status === "approved") {
      await unapproveSources(pdfId);
      usePdfStore.getState().updatePdfStatus(pdfId, "parsed");
    } else {
      const existingSources =
        useSourcesStore.getState().sourcesByPdf[pdfId] ??
        (await loadSources(pdfId));
      if (!existingSources) {
        console.warn(`Could not load sources for ${pdfId}; skipping approve.`);
        return;
      }
      await saveSources(pdfId);
      await approveSources(pdfId);
      usePdfStore.getState().updatePdfStatus(pdfId, "approved");
    }
  }

  function handleRevert() {
    if (!selectedPdfId) return;
    const pdfId = selectedPdfId;
    // In Notes mode Undo pops the notes-history stack; otherwise it undoes
    // the last source-rectangle edit (and triggers a save).
    if (activeNoteKind !== null) {
      revertNotes(pdfId);
      setSelectedNoteId(null);
      return;
    }
    revert(pdfId);
    void saveSources(pdfId).catch((err) => {
      console.error("Undo save failed:", err);
    });
  }

  async function handleRevertToOriginal() {
    if (!selectedPdfId) return;
    // Reset in Notes mode clears every note for the PDF (undoable via
    // Undo); otherwise falls back to the sources "revert to original".
    if (activeNoteKind !== null) {
      resetNotes(selectedPdfId);
      setSelectedNoteId(null);
      return;
    }
    await revertToOriginal(selectedPdfId);
    setSelectedSourceId(null);
  }

  function handleRemoveSource(sourceId: string) {
    if (!selectedPdfId) return;
    removeRectangle(selectedPdfId, sourceId);
    if (selectedSourceId === sourceId) setSelectedSourceId(null);
    saveSources(selectedPdfId);
  }

  // Sources, continuation boxes and notes grouped by page once per change,
  // instead of filtering every list for every page on every render.
  const overlaysByPage = useMemo(() => {
    const sourcesOn = new Map<number, SourceRectangle[]>();
    const extrasOn = new Map<
      number,
      { source: SourceRectangle; bbox: SourceRectangle["bbox"] }[]
    >();
    const notesOn = new Map<number, typeof notes>();
    const push = <T,>(m: Map<number, T[]>, k: number, v: T) => {
      const list = m.get(k);
      if (list) list.push(v);
      else m.set(k, [v]);
    };
    for (const s of sources) {
      push(sourcesOn, s.bbox.page, s);
      for (const bb of s.bboxes ?? []) {
        if (bb.page !== s.bbox.page) push(extrasOn, bb.page, { source: s, bbox: bb });
      }
    }
    for (const n of notes) push(notesOn, n.pageNum, n);
    return { sourcesOn, extrasOn, notesOn };
  }, [sources, notes]);

  function sourcesForPage(pageNum: number): SourceRectangle[] {
    return overlaysByPage.sourcesOn.get(pageNum) ?? [];
  }

  function extraBboxesForPage(
    pageNum: number,
  ): { source: SourceRectangle; bbox: SourceRectangle["bbox"] }[] {
    return overlaysByPage.extrasOn.get(pageNum) ?? [];
  }

  // Overlays (notes, source boxes) are mounted for the visible pages, plus
  // the pages of the selected source and note so a drag in progress is never
  // unmounted when its page scrolls away.
  const overlayPageNums = useMemo(() => {
    const nums = new Set<number>();
    for (const idx of visiblePageIndices) {
      const page = pages[idx];
      if (page) nums.add(page.page_num);
    }
    const selSource = selectedSourceId ? sources.find((s) => s.id === selectedSourceId) : undefined;
    if (selSource) {
      nums.add(selSource.bbox.page);
      for (const bb of selSource.bboxes ?? []) nums.add(bb.page);
    }
    const selNote = selectedNoteId ? notes.find((n) => n.id === selectedNoteId) : undefined;
    if (selNote) nums.add(selNote.pageNum);
    return nums;
  }, [visiblePageIndices, pages, sources, selectedSourceId, notes, selectedNoteId]);

  // Zoom
  function zoomIn() {
    const el = viewerRef.current;
    const oldScale = scaleRef.current;
    const newScale = Math.min(oldScale * 1.25, 3);
    if (el) {
      const ratio = newScale / oldScale;
      pendingScrollRef.current = {
        left: (el.scrollLeft + el.clientWidth / 2) * ratio - el.clientWidth / 2,
        top: (el.scrollTop + el.clientHeight / 2) * ratio - el.clientHeight / 2,
      };
    }
    setScale(newScale);
  }
  function zoomOut() {
    const el = viewerRef.current;
    const oldScale = scaleRef.current;
    const newScale = Math.max(oldScale / 1.25, 0.2);
    if (el) {
      const ratio = newScale / oldScale;
      pendingScrollRef.current = {
        left: (el.scrollLeft + el.clientWidth / 2) * ratio - el.clientWidth / 2,
        top: (el.scrollTop + el.clientHeight / 2) * ratio - el.clientHeight / 2,
      };
    }
    setScale(newScale);
  }
  function zoomFit() {
    setScale(fitScale);
  }

  const onWheel = useCallback((e: WheelEvent) => {
    if (e.ctrlKey) {
      e.preventDefault();
      const el = viewerRef.current;
      if (!el) return;
      const rect = el.getBoundingClientRect();
      const oldScale = scaleRef.current;
      const factor = e.deltaY > 0 ? 1 / 1.1 : 1.1;
      const newScale = Math.min(Math.max(oldScale * factor, 0.2), 3);
      const ratio = newScale / oldScale;
      const mouseX = e.clientX - rect.left;
      const mouseY = e.clientY - rect.top;
      pendingScrollRef.current = {
        left: (el.scrollLeft + mouseX) * ratio - mouseX,
        top: (el.scrollTop + mouseY) * ratio - mouseY,
      };
      setScale(newScale);
    }
  }, []);

  useEffect(() => {
    const el = viewerRef.current;
    if (!el) return;
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [onWheel, selectedPdfId, pages.length, loadingPages]);

  // Apply scroll correction after scale changes to keep zoom anchored
  useLayoutEffect(() => {
    if (pendingScrollRef.current && viewerRef.current) {
      const el = viewerRef.current;
      el.scrollLeft = pendingScrollRef.current.left;
      el.scrollTop = pendingScrollRef.current.top;
      pendingScrollRef.current = null;
    }
  }, [scale]);

  // Shared handler for the main color picker + preset swatches: updates
  // the persisted per-kind default AND, when a note is selected, that
  // note's own color (snapshotting history first so Undo reverts both).
  function applyColorChoice(color: string, skipHistory = false) {
    setActiveColor(color);
    if (
      selectedPdfId &&
      selectedNote &&
      ((activeNoteKind === "highlight" && selectedNote.kind === "highlight") ||
        (activeNoteKind === "callout" && selectedNote.kind === "callout"))
    ) {
      if (!skipHistory) beginNoteEdit(selectedPdfId);
      updateNote(selectedPdfId, selectedNote.id, { color });
    }
  }

  function handleCreateHighlight(
    pageNum: number,
    bbox: { x0: number; y0: number; x1: number; y1: number },
  ) {
    if (!selectedPdfId) return;
    beginNoteEdit(selectedPdfId);
    const s = useNotesStore.getState();
    const note = addNote({
      pdfId: selectedPdfId,
      pageNum,
      kind: "highlight",
      bbox,
      text: "",
      color: s.highlightColor,
    });
    setSelectedNoteId(note.id);
  }

  function handleCreateCallout(
    pageNum: number,
    bbox: { x0: number; y0: number; x1: number; y1: number },
  ) {
    if (!selectedPdfId) return;
    beginNoteEdit(selectedPdfId);
    // Seed the callout with the user's persisted defaults (color, text
    // color, size, bold). The text starts empty — selecting the note
    // focuses the inline editor.
    const s = useNotesStore.getState();
    const note = addNote({
      pdfId: selectedPdfId,
      pageNum,
      kind: "callout",
      bbox,
      text: "",
      color: s.calloutColor,
      textColor: s.calloutTextColor,
      fontSize: s.calloutFontSize,
      bold: s.calloutBold,
      opacity: s.calloutOpacity,
    });
    setSelectedNoteId(note.id);
  }

  async function runAutoAnnotateForDecisionTag(
    decisionTag: "fabricated" | "citation",
    calloutText: string,
  ) {
    if (!selectedPdfId) return;
    const results =
      useVerificationStore.getState().resultsByPdf[selectedPdfId] ?? {};
    const hasMatch = sources.some(
      (s) => effectiveDecisionTag(results[s.id]) === decisionTag,
    );
    const hasExistingAuto = getNotes(selectedPdfId).some(
      (n) => n.autoDecisionTag === decisionTag,
    );
    if (!hasMatch && !hasExistingAuto) {
      window.alert(t("parsing.autoAnnotateNoneMatched"));
      return;
    }
    beginNoteEdit(selectedPdfId);
    try {
      const stats = await generateAutoNotesForPdf({
        pdfId: selectedPdfId,
        pdfName: selectedPdf?.name ?? selectedPdfId,
        sources,
        resultsBySourceId: results,
        pageHeightFor: (pageNum) => pages[pageNum]?.height ?? 0,
        pageWidthFor: (pageNum) => pages[pageNum]?.width ?? 0,
        decisionTag,
        calloutText,
      });
      if (stats.highlightsAdded === 0 && stats.calloutsAdded === 0) {
        window.alert(t("parsing.autoAnnotateNoneMatched"));
      }
    } catch (err) {
      console.error("[ParsingPage] auto-annotate failed", err);
    }
  }

  function handleDeleteSelectedNote() {
    if (!selectedPdfId || !selectedNoteId) return;
    beginNoteEdit(selectedPdfId);
    removeNote(selectedPdfId, selectedNoteId);
    setSelectedNoteId(null);
  }

  function handleUpdateSelectedNoteText(text: string) {
    if (!selectedPdfId || !selectedNoteId) return;
    updateNote(selectedPdfId, selectedNoteId, { text });
  }

  const selectedNote = useMemo(
    () => notes.find((n) => n.id === selectedNoteId) ?? null,
    [notes, selectedNoteId],
  );

  // When a note is selected AND the active tool matches its kind, the
  // right-panel controls display that note's own values instead of the
  // persisted store defaults. This lets the user see at a glance what
  // the clicked callout/highlight is currently using, and makes the
  // color picker / size input / bold toggle / opacity slider act as
  // "edit this note" controls. When no note is selected (or the kinds
  // differ), the controls fall back to the store defaults so new notes
  // inherit them on creation.
  const displayNoteColor =
    selectedNote && activeNoteKind === selectedNote.kind
      ? selectedNote.color
      : activeNoteColor;
  const displayCalloutTextColor =
    selectedNote && selectedNote.kind === "callout" && activeNoteKind === "callout"
      ? selectedNote.textColor ?? DEFAULT_CALLOUT_TEXT_COLOR
      : calloutTextColor;
  const displayCalloutFontSize =
    selectedNote && selectedNote.kind === "callout" && activeNoteKind === "callout"
      ? selectedNote.fontSize ?? DEFAULT_CALLOUT_FONT_SIZE
      : calloutDefaultFontSize;
  const displayCalloutBold =
    selectedNote && selectedNote.kind === "callout" && activeNoteKind === "callout"
      ? selectedNote.bold ?? false
      : calloutDefaultBold;
  const displayCalloutOpacity =
    selectedNote && selectedNote.kind === "callout" && activeNoteKind === "callout"
      ? selectedNote.opacity ?? DEFAULT_CALLOUT_OPACITY
      : calloutOpacity;

  const exportSuccessTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    return () => {
      if (exportSuccessTimerRef.current) {
        clearTimeout(exportSuccessTimerRef.current);
      }
    };
  }, []);

  async function handleExportAnnotatedPdf() {
    if (!selectedPdfId) return;
    const localPath = pdfPathsById[selectedPdfId];
    if (!localPath) {
      console.warn(
        "[ParsingPage] cannot export: original PDF path not known for",
        selectedPdfId,
      );
      return;
    }
    const pdfNotes = getNotes(selectedPdfId);
    if (pdfNotes.length === 0) {
      window.alert(t("parsing.noNotesToExport"));
      return;
    }
    setExportingPdf(true);
    try {
      const pdfName = selectedPdf?.name ?? selectedPdfId;
      const defaultName = `${pdfName.replace(/\.[^.]+$/, "")}-annotated.pdf`;
      const configuredDir = useSettingsStore
        .getState()
        .settings.exported_pdf_dir?.trim();

      let target: string | null;
      if (configuredDir) {
        target = buildDefaultSavePath(configuredDir, defaultName);
      } else {
        target = await hostAPI.showSaveAs({
          title: t("parsing.saveAnnotatedPdfTitle"),
          defaultPath: defaultName,
          filters: [{ name: "PDF Files", extensions: ["pdf"] }],
        });
      }
      if (!target) return;
      const bytes = await hostAPI.readPdfFile(localPath);
      // Lazy-load pdf-lib + fontkit (~1.2 MB) only on first export.
      const { writeNotesToPdf } = await import("../../pdf/annotation-writer");
      const annotated = await writeNotesToPdf(bytes, pdfNotes);
      await hostAPI.writePdfFile(target, annotated);
      // Flash a success state on the Export button for ~1.8 s.
      setExportSuccess(true);
      if (exportSuccessTimerRef.current) {
        clearTimeout(exportSuccessTimerRef.current);
      }
      exportSuccessTimerRef.current = setTimeout(() => {
        exportSuccessTimerRef.current = null;
        setExportSuccess(false);
      }, 1800);
    } catch (err) {
      console.error("[ParsingPage] annotated PDF export failed:", err);
      window.alert(
        t("parsing.exportFailed", {
          error: err instanceof Error ? err.message : String(err),
        }),
      );
    } finally {
      setExportingPdf(false);
    }
  }

  // Text extraction — pulls text from the already-loaded pdfjs-dist document
  // for the given bbox. Replaces the old backend /api/parse/extract-text call.
  // Returns the source's id *after* the text update — updateRectangle
  // content-rehashes on text change, so the input sourceId may be stale.
  async function extractAndSetText(
    pdfId: string,
    sourceId: string,
    bbox: { x0: number; y0: number; x1: number; y1: number; page: number },
    options?: { skipHistory?: boolean },
  ): Promise<string | null> {
    const doc = pdfDocRef.current;
    if (!doc) return sourceId;
    try {
      const text = await extractTextInBbox(doc, bbox.page, bbox);
      if (!text || selectedPdfIdRef.current !== pdfId) return sourceId;
      const newId = updateRectangle(pdfId, sourceId, { text }, options);
      void saveSources(pdfId).catch((err) => {
        console.error("Failed to save extracted text:", err);
      });
      return newId;
    } catch (e) {
      console.error("Failed to extract text:", e);
      return null;
    }
  }

  // Mouse handlers - use refs to avoid stale closure issues
  const scaleRef = useRef(scale);
  scaleRef.current = scale;
  const selectedPdfIdRef = useRef(selectedPdfId);
  selectedPdfIdRef.current = selectedPdfId;
  const pageOffsetsRef = useRef(pageOffsets);
  pageOffsetsRef.current = pageOffsets;
  const pagesRef = useRef(pages);
  pagesRef.current = pages;
  const maxPageWidthRef = useRef(maxPageWidth);
  maxPageWidthRef.current = maxPageWidth;
  const pdfDocRef = useRef(pdfDoc);
  pdfDocRef.current = pdfDoc;

  const windowInteractionCleanupRef = useRef<(() => void) | null>(null);
  useEffect(() => () => { windowInteractionCleanupRef.current?.(); }, []);

  function onRectMouseDown(
    e: React.MouseEvent,
    source: SourceRectangle,
    draggable = true,
  ) {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    pageRootRef.current?.focus({ preventScroll: true });
    suppressPageClickRef.current = true;
    setSelectedSourceId(source.id);
    if (!draggable) return;
    const pdfId = selectedPdfIdRef.current;
    if (!pdfId) return;
    dragIntentRef.current = {
      pdfId,
      sourceId: source.id,
      startX: e.clientX,
      startY: e.clientY,
      origBbox: { ...source.bbox },
    };
    dragStartedRef.current = false;
    attachWindowInteraction();
  }

  const onWindowMouseMove = useCallback((e: MouseEvent) => {
    // If all buttons were released outside the window without firing mouseup,
    // finish the interaction cleanly instead of sticking to the cursor.
    if (e.buttons === 0 && (dragIntentRef.current || resizingRef.current || drawingRef.current)) {
      finishInteractionRef.current(e);
      return;
    }
    const currentScale = scaleRef.current;

    if (dragIntentRef.current) {
      const pdfId = dragIntentRef.current.pdfId;
      const dx = e.clientX - dragIntentRef.current.startX;
      const dy = e.clientY - dragIntentRef.current.startY;
      if (!dragStartedRef.current && Math.abs(dx) + Math.abs(dy) > 3) {
        dragStartedRef.current = true;
        beginEdit(pdfId);
      }
      if (dragStartedRef.current) {
        const pdfDx = dx / currentScale;
        const pdfDy = dy / currentScale;
        const ob = dragIntentRef.current.origBbox;
        updateRectangleSilent(pdfId, dragIntentRef.current.sourceId, {
          bbox: {
            x0: ob.x0 + pdfDx,
            y0: ob.y0 + pdfDy,
            x1: ob.x1 + pdfDx,
            y1: ob.y1 + pdfDy,
            page: ob.page,
          },
        });
      }
    } else if (resizingRef.current) {
      const pdfId = resizingRef.current.pdfId;
      const dx = (e.clientX - resizingRef.current.startX) / currentScale;
      const dy = (e.clientY - resizingRef.current.startY) / currentScale;
      const ob = resizingRef.current.origBbox;
      let { x0, y0, x1, y1 } = ob;
      const h = resizingRef.current.handle;
      if (h.includes("w")) x0 = Math.min(ob.x0 + dx, x1 - 10);
      if (h.includes("e")) x1 = Math.max(ob.x1 + dx, x0 + 10);
      if (h.includes("n")) y0 = Math.min(ob.y0 + dy, y1 - 10);
      if (h.includes("s")) y1 = Math.max(ob.y1 + dy, y0 + 10);
      updateRectangleSilent(pdfId, resizingRef.current.sourceId, {
        bbox: { x0, y0, x1, y1, page: ob.page },
      });
    } else if (drawingRef.current) {
      drawingRef.current = {
        ...drawingRef.current,
        currentX: e.clientX,
        currentY: e.clientY,
      };
      setDrawingState({ ...drawingRef.current });
    }
  }, []);

  const onWindowMouseUp = useCallback((e?: MouseEvent) => {
    // Drawing (right-click hold) should only finish on right-button release (or blur)
    if (drawingRef.current && e && e.type === "mouseup" && e.button !== 2) return;
    windowInteractionCleanupRef.current?.();
    windowInteractionCleanupRef.current = null;
    const currentScale = scaleRef.current;
    const currentPageOffsets = pageOffsetsRef.current;
    const hadDrag = dragIntentRef.current && dragStartedRef.current;
    const hadResize = resizingRef.current;
    const interactionPdfId =
      dragIntentRef.current?.pdfId ??
      resizingRef.current?.pdfId ??
      drawingRef.current?.pdfId ??
      selectedPdfIdRef.current;

    if (drawingRef.current && interactionPdfId) {
      const docEl = viewerRef.current?.querySelector(
        "[data-viewer-document]",
      ) as HTMLElement | null;
      if (docEl) {
        const rect = docEl.getBoundingClientRect();
        const drawing = drawingRef.current;
        const sx0 = Math.min(drawing.startX, drawing.currentX) - rect.left;
        const sy0 = Math.min(drawing.startY, drawing.currentY) - rect.top;
        const sx1 = Math.max(drawing.startX, drawing.currentX) - rect.left;
        const sy1 = Math.max(drawing.startY, drawing.currentY) - rect.top;
        const pdfX0 = sx0 / currentScale;
        const pdfY0 = sy0 / currentScale;
        const pdfX1 = sx1 / currentScale;
        const pdfY1 = sy1 / currentScale;
        const centerY = (pdfY0 + pdfY1) / 2;
        let targetPage = 0;
        for (let i = 0; i < currentPageOffsets.length; i++) {
          if (
            i + 1 < currentPageOffsets.length &&
            centerY >= currentPageOffsets[i + 1]
          )
            continue;
          targetPage = i;
          break;
        }
        const pageY0 = pdfY0 - currentPageOffsets[targetPage];
        const pageY1 = pdfY1 - currentPageOffsets[targetPage];
        const targetPageObj = pagesRef.current[targetPage];
        const pageLeftOffset = targetPageObj
          ? (maxPageWidthRef.current - targetPageObj.width) / 2
          : 0;
        const pageX0 = pdfX0 - pageLeftOffset;
        const pageX1 = pdfX1 - pageLeftOffset;

        if (pageX1 - pageX0 > 5 && pdfY1 - pdfY0 > 5) {
          const counter = ++manualCounterRef.current;
          const newId = `${interactionPdfId}_ref_manual_${counter}`;
          const newBbox = {
            x0: pageX0,
            y0: pageY0,
            x1: pageX1,
            y1: pageY1,
            page: targetPage,
          };
          const addedId = addRectangle(interactionPdfId, {
            id: newId,
            pdf_id: interactionPdfId,
            bbox: newBbox,
            text: "",
            ref_number: undefined,
            status: "edited",
          });
          setSelectedSourceId(addedId);
          void saveSources(interactionPdfId).catch((err) => {
            console.error("Draw save failed:", err);
          });
          // extractAndSetText returns the post-renumber id; without
          // re-selecting it the freshly drawn box loses selection and
          // the user has to left-click it to re-select.
          void extractAndSetText(interactionPdfId, addedId, newBbox, { skipHistory: true }).then((finalId) => {
            if (finalId) setSelectedSourceId(prev => (prev === addedId ? finalId : prev));
          });
        }
      }
    }

    if (hadDrag && dragIntentRef.current) {
      const pdfId = dragIntentRef.current.pdfId;
      const draggedId = dragIntentRef.current.sourceId;
      void saveSources(pdfId).catch((e) => {
        console.error("Drag save failed:", e);
      });
      const currentSources =
        useSourcesStore.getState().sourcesByPdf[pdfId] ?? [];
      const movedSource = currentSources.find((s) => s.id === draggedId);
      if (movedSource) {
        void extractAndSetText(pdfId, draggedId, movedSource.bbox, { skipHistory: true }).then((finalId) => {
          if (finalId) setSelectedSourceId(prev => (prev === draggedId ? finalId : prev));
        });
      }
    }
    if (hadResize) {
      const pdfId = resizingRef.current!.pdfId;
      const resizedId = hadResize.sourceId;
      void saveSources(pdfId).catch((e) => {
        console.error("Resize save failed:", e);
      });
      const currentSources =
        useSourcesStore.getState().sourcesByPdf[pdfId] ?? [];
      const resizedSource = currentSources.find(
        (s) => s.id === resizedId,
      );
      if (resizedSource) {
        void extractAndSetText(pdfId, resizedId, resizedSource.bbox, { skipHistory: true }).then((finalId) => {
          if (finalId) setSelectedSourceId(prev => (prev === resizedId ? finalId : prev));
        });
      }
    }

    dragIntentRef.current = null;
    dragStartedRef.current = false;
    resizingRef.current = null;
    drawingRef.current = null;
    setDrawingState(null);
  }, []);

  const finishInteractionRef = useRef(onWindowMouseUp);
  finishInteractionRef.current = onWindowMouseUp;

  function attachWindowInteraction() {
    windowInteractionCleanupRef.current?.();
    const onBlur = () => finishInteractionRef.current();
    window.addEventListener("mousemove", onWindowMouseMove);
    window.addEventListener("mouseup", onWindowMouseUp);
    window.addEventListener("blur", onBlur);
    windowInteractionCleanupRef.current = () => {
      window.removeEventListener("mousemove", onWindowMouseMove);
      window.removeEventListener("mouseup", onWindowMouseUp);
      window.removeEventListener("blur", onBlur);
    };
  }

  function onHandleMouseDown(
    e: React.MouseEvent,
    source: SourceRectangle,
    handle: string,
  ) {
    e.preventDefault();
    e.stopPropagation();
    pageRootRef.current?.focus({ preventScroll: true });
    suppressPageClickRef.current = true;
    if (!selectedPdfId) return;
    beginEdit(selectedPdfId);
    resizingRef.current = {
      pdfId: selectedPdfId,
      sourceId: source.id,
      handle,
      startX: e.clientX,
      startY: e.clientY,
      origBbox: { ...source.bbox },
    };
    attachWindowInteraction();
  }

  function onDocumentContextMenu(e: React.MouseEvent) {
    e.preventDefault();
  }

  function onDocumentMouseDown(e: React.MouseEvent) {
    if (e.button !== 2) return;
    if (!selectedPdfId) return;
    pageRootRef.current?.focus({ preventScroll: true });
    suppressPageClickRef.current = true;
    const docEl = viewerRef.current?.querySelector(
      "[data-viewer-document]",
    ) as HTMLElement | null;
    if (!docEl) return;
    const rect = docEl.getBoundingClientRect();
    const relY = (e.clientY - rect.top) / scale;
    let targetPage = 0;
    for (let i = 0; i < pageOffsets.length; i++) {
      if (i + 1 < pageOffsets.length && relY >= pageOffsets[i + 1]) continue;
      targetPage = i;
      break;
    }
    const d = {
      pdfId: selectedPdfId,
      page: targetPage,
      startX: e.clientX,
      startY: e.clientY,
      currentX: e.clientX,
      currentY: e.clientY,
    };
    drawingRef.current = d;
    setDrawingState(d);
    attachWindowInteraction();
  }

  function onPageClick(e?: React.MouseEvent) {
    if (suppressPageClickRef.current) {
      suppressPageClickRef.current = false;
      return;
    }
    setSelectedSourceId(null);
    const target = e?.target as HTMLElement | null;
    if (!target || !target.closest('[data-note-id]')) {
      setSelectedNoteId(null);
    }
  }

  function drawPreviewStyle(): React.CSSProperties {
    if (!drawingState || !viewerRef.current) return { display: "none" };
    const viewerRect = viewerRef.current.getBoundingClientRect();
    const x0 =
      Math.min(drawingState.startX, drawingState.currentX) -
      viewerRect.left +
      viewerRef.current.scrollLeft;
    const y0 =
      Math.min(drawingState.startY, drawingState.currentY) -
      viewerRect.top +
      viewerRef.current.scrollTop;
    const w = Math.abs(drawingState.currentX - drawingState.startX);
    const h = Math.abs(drawingState.currentY - drawingState.startY);
    return { left: x0, top: y0, width: w, height: h };
  }

  function onKeyDown(e: React.KeyboardEvent) {
    // Don't hijack keys while the user is typing in a text field
    // (e.g. the callout text editor or source detail inputs).
    const target = e.target as HTMLElement | null;
    const isEditable =
      target instanceof HTMLInputElement ||
      target instanceof HTMLTextAreaElement ||
      target instanceof HTMLSelectElement ||
      (target?.isContentEditable ?? false);
    // The note-delete handler (document, capture phase) already consumed
    // this Delete. Handling it again here also removed the hidden source.
    if (e.defaultPrevented) return;
    // Text fields keep their native Ctrl+Z / Space behaviour. Space used to
    // be swallowed and merge sources while typing in the notes panel.
    if (isEditable) return;

    if (e.key === "Delete" && selectedSourceId && selectedPdfId) {
      handleRemoveSource(selectedSourceId);
    }
    if (e.key === "z" && (e.ctrlKey || e.metaKey) && !e.shiftKey) {
      e.preventDefault();
      handleRevert();
    }
    if (e.key === " " && selectedSourceId && selectedPdfId) {
      e.preventDefault();
      const pdfId = selectedPdfId;
      const newId = mergeWithPrevious(pdfId, selectedSourceId);
      if (newId) {
        setSelectedSourceId(newId);
        void saveSources(pdfId).catch((err) => {
          console.error("Merge save failed:", err);
        });
      }
    }
  }

  const selectedSource = useMemo(
    () =>
      selectedSourceId
        ? (sources.find((s) => s.id === selectedSourceId) ?? null)
        : null,
    [sources, selectedSourceId],
  );
  const selectedSourceStatus = selectedSource?.status ?? null;

  // Fetch parsed fields when a source is selected (debounced, cached)
  useEffect(() => {
    const text = selectedSource?.text;
    if (!selectedSource || !text) {
      setParsedFields(null);
      setParsedFieldsLoading(false);
      return;
    }

    // Check cache by text — edits to a rectangle change the text, so a
    // stale cached result can never shadow fresh text.
    const cached = parsedFieldsCache.current[text];
    if (cached) {
      setParsedFields(cached);
      setParsedFieldsLoading(false);
      return;
    }

    let cancelled = false;
    setParsedFieldsLoading(true);
    const timer = setTimeout(() => {
      api
        .extractFields(text)
        .then((result) => {
          const cache = parsedFieldsCache.current;
          const keys = Object.keys(cache);
          if (keys.length >= 500) {
            delete cache[keys[0]];
          }
          cache[text] = result;
          if (!cancelled) {
            setParsedFields(result);
          }
        })
        .catch(() => {
          if (!cancelled) {
            setParsedFields(null);
          }
        })
        .finally(() => {
          if (!cancelled) {
            setParsedFieldsLoading(false);
          }
        });
    }, PARSE_FIELD_DEBOUNCE_MS);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [selectedSource?.id, selectedSource?.text]);

  const HANDLES = ["n", "s", "w", "e", "nw", "ne", "sw", "se"] as const;

  return (
    <div
      ref={pageRootRef}
      className={styles["parsing-page"]}
      tabIndex={-1}
      onKeyDown={onKeyDown}
    >
      {/* Left Panel: PDF List */}
      <ParsingPdfSidebar
        allPdfs={allPdfs}
        sortedPdfs={sortedPdfs}
        selectedPdfId={selectedPdfId}
        loading={loading}
        isDragOver={isDragOver}
        sortKey={sortKey}
        sortAsc={sortAsc}
        lastSessionPdfs={lastSessionPdfs}
        onDragEnter={handleDragEnter}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
        onImport={handleImport}
        onToggleAllApproval={handleToggleAllApproval}
        onToggleSort={toggleSort}
        onImportPdfPaths={importPdfPaths}
        onRemoveFromLastSession={removeFromLastSession}
        onSelectPdf={selectPdf}
        onToggleApproval={toggleApproval}
        onRemovePdf={handleRemovePdf}
      />

      {/* Center Panel: PDF Viewer */}
      <section className={styles["viewer-panel"]}>
        {!selectedPdfId ? (
          <div className={styles["viewer-empty"]}>
            <div className={styles["viewer-empty-icon"]}>&#x25E7;</div>
            <p>{t("parsing.selectPdfToView")}</p>
          </div>
        ) : loadingPages ? (
          <div className={styles["viewer-empty"]}>
            <div className={styles["viewer-loading"]}>&#x25CC;</div>
            <p>{t("parsing.loadingDocument")}</p>
          </div>
        ) : pages.length > 0 ? (
          <>
            {/* Zoom toolbar */}
            <div className={styles["zoom-toolbar"]}>
              <div className={styles["toolbar-group-left"]}>
                <button
                  className={`${styles["zoom-btn"]} ${styles["zoom-text"]}`}
                  onClick={handleRevert}
                  disabled={!canRevertCurrent}
                  title={t("parsing.undo")}
                >
                  &#x21B6; {t("parsing.undo")}
                </button>
                <button
                  className={`${styles["zoom-btn"]} ${styles["zoom-text"]}`}
                  onClick={handleRevertToOriginal}
                  disabled={!canResetCurrent}
                  title={
                    activeNoteKind !== null
                      ? t("parsing.resetAllNotes")
                      : t("parsing.reset")
                  }
                >
                  &#x21BA; {t("parsing.reset")}
                </button>
              </div>

              <div className={styles["toolbar-group-center"]}>
                <div className={styles["zoom-controls"]}>
                  <button
                    className={styles["zoom-btn"]}
                    onClick={zoomOut}
                    title={t("parsing.zoomOut")}
                  >
                    -
                  </button>
                  <button
                    className={`${styles["zoom-btn"]} ${styles["zoom-pct"]}`}
                    onClick={zoomFit}
                    title={t("parsing.fitToWidth")}
                    aria-label={t("parsing.fitToWidth")}
                  >
                    {zoomPercent}%
                  </button>
                  <button
                    className={styles["zoom-btn"]}
                    onClick={zoomIn}
                    title={t("parsing.zoomIn")}
                  >
                    +
                  </button>
                </div>
              </div>

              <div className={styles["toolbar-group-right"]}>
                <div className={styles["hints-trigger"]}>
                  <span className={styles["hints-icon"]}>i</span>
                  <div className={styles["hints-popup"]}>
                    <div className={styles["hint-row"]}>
                      <span className={styles["hint-keys"]}>{t("parsing.hints.leftClick")}</span>
                      <span className={styles["hint-desc"]}>{t("parsing.hints.selectMove")}</span>
                    </div>
                    <div className={styles["hint-row"]}>
                      <span className={styles["hint-keys"]}>{t("parsing.hints.rightHold")}</span>
                      <span className={styles["hint-desc"]}>{t("parsing.hints.drawNew")}</span>
                    </div>
                    <div className={styles["hint-row"]}>
                      <span className={styles["hint-keys"]}>{t("parsing.hints.del")}</span>
                      <span className={styles["hint-desc"]}>{t("parsing.hints.removeSource")}</span>
                    </div>
                    <div className={styles["hint-row"]}>
                      <span className={styles["hint-keys"]}>{t("parsing.hints.space")}</span>
                      <span className={styles["hint-desc"]}>{t("parsing.hints.mergePrevious")}</span>
                    </div>
                    <div className={styles["hint-row"]}>
                      <span className={styles["hint-keys"]}>{t("parsing.hints.ctrlZ")}</span>
                      <span className={styles["hint-desc"]}>{t("parsing.hints.undo")}</span>
                    </div>
                    <div className={styles["hint-row"]}>
                      <span className={styles["hint-keys"]}>{t("parsing.hints.ctrlScroll")}</span>
                      <span className={styles["hint-desc"]}>{t("parsing.hints.zoom")}</span>
                    </div>
                  </div>
                </div>
                <button
                  className={`${styles["toolbar-approve-btn"]} ${isApproved ? styles["toolbar-approved"] : ""}`}
                  onClick={handleApprove}
                  disabled={!sources.length}
                >
                  {isApproved ? t("parsing.approved") : t("parsing.approve")}
                </button>
              </div>
            </div>


            {/* Continuous document view */}
            <div
              className={styles["viewer-content"]}
              ref={viewerRef}
              data-scrollable
              role="button"
              tabIndex={0}
              aria-label={t("parsing.documentView")}
              onClick={onPageClick}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  onPageClick();
                }
                // Space is handled by the parent onKeyDown
              }}
            >
              <div
                data-viewer-document
                className={styles["viewer-document"]}
                style={{
                  width: maxPageWidth * scale,
                  height: totalHeight * scale,
                  margin: "0 auto",
                }}
                onContextMenu={onDocumentContextMenu}
                onMouseDown={onDocumentMouseDown}
              >
                {pages.map((page, idx) => (
                  <div key={page.page_num}>
                    {pdfDoc && (
                      <div
                        data-page-num={page.page_num}
                        style={{
                          position: "absolute",
                          top: pageOffsets[idx] * scale,
                          left: ((maxPageWidth - page.width) / 2) * scale,
                          width: page.width * scale,
                          height: page.height * scale,
                        }}
                      >
                        {visiblePageIndices.has(idx) && (
                          <PdfPageCanvas
                            doc={pdfDoc}
                            pageNum={page.page_num + 1}
                            zoom={scale}
                          />
                        )}
                        {overlayPageNums.has(page.page_num) && (
                        <NotesLayer
                          // Notes are only visible while in notes mode, so
                          // they aren't cluttered by (or visually collide
                          // with) the yellow source-rectangle overlays.
                          notes={
                            activeNoteKind !== null
                              ? (overlaysByPage.notesOn.get(page.page_num) ?? EMPTY_NOTES)
                              : EMPTY_NOTES
                          }
                          scale={scale}
                          activeKind={activeNoteKind}
                          activeColor={activeNoteColor}
                          pageWidth={page.width}
                          pageHeight={page.height}
                          onCreateCallout={(bbox) =>
                            handleCreateCallout(page.page_num, bbox)
                          }
                          onCreateHighlight={(bbox) =>
                            handleCreateHighlight(page.page_num, bbox)
                          }
                          onSelectNote={handleSelectNote}
                          selectedNoteId={selectedNoteId}
                          onUpdateNoteBbox={(noteId, bbox) => {
                            if (!selectedPdfId) return;
                            updateNote(selectedPdfId, noteId, { bbox });
                          }}
                          onMoveNoteToPage={(noteId, pageNum, bbox) => {
                            if (!selectedPdfId) return;
                            updateNote(selectedPdfId, noteId, {
                              pageNum,
                              bbox,
                            });
                          }}
                          onBeginNoteEdit={() => {
                            if (selectedPdfId) beginNoteEdit(selectedPdfId);
                          }}
                        />
                        )}
                      </div>
                    )}
                    {idx > 0 && (
                      <div
                        className={styles["page-boundary"]}
                        style={{
                          top: pageOffsets[idx] * scale,
                          width: maxPageWidth * scale,
                        }}
                      />
                    )}
                    {/* Source rectangles for this page — hidden while in
                        notes mode so they don't intercept text-selection
                        drags or callout draws. */}
                    {activeNoteKind === null &&
                      overlayPageNums.has(page.page_num) &&
                      sourcesForPage(page.page_num).map((source) => (
                      <div
                        key={source.id}
                        className={`${styles["source-rect"]} ${selectedSourceId === source.id ? styles["source-selected"] : ""}`}
                        style={{
                          left: ((maxPageWidth - page.width) / 2 + source.bbox.x0) * scale,
                          top: (pageOffsets[idx] + source.bbox.y0) * scale,
                          width: (source.bbox.x1 - source.bbox.x0) * scale,
                          height: (source.bbox.y1 - source.bbox.y0) * scale,
                        }}
                        title={source.text || t("parsing.noText")}
                        onMouseDown={(e) => onRectMouseDown(e, source)}
                      >
                        <span className={styles["ref-label"]}>
                          {source.ref_number != null
                            ? `[${source.ref_number}]`
                            : "[+]"}
                        </span>
                        {selectedSourceId === source.id &&
                          HANDLES.map((h) => (
                            <div
                              key={h}
                              className={`${styles["resize-handle"]} ${styles[`rh-${h}`]}`}
                              onMouseDown={(e) =>
                                onHandleMouseDown(e, source, h)
                              }
                            />
                          ))}
                      </div>
                    ))}
                    {/* Multi-page continuation bboxes — also hidden in notes mode. */}
                    {activeNoteKind === null &&
                      overlayPageNums.has(page.page_num) &&
                      extraBboxesForPage(page.page_num).map(
                        ({ source, bbox }) => (
                          <div
                            key={`${source.id}_page${bbox.page}`}
                            className={`${styles["source-rect"]} ${styles["source-rect-continuation"]} ${selectedSourceId === source.id ? styles["source-selected"] : ""}`}
                            style={{
                              left: ((maxPageWidth - page.width) / 2 + bbox.x0) * scale,
                              top: (pageOffsets[idx] + bbox.y0) * scale,
                              width: (bbox.x1 - bbox.x0) * scale,
                              height: (bbox.y1 - bbox.y0) * scale,
                            }}
                            title={source.text || t("parsing.noText")}
                            onMouseDown={(e) => onRectMouseDown(e, source, false)}
                          />
                        ),
                      )}
                  </div>
                ))}
              </div>

              {/* Draw preview rectangle */}
              {drawingState && (
                <div
                  className={styles["draw-preview"]}
                  style={drawPreviewStyle()}
                />
              )}
            </div>
          </>
        ) : (
          <div className={styles["viewer-empty"]}>
            <p>{t("parsing.unableToLoad")}</p>
          </div>
        )}
      </section>

      {/* Right Panel: Actions & Source Detail (or Notes when notes mode is on) */}
      <aside className={styles["actions-panel"]}>
        {selectedPdf && activeNoteKind !== null ? (
          <ParsingNotesPanel
            selectedPdfId={selectedPdfId}
            pdfDoc={pdfDoc}
            sourcesCount={sources.length}
            notesCount={notes.length}
            activeNoteKind={activeNoteKind}
            selectedNote={selectedNote}
            displayNoteColor={displayNoteColor}
            displayCalloutOpacity={displayCalloutOpacity}
            displayCalloutTextColor={displayCalloutTextColor}
            displayCalloutFontSize={displayCalloutFontSize}
            displayCalloutBold={displayCalloutBold}
            autoCalloutTextFabricated={autoCalloutTextFabricated}
            autoCalloutTextCitation={autoCalloutTextCitation}
            exportingPdf={exportingPdf}
            exportSuccess={exportSuccess}
            noteEditorRef={noteEditorRef}
            onApplyColorChoice={applyColorChoice}
            onUpdateSetting={updateSetting}
            onRunAutoAnnotate={runAutoAnnotateForDecisionTag}
            onUpdateSelectedNoteText={handleUpdateSelectedNoteText}
            onDeleteSelectedNote={handleDeleteSelectedNote}
            onExportAnnotatedPdf={handleExportAnnotatedPdf}
          />
        ) : selectedPdf ? (
          <ParsingSourceDetailPanel
            pdfDoc={pdfDoc}
            notesCount={notes.length}
            selectedSource={selectedSource}
            selectedSourceStatus={selectedSourceStatus}
            parsedFields={parsedFields}
            parsedFieldsLoading={parsedFieldsLoading}
            rawTextExpanded={rawTextExpanded}
            onToggleRawText={() => setRawTextExpanded((v) => !v)}
            onRemoveSource={handleRemoveSource}
          />
        ) : (
          <div className={styles["actions-empty"]}>
            <p className={styles["actions-empty-text"]}>
              {t("parsing.selectDocumentActions")}
            </p>
          </div>
        )}
      </aside>
    </div>
  );
}
