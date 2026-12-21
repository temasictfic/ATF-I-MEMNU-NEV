// Renders a single PDF page using pdfjs-dist — canvas underneath, transparent
// selectable text layer on top. The page is rendered at the PDF_DPI-matching
// `SCALE` factor so the canvas coordinate space matches the pixel coordinates
// stored in SourceRectangle bboxes. The user `zoom` factor is applied on top
// via CSS `transform: scale()` to keep the underlying canvas crisp.

import React, { useEffect, useRef } from 'react'
import type { PDFDocumentProxy, PDFPageProxy } from 'pdfjs-dist/types/src/display/api'
import { getPdfjs } from '../../pdf/pdfjs-setup'
import { SCALE } from '../../pdf/types'

interface Props {
  doc: PDFDocumentProxy
  pageNum: number // 1-indexed, matching pdfjs-dist's getPage
  zoom: number // user zoom factor, applied as CSS transform
}

export const PdfPageCanvas = React.memo(function PdfPageCanvas({ doc, pageNum, zoom }: Props) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const textLayerRef = useRef<HTMLDivElement | null>(null)
  const wrapperRef = useRef<HTMLDivElement | null>(null)
  const cleanupListenersRef = useRef<(() => void) | null>(null)
  const activeRenderPromiseRef = useRef<Promise<void> | null>(null)

  useEffect(() => {
    let cancelled = false
    let pageProxy: PDFPageProxy | null = null
    let renderTask: { cancel: () => void; promise: Promise<void> } | null = null
    let textLayer: { cancel: () => void } | null = null

    ;(async () => {
      const pdfjsLib = await getPdfjs()
      if (cancelled) return
      const prevRender = activeRenderPromiseRef.current
      if (prevRender) {
        await prevRender.catch(() => {})
        if (cancelled) return
      }

      pageProxy = await doc.getPage(pageNum)
      if (cancelled) {
        pageProxy?.cleanup()
        return
      }
      if (!pageProxy) return

      const viewport = pageProxy.getViewport({ scale: SCALE })

      const canvas = canvasRef.current
      const textContainer = textLayerRef.current
      const wrapper = wrapperRef.current
      if (!canvas || !textContainer || !wrapper) {
        pageProxy.cleanup()
        return
      }

      // Size the canvas backing store by devicePixelRatio (capped at 2x) while
      // keeping CSS dimensions at the natural viewport size so glyphs stay crisp
      // on HiDPI displays and user zoom continues to apply via CSS transform.
      const dpr = Math.min(window.devicePixelRatio || 1, 2)
      canvas.width = Math.floor(viewport.width * dpr)
      canvas.height = Math.floor(viewport.height * dpr)
      canvas.style.width = `${viewport.width}px`
      canvas.style.height = `${viewport.height}px`

      // pdfjs-dist's text layer CSS uses `calc(var(--total-scale-factor) * N)`
      // for both the container's width/height AND each span's font-size.
      // The derivation rule `.pdfViewer .page { --total-scale-factor: ... }`
      // is scoped to class names we don't use, so we set the variable
      // directly. Without this, span font sizes fall back to browser defaults,
      // individual glyphs end up mis-sized, and text selection skips letters
      // at the right end of lines.
      textContainer.style.setProperty('--scale-factor', String(viewport.scale))
      textContainer.style.setProperty('--total-scale-factor', String(viewport.scale))
      pdfjsLib.setLayerDimensions(textContainer, viewport)
      textContainer.replaceChildren()

      wrapper.style.width = `${viewport.width}px`
      wrapper.style.height = `${viewport.height}px`

      const ctx = canvas.getContext('2d')
      if (!ctx) {
        pageProxy.cleanup()
        return
      }

      renderTask = pageProxy.render({
        canvasContext: ctx,
        viewport,
        canvas,
        transform: dpr !== 1 ? [dpr, 0, 0, dpr, 0, 0] : undefined,
      }) as unknown as {
        cancel: () => void
        promise: Promise<void>
      }
      const thisRenderPromise = renderTask.promise
      activeRenderPromiseRef.current = thisRenderPromise
      try {
        await thisRenderPromise
      } catch (err) {
        if ((err as { name?: string }).name === 'RenderingCancelledException') return
        throw err
      } finally {
        if (activeRenderPromiseRef.current === thisRenderPromise) {
          activeRenderPromiseRef.current = null
        }
      }
      if (cancelled) return

      const textContentSource = pageProxy.streamTextContent
        ? pageProxy.streamTextContent()
        : await pageProxy.getTextContent()
      if (cancelled) return
      const tl = new pdfjsLib.TextLayer({
        textContentSource: textContentSource as never,
        container: textContainer,
        viewport,
      })
      textLayer = tl
      try {
        await tl.render()
      } catch {
        // text layer rendering can race with unmounts — ignore.
      }
      if (cancelled) return

      // endOfContent boundary sentinel: pdfjs-dist's text-layer CSS clamps
      // selection to the text area via a `.endOfContent` div that has
      // `user-select: none` and, when the container has `.selecting`, expands
      // to cover the whole layer. The viewer's TextLayerBuilder wires this
      // up; the low-level TextLayer class we use does not. Replicate the
      // minimum: append the div + toggle `.selecting` on pointerdown/pointerup
      // so dragging past the end of a line doesn't select the whole page.
      const endOfContent = document.createElement('div')
      endOfContent.className = 'endOfContent'
      textContainer.append(endOfContent)

      const onTextLayerDown = (e: MouseEvent) => {
        if (e.button !== 0) return
        textContainer.classList.add('selecting')
      }
      textContainer.addEventListener('mousedown', onTextLayerDown)
      const onDocPointerUp = () => {
        textContainer.classList.remove('selecting')
      }
      document.addEventListener('pointerup', onDocPointerUp)
      document.addEventListener('pointercancel', onDocPointerUp)

      cleanupListenersRef.current?.()
      cleanupListenersRef.current = () => {
        textContainer.classList.remove('selecting')
        textContainer.removeEventListener('mousedown', onTextLayerDown)
        document.removeEventListener('pointerup', onDocPointerUp)
        document.removeEventListener('pointercancel', onDocPointerUp)
      }
    })().catch((err: unknown) => {
      if (!cancelled) console.error('[PdfPageCanvas] render failed', err)
    })

    return () => {
      cancelled = true
      try {
        renderTask?.cancel()
      } catch {
        // ignore
      }
      try {
        textLayer?.cancel()
      } catch {
        // ignore
      }
      cleanupListenersRef.current?.()
      cleanupListenersRef.current = null
      pageProxy?.cleanup()
      const canvas = canvasRef.current
      if (canvas) {
        canvas.width = 0
        canvas.height = 0
      }
    }
  }, [doc, pageNum])

  return (
    <div
      ref={wrapperRef}
      className="pdf-page-wrapper"
      style={{
        position: 'relative',
        transform: `scale(${zoom})`,
        transformOrigin: 'top left',
      }}
    >
      <canvas ref={canvasRef} style={{ display: 'block' }} />
      {/*
        .textLayer class pulls in pdfjs-dist's shipped rules (imported in
        main.tsx) that set child spans to `color: transparent`, `position:
        absolute`, `white-space: pre`, etc. Do NOT set opacity here — that
        would make the spans visible as ghost text over the canvas.
      */}
      <div
        ref={textLayerRef}
        className="textLayer"
        style={{ position: 'absolute', inset: 0, overflow: 'hidden' }}
      />
    </div>
  )
})
