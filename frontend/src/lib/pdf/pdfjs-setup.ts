// Central pdfjs-dist configuration. Lazy-loaded on first PDF operation so
// cold startup does not parse pdf.mjs (~450 KB) or pdf_viewer.css (~169 KB)
// before the user opens a PDF. The worker URL is resolved via Vite's `?url`
// suffix, which copies the worker file into the renderer bundle.

// @ts-expect-error Vite ?worker&url import returns a string
import pdfWorkerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?worker&url'

type PdfjsModule = typeof import('pdfjs-dist')

let pdfjsPromise: Promise<PdfjsModule> | null = null

export function getPdfjs(): Promise<PdfjsModule> {
  if (!pdfjsPromise) {
    pdfjsPromise = Promise.all([
      import('pdfjs-dist'),
      // pdfjs-dist's text layer and annotation layer CSS — required for the
      // transparent selectable text overlay to position glyph spans correctly.
      import('pdfjs-dist/web/pdf_viewer.css'),
    ])
      .then(([mod]) => {
        mod.GlobalWorkerOptions.workerSrc = pdfWorkerUrl as string
        return mod
      })
      .catch((err) => {
        pdfjsPromise = null
        throw err
      })
  }
  return pdfjsPromise
}
