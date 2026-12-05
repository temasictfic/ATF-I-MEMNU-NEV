// Renders notes (highlights + callouts) over a single PDF page, parallel to
// the existing source-rectangle overlay. Also owns the draw-rect gesture for
// callout creation; highlight creation lives in ParsingPage because selections
// can span pages.
//
// Callouts are interactive: once in any Notes mode, clicking a callout selects
// it, dragging the body moves it, and dragging one of 8 handles resizes it.
// Highlights remain passive markings (click to select only).

import React, { useEffect, useRef, useState } from 'react'
import type { Note, NoteKind, NoteQuad } from '../../stores/notes-store'
import {
  DEFAULT_CALLOUT_FONT_SIZE,
  DEFAULT_CALLOUT_OPACITY,
} from '../../stores/notes-store'
import { SCALE } from '../../pdf/types'
import styles from './ParsingPage.module.css'

// Outline color shared by selected highlights and selected callouts.
const SELECTED_OUTLINE = '#1f2937'

interface Props {
  notes: Note[]
  scale: number
  activeKind: NoteKind | null
  activeColor: string
  // Width/height of the page at natural (SCALE) pixel resolution, before the
  // user zoom factor. Used to clamp callout draws.
  pageWidth: number
  pageHeight: number
  onCreateCallout: (bbox: { x0: number; y0: number; x1: number; y1: number }) => void
  onCreateHighlight: (bbox: { x0: number; y0: number; x1: number; y1: number }) => void
  onSelectNote: (noteId: string) => void
  selectedNoteId: string | null
  onUpdateNoteBbox: (noteId: string, bbox: NoteQuad) => void
  onMoveNoteToPage: (noteId: string, pageNum: number, bbox: NoteQuad) => void
  onBeginNoteEdit: () => void
}

interface DrawState {
  startX: number
  startY: number
  currentX: number
  currentY: number
}

const HANDLES = ['nw', 'n', 'ne', 'e', 'se', 's', 'sw', 'w'] as const
type Handle = (typeof HANDLES)[number]

// Minimum on-screen size (SCALE pixels) for a callout. Matches the creation
// threshold in onMouseUp so drag-resizing can't shrink a callout below the
// size it could have been drawn at.
const MIN_CALLOUT_SIZE_PX = 8

export const NotesLayer = React.memo(function NotesLayer({
  notes,
  scale,
  activeKind,
  activeColor,
  pageWidth,
  pageHeight,
  onCreateCallout,
  onCreateHighlight,
  onSelectNote,
  selectedNoteId,
  onUpdateNoteBbox,
  onMoveNoteToPage,
  onBeginNoteEdit,
}: Props) {
  const [drawing, setDrawing] = useState<DrawState | null>(null)
  const drawingRef = useRef<DrawState | null>(null)
  const cleanupDrawRef = useRef<(() => void) | null>(null)
  const containerRef = useRef<HTMLDivElement | null>(null)
  const latestDrawPropsRef = useRef({
    scale,
    pageWidth,
    pageHeight,
    activeKind,
    onCreateCallout,
    onCreateHighlight,
  })
  latestDrawPropsRef.current = {
    scale,
    pageWidth,
    pageHeight,
    activeKind,
    onCreateCallout,
    onCreateHighlight,
  }

  useEffect(() => {
    return () => {
      cleanupDrawRef.current?.()
      cleanupDrawRef.current = null
    }
  }, [])

  const isDrawKind = activeKind === 'callout' || activeKind === 'highlight'

  const onMouseDown = (e: React.MouseEvent) => {
    if (!isDrawKind) return
    if (e.button !== 0) return
    const container = containerRef.current
    if (!container) return
    e.preventDefault()
    e.stopPropagation()
    const rect = container.getBoundingClientRect()
    const x = Math.max(0, Math.min(pageWidth, (e.clientX - rect.left) / scale))
    const y = Math.max(0, Math.min(pageHeight, (e.clientY - rect.top) / scale))
    const initial: DrawState = { startX: x, startY: y, currentX: x, currentY: y }
    drawingRef.current = initial
    setDrawing(initial)

    cleanupDrawRef.current?.()
    const onMove = (ev: MouseEvent) => {
      if (ev.buttons === 0) {
        onUp()
        return
      }
      const cur = drawingRef.current
      const el = containerRef.current
      if (!cur || !el) return
      const { scale: s, pageWidth: pw, pageHeight: ph } = latestDrawPropsRef.current
      const r = el.getBoundingClientRect()
      const nx = Math.max(0, Math.min(pw, (ev.clientX - r.left) / s))
      const ny = Math.max(0, Math.min(ph, (ev.clientY - r.top) / s))
      const next: DrawState = { ...cur, currentX: nx, currentY: ny }
      drawingRef.current = next
      setDrawing(next)
    }
    const onUp = () => {
      cleanupDrawRef.current?.()
      cleanupDrawRef.current = null
      const cur = drawingRef.current
      drawingRef.current = null
      setDrawing(null)
      if (!cur) return
      const x0 = Math.min(cur.startX, cur.currentX)
      const y0 = Math.min(cur.startY, cur.currentY)
      const x1 = Math.max(cur.startX, cur.currentX)
      const y1 = Math.max(cur.startY, cur.currentY)
      // Minimum area; a missed click shouldn't spawn a note.
      if (x1 - x0 < MIN_CALLOUT_SIZE_PX || y1 - y0 < MIN_CALLOUT_SIZE_PX) return
      const { activeKind: kind, onCreateHighlight: createHl, onCreateCallout: createCo } =
        latestDrawPropsRef.current
      if (kind === 'highlight') {
        createHl({ x0, y0, x1, y1 })
      } else {
        createCo({ x0, y0, x1, y1 })
      }
    }
    window.addEventListener('mousemove', onMove)
    window.addEventListener('mouseup', onUp)
    window.addEventListener('blur', onUp)
    cleanupDrawRef.current = () => {
      window.removeEventListener('mousemove', onMove)
      window.removeEventListener('mouseup', onUp)
      window.removeEventListener('blur', onUp)
    }
  }

  const showDrawPreview = drawing !== null
  const drawStyle = drawing
    ? {
        left: Math.min(drawing.startX, drawing.currentX) * scale,
        top: Math.min(drawing.startY, drawing.currentY) * scale,
        width: Math.abs(drawing.currentX - drawing.startX) * scale,
        height: Math.abs(drawing.currentY - drawing.startY) * scale,
      }
    : undefined

  // In both highlight and callout modes the layer captures pointer events so
  // it can own the draw-rect gesture. Outside those modes it stays click-
  // through; only the per-callout elements (below) opt in via pointer events
  // so they can still be selected/dragged.
  const layerPointerEvents = isDrawKind ? 'auto' : 'none'
  const interactiveCallouts = activeKind !== null

  return (
    <div
      ref={containerRef}
      className={styles['notes-layer']}
      style={{
        position: 'absolute',
        inset: 0,
        pointerEvents: layerPointerEvents,
        cursor: isDrawKind ? 'crosshair' : 'default',
      }}
      onMouseDown={onMouseDown}
    >
      {/* Render highlights first, callouts second: later DOM nodes sit on
          top, so overlapping click targets resolve to the callout first —
          which is what the user wants because callouts usually need to
          be moved/edited, highlights are static markers. */}
      {[...notes]
        .sort((a, b) => {
          if (a.kind === b.kind) return 0
          return a.kind === 'highlight' ? -1 : 1
        })
        .map(note =>
          note.kind === 'highlight' ? (
            <HighlightBox
              key={note.id}
              note={note}
              scale={scale}
              selected={note.id === selectedNoteId}
              onSelect={onSelectNote}
            />
          ) : (
            <CalloutBox
              key={note.id}
              note={note}
              scale={scale}
              pageWidth={pageWidth}
              pageHeight={pageHeight}
              selected={note.id === selectedNoteId}
              interactive={interactiveCallouts}
              opacity={note.opacity ?? DEFAULT_CALLOUT_OPACITY}
              onSelect={onSelectNote}
              onUpdateBbox={onUpdateNoteBbox}
              onMoveToPage={onMoveNoteToPage}
              onBeginEdit={onBeginNoteEdit}
              containerRef={containerRef}
            />
          ),
      )}
      {showDrawPreview && drawStyle && (
        <div
          className={styles['notes-draw-preview']}
          style={{
            position: 'absolute',
            ...drawStyle,
            border: `2px dashed ${activeColor}`,
            background: `${activeColor}40`,
            pointerEvents: 'none',
          }}
        />
      )}
    </div>
  )
})

interface HighlightBoxProps {
  note: Note
  scale: number
  selected: boolean
  onSelect: (id: string) => void
}

function HighlightBox({ note, scale, selected, onSelect }: HighlightBoxProps) {
  const quads = note.quads && note.quads.length > 0 ? note.quads : [note.bbox]
  return (
    <span title={note.text || '(highlight)'}>
      {quads.map((q, i) => (
        <div
          key={`${note.id}_${i}`}
          data-note-id={note.id}
          style={{
            position: 'absolute',
            left: q.x0 * scale,
            top: q.y0 * scale,
            width: (q.x1 - q.x0) * scale,
            height: (q.y1 - q.y0) * scale,
            background: note.color,
            opacity: 0.4,
            mixBlendMode: 'multiply',
            outline: selected ? `1px solid ${SELECTED_OUTLINE}` : undefined,
            pointerEvents: 'auto',
          }}
          onMouseDown={e => {
            e.stopPropagation()
            onSelect(note.id)
          }}
        />
      ))}
    </span>
  )
}

interface CalloutBoxProps {
  note: Note
  scale: number
  pageWidth: number
  pageHeight: number
  selected: boolean
  interactive: boolean
  opacity: number
  onSelect: (id: string) => void
  onUpdateBbox: (noteId: string, bbox: NoteQuad) => void
  onMoveToPage: (noteId: string, pageNum: number, bbox: NoteQuad) => void
  onBeginEdit: () => void
  containerRef: React.RefObject<HTMLDivElement | null>
}

interface DragState {
  mode: 'move' | 'resize'
  handle?: Handle
  startClientX: number
  startClientY: number
  origBbox: NoteQuad
  didBeginEdit: boolean
}

const DRAG_THRESHOLD_PX = 3

function CalloutBox({
  note,
  scale,
  pageWidth,
  pageHeight,
  selected,
  interactive,
  opacity,
  onSelect,
  onUpdateBbox,
  onMoveToPage,
  onBeginEdit,
  containerRef,
}: CalloutBoxProps) {
  // Drag/resize state and latest props live on refs so the window-level
  // mousemove/mouseup listeners always see fresh values without re-binding.
  const dragRef = useRef<DragState | null>(null)
  const latestRef = useRef({
    note,
    scale,
    pageWidth,
    pageHeight,
    onUpdateBbox,
    onMoveToPage,
    onBeginEdit,
    containerRef,
  })
  latestRef.current = {
    note,
    scale,
    pageWidth,
    pageHeight,
    onUpdateBbox,
    onMoveToPage,
    onBeginEdit,
    containerRef,
  }

  const cleanupDragRef = useRef<(() => void) | null>(null)

  useEffect(() => {
    return () => {
      cleanupDragRef.current?.()
      cleanupDragRef.current = null
    }
  }, [])

  const startGesture = (
    e: React.MouseEvent,
    mode: 'move' | 'resize',
    handle?: Handle
  ) => {
    if (e.button !== 0) return
    e.preventDefault()
    e.stopPropagation()
    onSelect(note.id)
    dragRef.current = {
      mode,
      handle,
      startClientX: e.clientX,
      startClientY: e.clientY,
      origBbox: { ...note.bbox },
      didBeginEdit: false,
    }

    // Attach window mouse listeners only for the lifetime of an active drag
    // so dozens of idle CalloutBoxes don't run handlers on every mousemove.
    cleanupDragRef.current?.()
    const onMove = (ev: MouseEvent) => {
      if (ev.buttons === 0) {
        onUp(ev)
        return
      }
      const state = dragRef.current
      if (!state) return
      if (!state.didBeginEdit) {
        if (Math.hypot(ev.clientX - state.startClientX, ev.clientY - state.startClientY) <= DRAG_THRESHOLD_PX) {
          return
        }
        state.didBeginEdit = true
        // Snapshot pre-drag state once the pointer actually starts dragging so
        // simple selection clicks don't push no-op undo entries.
        latestRef.current.onBeginEdit()
      }
      const { scale: s, pageWidth: pw, pageHeight: ph } = latestRef.current
      const dxPx = (ev.clientX - state.startClientX) / s
      const dyPx = (ev.clientY - state.startClientY) / s
      const ob = state.origBbox

      let next: NoteQuad
      if (state.mode === 'move') {
        const width = ob.x1 - ob.x0
        const height = ob.y1 - ob.y0
        const x0 = ob.x0 + dxPx
        const y0 = ob.y0 + dyPx
        next = { x0, y0, x1: x0 + width, y1: y0 + height }
      } else {
        const h = state.handle ?? 'se'
        let { x0, y0, x1, y1 } = ob
        if (h.includes('w')) x0 = Math.min(ob.x0 + dxPx, x1 - MIN_CALLOUT_SIZE_PX)
        if (h.includes('e')) x1 = Math.max(ob.x1 + dxPx, x0 + MIN_CALLOUT_SIZE_PX)
        if (h.includes('n')) y0 = Math.min(ob.y0 + dyPx, y1 - MIN_CALLOUT_SIZE_PX)
        if (h.includes('s')) y1 = Math.max(ob.y1 + dyPx, y0 + MIN_CALLOUT_SIZE_PX)
        x0 = Math.max(0, x0)
        y0 = Math.max(0, y0)
        x1 = Math.min(pw, x1)
        y1 = Math.min(ph, y1)
        next = { x0, y0, x1, y1 }
      }
      latestRef.current.onUpdateBbox(latestRef.current.note.id, next)
    }
    const clampToCurrentPage = (bbox: NoteQuad, pw: number, ph: number): NoteQuad => {
      const width = bbox.x1 - bbox.x0
      const height = bbox.y1 - bbox.y0
      const x0 = Math.max(0, Math.min(bbox.x0, Math.max(0, pw - width)))
      const y0 = Math.max(0, Math.min(bbox.y0, Math.max(0, ph - height)))
      return { x0, y0, x1: x0 + width, y1: y0 + height }
    }
    const onUp = (ev?: MouseEvent) => {
      cleanupDragRef.current?.()
      cleanupDragRef.current = null
      const state = dragRef.current
      dragRef.current = null
      if (!state || !state.didBeginEdit || state.mode !== 'move') return
      const {
        note: latestNote,
        scale: s,
        pageWidth: pw,
        pageHeight: ph,
        onUpdateBbox: updateCb,
        onMoveToPage: moveCb,
      } = latestRef.current
      if (!ev) {
        updateCb(latestNote.id, clampToCurrentPage(latestNote.bbox, pw, ph))
        return
      }
      // Use elementsFromPoint so dragging upward onto page N-1 ignores this
      // callout (which is still a DOM child of page N) and finds page N-1 directly.
      const stack = document.elementsFromPoint(ev.clientX, ev.clientY)
      const targetEl = stack.find(
        (el): el is HTMLElement =>
          el instanceof HTMLElement && el.hasAttribute('data-page-num'),
      ) ?? null
      if (!targetEl) {
        updateCb(latestNote.id, clampToCurrentPage(latestNote.bbox, pw, ph))
        return
      }
      const targetPageNum = Number(targetEl.dataset.pageNum)
      if (!Number.isFinite(targetPageNum) || targetPageNum === latestNote.pageNum) {
        updateCb(latestNote.id, clampToCurrentPage(latestNote.bbox, pw, ph))
        return
      }
      const rect = targetEl.getBoundingClientRect()
      const width = latestNote.bbox.x1 - latestNote.bbox.x0
      const height = latestNote.bbox.y1 - latestNote.bbox.y0
      let x0 = (ev.clientX - rect.left) / s - width / 2
      let y0 = (ev.clientY - rect.top) / s - height / 2
      const targetW = rect.width / s
      const targetH = rect.height / s
      x0 = Math.max(0, Math.min(x0, Math.max(0, targetW - width)))
      y0 = Math.max(0, Math.min(y0, Math.max(0, targetH - height)))
      moveCb(latestNote.id, targetPageNum, {
        x0,
        y0,
        x1: x0 + width,
        y1: y0 + height,
      })
    }
    const onBlur = () => onUp()
    window.addEventListener('mousemove', onMove)
    window.addEventListener('mouseup', onUp)
    window.addEventListener('blur', onBlur)
    cleanupDragRef.current = () => {
      window.removeEventListener('mousemove', onMove)
      window.removeEventListener('mouseup', onUp)
      window.removeEventListener('blur', onBlur)
    }
  }

  // Match the exporter's visual: font size is in PDF points, and the PDF is
  // rendered at SCALE pixels-per-point, so the on-screen size has to account
  // for SCALE and the user's zoom factor to line up with what pdf-lib draws.
  const fontSizePt = note.fontSize ?? DEFAULT_CALLOUT_FONT_SIZE
  const fontSizePx = fontSizePt * SCALE * scale
  const alphaHex = Math.round(Math.max(0, Math.min(1, opacity)) * 255)
    .toString(16)
    .padStart(2, '0')
    .toUpperCase()

  return (
    <div
      data-note-id={note.id}
      title={note.text || '(callout)'}
      style={{
        position: 'absolute',
        left: note.bbox.x0 * scale,
        top: note.bbox.y0 * scale,
        width: (note.bbox.x1 - note.bbox.x0) * scale,
        height: (note.bbox.y1 - note.bbox.y0) * scale,
        background: `${note.color}${alphaHex}`,
        border: `1px solid ${note.color}`,
        borderRadius: 4,
        padding: 4 * scale,
        fontSize: fontSizePx,
        fontFamily: 'Helvetica, Arial, sans-serif',
        fontWeight: note.bold ? 700 : 400,
        lineHeight: 1.2,
        color: note.textColor ?? '#13151f',
        overflow: 'hidden',
        whiteSpace: 'pre-wrap',
        wordBreak: 'break-word',
        outline: selected ? `2px solid ${SELECTED_OUTLINE}` : undefined,
        pointerEvents: interactive ? 'auto' : 'none',
        cursor: interactive ? 'move' : 'default',
        userSelect: 'none',
      }}
      onMouseDown={e => {
        if (!interactive) return
        startGesture(e, 'move')
      }}
    >
      {note.text || ''}
      {selected && interactive &&
        HANDLES.map(h => (
          <div
            key={h}
            className={`${styles['resize-handle']} ${styles[`rh-${h}`]}`}
            onMouseDown={e => startGesture(e, 'resize', h)}
          />
        ))}
    </div>
  )
}
