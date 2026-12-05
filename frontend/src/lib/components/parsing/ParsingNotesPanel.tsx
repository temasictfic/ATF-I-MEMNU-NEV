import { useEffect, useRef } from "react";
import type React from "react";
import { useTranslation } from "react-i18next";
import type { PDFDocumentProxy } from "pdfjs-dist/types/src/display/api";
import type { AppSettings } from "../../api/types";
import {
  type Note,
  type NoteKind,
  beginNoteEdit,
  setActiveKind,
  setCalloutBold,
  setCalloutFontSize,
  setCalloutOpacity,
  setCalloutTextColor,
  updateNote,
  DEFAULT_CALLOUT_FONT_SIZE,
  CALLOUT_FONT_SIZE_MIN,
  CALLOUT_FONT_SIZE_MAX,
} from "../../stores/notes-store";
import { HIGHLIGHT_PALETTE_HEX } from "../../constants/colors";
import styles from "./ParsingPage.module.css";

interface ParsingNotesPanelProps {
  selectedPdfId: string | null;
  pdfDoc: PDFDocumentProxy | null;
  sourcesCount: number;
  notesCount: number;
  activeNoteKind: NoteKind;
  selectedNote: Note | null;
  displayNoteColor: string;
  displayCalloutOpacity: number;
  displayCalloutTextColor: string;
  displayCalloutFontSize: number;
  displayCalloutBold: boolean;
  autoCalloutTextFabricated: string;
  autoCalloutTextCitation: string;
  exportingPdf: boolean;
  exportSuccess: boolean;
  noteEditorRef: React.RefObject<HTMLTextAreaElement | null>;
  onApplyColorChoice: (hex: string, skipHistory?: boolean) => void;
  onUpdateSetting: <K extends keyof AppSettings>(key: K, value: AppSettings[K]) => void;
  onRunAutoAnnotate: (decisionTag: "fabricated" | "citation", calloutText: string) => void;
  onUpdateSelectedNoteText: (text: string) => void;
  onDeleteSelectedNote: () => void;
  onExportAnnotatedPdf: () => void;
}

export function ParsingNotesPanel({
  selectedPdfId,
  pdfDoc,
  sourcesCount,
  notesCount,
  activeNoteKind,
  selectedNote,
  displayNoteColor,
  displayCalloutOpacity,
  displayCalloutTextColor,
  displayCalloutFontSize,
  displayCalloutBold,
  autoCalloutTextFabricated,
  autoCalloutTextCitation,
  exportingPdf,
  exportSuccess,
  noteEditorRef,
  onApplyColorChoice,
  onUpdateSetting,
  onRunAutoAnnotate,
  onUpdateSelectedNoteText,
  onDeleteSelectedNote,
  onExportAnnotatedPdf,
}: ParsingNotesPanelProps) {
  const { t } = useTranslation();
  const noteColorSnapshottedRef = useRef(false);
  const opacitySnapshottedRef = useRef(false);
  const textColorSnapshottedRef = useRef(false);
  const fontSizeSnapshottedRef = useRef(false);
  const textSnapshottedRef = useRef(false);

  useEffect(() => {
    noteColorSnapshottedRef.current = false;
    opacitySnapshottedRef.current = false;
    textColorSnapshottedRef.current = false;
    fontSizeSnapshottedRef.current = false;
    textSnapshottedRef.current = false;
  }, [selectedNote?.id, selectedPdfId]);

  return (
    <>
      <div className={styles["panel-header"]}>
        <div className={styles["source-detail-heading"]}>
          <div className={styles["panel-tabs"]}>
            <button
              type="button"
              className={`${styles["panel-tab"]}`}
              onClick={() => setActiveKind(null)}
              title={t("parsing.showSourceDetail")}
            >
              {t("parsing.sourceDetail")}
            </button>
            <span className={styles["panel-tab-sep"]}>|</span>
            <button
              type="button"
              className={`${styles["panel-tab"]} ${styles["panel-tab-active"]}`}
              onClick={() => setActiveKind("highlight")}
              title={t("parsing.showNotes")}
            >
              {t("parsing.notesTab")}
              {notesCount > 0 ? ` (${notesCount})` : ""}
            </button>
          </div>
        </div>
      </div>

      <div
        className={styles["actions-content"]}
        style={{ display: "flex", flexDirection: "column", gap: 12, padding: 16 }}
      >
        {/* Tool toggles */}
        <div style={{ display: "flex", gap: 6 }}>
          <button
            className={`${styles["zoom-btn"]} ${styles["zoom-text"]}`}
            onClick={() => setActiveKind("highlight")}
            style={{
              flex: 1,
              background:
                activeNoteKind === "highlight" ? displayNoteColor : undefined,
            }}
            title={t("parsing.highlightTool")}
          >
            {t("parsing.highlight")}
          </button>
          <button
            className={`${styles["zoom-btn"]} ${styles["zoom-text"]}`}
            onClick={() => setActiveKind("callout")}
            style={{
              flex: 1,
              background:
                activeNoteKind === "callout" ? displayNoteColor : undefined,
            }}
            title={t("parsing.calloutTool")}
          >
            {t("parsing.callout")}
          </button>
        </div>

        {/* Color picker + preset swatches */}
        <div
          style={{
            display: "flex",
            gap: 6,
            alignItems: "center",
            flexWrap: "wrap",
          }}
        >
          <input
            type="color"
            value={displayNoteColor}
            onPointerDown={() => {
              noteColorSnapshottedRef.current = false;
            }}
            onFocus={() => {
              noteColorSnapshottedRef.current = false;
            }}
            onBlur={() => {
              noteColorSnapshottedRef.current = false;
            }}
            onChange={(e) => {
              const skipHistory = noteColorSnapshottedRef.current;
              noteColorSnapshottedRef.current = true;
              onApplyColorChoice(e.target.value, skipHistory);
            }}
            title={t("parsing.noteColor")}
            style={{
              width: 24,
              height: 20,
              border: "1px solid #d4d4d8",
              background: "transparent",
              padding: 0,
              boxSizing: "border-box",
            }}
          />
          {HIGHLIGHT_PALETTE_HEX.map((swatch) => (
            <button
              key={swatch}
              onClick={() => onApplyColorChoice(swatch)}
              title={swatch}
              style={{
                width: 20,
                height: 20,
                borderRadius: 3,
                border:
                  displayNoteColor.toLowerCase() === swatch
                    ? "2px solid #111"
                    : "1px solid #d4d4d8",
                background: swatch,
                cursor: "pointer",
                boxSizing: "border-box",
              }}
            />
          ))}
        </div>

        {/* Callout background opacity */}
        {activeNoteKind === "callout" && (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              fontSize: 11,
              color: "#52525b",
            }}
            title={t("parsing.calloutOpacity")}
          >
            <input
              type="range"
              min={0}
              max={100}
              value={Math.round(displayCalloutOpacity * 100)}
              onPointerDown={() => {
                opacitySnapshottedRef.current = false;
              }}
              onFocus={() => {
                opacitySnapshottedRef.current = false;
              }}
              onPointerUp={() => {
                opacitySnapshottedRef.current = false;
              }}
              onBlur={() => {
                opacitySnapshottedRef.current = false;
              }}
              onChange={(e) => {
                const next = Number(e.target.value) / 100;
                setCalloutOpacity(next);
                if (
                  selectedPdfId &&
                  selectedNote &&
                  selectedNote.kind === "callout"
                ) {
                  if (!opacitySnapshottedRef.current) {
                    beginNoteEdit(selectedPdfId);
                    opacitySnapshottedRef.current = true;
                  }
                  updateNote(selectedPdfId, selectedNote.id, {
                    opacity: next,
                  });
                }
              }}
              aria-label={t("parsing.calloutOpacityAria")}
              style={{
                flex: 1,
                accentColor: displayNoteColor,
              }}
            />
            <span
              style={{
                minWidth: 32,
                textAlign: "left",
                fontVariantNumeric: "tabular-nums",
                marginRight: "auto",
              }}
            >
              {Math.round(displayCalloutOpacity * 100)}%
            </span>
          </div>
        )}

        {/* Callout typography controls */}
        {activeNoteKind === "callout" && (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              fontSize: 11,
              color: "#52525b",
            }}
          >
            <label
              style={{ display: "flex", alignItems: "center", gap: 4 }}
              title={t("parsing.calloutTextColor")}
            >
              <span>{t("parsing.text")}</span>
              <input
                type="color"
                value={displayCalloutTextColor}
                onPointerDown={() => {
                  textColorSnapshottedRef.current = false;
                }}
                onFocus={() => {
                  textColorSnapshottedRef.current = false;
                }}
                onBlur={() => {
                  textColorSnapshottedRef.current = false;
                }}
                onChange={(e) => {
                  const next = e.target.value;
                  setCalloutTextColor(next);
                  if (
                    selectedPdfId &&
                    selectedNote &&
                    selectedNote.kind === "callout"
                  ) {
                    if (!textColorSnapshottedRef.current) {
                      beginNoteEdit(selectedPdfId);
                      textColorSnapshottedRef.current = true;
                    }
                    updateNote(selectedPdfId, selectedNote.id, {
                      textColor: next,
                    });
                  }
                }}
                style={{
                  width: 28,
                  height: 22,
                  border: "1px solid #d4d4d8",
                  background: "transparent",
                  padding: 0,
                  boxSizing: "border-box",
                }}
              />
            </label>
            <label
              style={{ display: "flex", alignItems: "center", gap: 4 }}
              title={t("parsing.calloutFontSize")}
            >
              <span>{t("parsing.size")}</span>
              <input
                type="number"
                min={CALLOUT_FONT_SIZE_MIN}
                max={CALLOUT_FONT_SIZE_MAX}
                value={displayCalloutFontSize}
                onFocus={() => {
                  fontSizeSnapshottedRef.current = false;
                }}
                onBlur={() => {
                  fontSizeSnapshottedRef.current = false;
                }}
                onChange={(e) => {
                  const next = Math.max(
                    CALLOUT_FONT_SIZE_MIN,
                    Math.min(
                      CALLOUT_FONT_SIZE_MAX,
                      Number(e.target.value) || DEFAULT_CALLOUT_FONT_SIZE,
                    ),
                  );
                  setCalloutFontSize(next);
                  if (
                    selectedPdfId &&
                    selectedNote &&
                    selectedNote.kind === "callout"
                  ) {
                    if (!fontSizeSnapshottedRef.current) {
                      beginNoteEdit(selectedPdfId);
                      fontSizeSnapshottedRef.current = true;
                    }
                    updateNote(selectedPdfId, selectedNote.id, {
                      fontSize: next,
                    });
                  }
                }}
                style={{
                  width: 44,
                  height: 22,
                  padding: "2px 4px",
                  border: "1px solid #d4d4d8",
                  borderRadius: 4,
                  fontSize: 12,
                  boxSizing: "border-box",
                }}
              />
            </label>
            <button
              type="button"
              onClick={() => {
                const next = !displayCalloutBold;
                setCalloutBold(next);
                if (
                  selectedPdfId &&
                  selectedNote &&
                  selectedNote.kind === "callout"
                ) {
                  beginNoteEdit(selectedPdfId);
                  updateNote(selectedPdfId, selectedNote.id, {
                    bold: next,
                  });
                }
              }}
              title={t("parsing.toggleBold")}
              style={{
                height: 22,
                padding: "0 10px",
                border: "1px solid #d4d4d8",
                borderRadius: 4,
                background: displayCalloutBold ? "#1f2937" : "#fff",
                color: displayCalloutBold ? "#fff" : "#111",
                fontWeight: 700,
                cursor: "pointer",
                boxSizing: "border-box",
                lineHeight: 1,
              }}
            >
              B
            </button>
          </div>
        )}

        {/* Per-decision-tag auto-annotate blocks */}
        <div
          style={{
            display: "flex",
            flexDirection: "column",
            gap: 6,
            padding: 8,
            border: "1px solid #e4e4e7",
            borderRadius: 4,
          }}
        >
          <span style={{ fontSize: 11, color: "#71717a" }}>
            {t("parsing.autoAnnotateFabricatedLabel")}
          </span>
          <textarea
            value={autoCalloutTextFabricated}
            onChange={(e) =>
              onUpdateSetting("auto_callout_text_fabricated", e.target.value)
            }
            rows={2}
            style={{
              padding: "4px 8px",
              border: "1px solid #d4d4d8",
              borderRadius: 4,
              fontSize: 12,
              resize: "vertical",
              fontFamily: "inherit",
              whiteSpace: "pre-wrap",
            }}
          />
          <button
            className={`${styles["zoom-btn"]} ${styles["zoom-text"]}`}
            onClick={() =>
              onRunAutoAnnotate("fabricated", autoCalloutTextFabricated)
            }
            disabled={!selectedPdfId || sourcesCount === 0}
            title={t("parsing.autoAnnotateFabricatedTitle")}
          >
            {t("parsing.autoAnnotateFabricated")}
          </button>
        </div>
        <div
          style={{
            display: "flex",
            flexDirection: "column",
            gap: 6,
            padding: 8,
            border: "1px solid #e4e4e7",
            borderRadius: 4,
          }}
        >
          <span style={{ fontSize: 11, color: "#71717a" }}>
            {t("parsing.autoAnnotateCitationLabel")}
          </span>
          <textarea
            value={autoCalloutTextCitation}
            onChange={(e) =>
              onUpdateSetting("auto_callout_text_citation", e.target.value)
            }
            rows={2}
            style={{
              padding: "4px 8px",
              border: "1px solid #d4d4d8",
              borderRadius: 4,
              fontSize: 12,
              resize: "vertical",
              fontFamily: "inherit",
              whiteSpace: "pre-wrap",
            }}
          />
          <button
            className={`${styles["zoom-btn"]} ${styles["zoom-text"]}`}
            onClick={() =>
              onRunAutoAnnotate("citation", autoCalloutTextCitation)
            }
            disabled={!selectedPdfId || sourcesCount === 0}
            title={t("parsing.autoAnnotateCitationTitle")}
          >
            {t("parsing.autoAnnotateCitation")}
          </button>
        </div>

        {/* Selected-note inline editor */}
        {selectedNote ? (
          <div
            style={{
              display: "flex",
              flexDirection: "column",
              gap: 6,
              padding: 8,
              border: "1px solid #e4e4e7",
              borderRadius: 4,
            }}
          >
            <span style={{ fontSize: 11, color: "#71717a" }}>
              {selectedNote.kind === "callout"
                ? t("parsing.calloutLabel")
                : t("parsing.highlightLabel")}{" "}
              · {t("parsing.page")} {selectedNote.pageNum + 1}
            </span>
            {selectedNote.kind === "callout" && (
              <textarea
                value={selectedNote.text}
                onFocus={() => {
                  textSnapshottedRef.current = false;
                }}
                onBlur={() => {
                  textSnapshottedRef.current = false;
                }}
                onChange={(e) => {
                  if (selectedPdfId && !textSnapshottedRef.current) {
                    beginNoteEdit(selectedPdfId);
                    textSnapshottedRef.current = true;
                  }
                  onUpdateSelectedNoteText(e.target.value);
                }}
                placeholder={t("parsing.calloutTextPlaceholder")}
                ref={noteEditorRef}
                rows={4}
                style={{
                  padding: "4px 8px",
                  border: "1px solid #d4d4d8",
                  borderRadius: 4,
                  fontSize: 12,
                  resize: "vertical",
                  fontFamily: "inherit",
                  whiteSpace: "pre-wrap",
                }}
              />
            )}
            <button
              className={`${styles["zoom-btn"]} ${styles["zoom-text"]}`}
              onClick={onDeleteSelectedNote}
            >
              {t("parsing.deleteNote")}
            </button>
          </div>
        ) : (
          <span style={{ color: "#a8a29e", fontSize: 12 }}>
            {activeNoteKind === "highlight"
              ? t("parsing.dragToHighlight")
              : t("parsing.dragToCallout")}
          </span>
        )}

        {/* Export */}
        <button
          className={`${styles["zoom-btn"]} ${styles["zoom-text"]} ${exportSuccess ? styles["export-success"] : ""}`}
          onClick={onExportAnnotatedPdf}
          disabled={exportingPdf || notesCount === 0 || !pdfDoc}
          title={t("parsing.exportTitle")}
          style={{ marginTop: "auto" }}
        >
          {exportingPdf
            ? t("parsing.exporting")
            : exportSuccess
              ? t("parsing.exported")
              : t("parsing.export")}
        </button>
      </div>
    </>
  );
}
