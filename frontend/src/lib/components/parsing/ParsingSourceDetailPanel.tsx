import { useTranslation } from "react-i18next";
import type { PDFDocumentProxy } from "pdfjs-dist/types/src/display/api";
import type { ParsedSource, SourceRectangle } from "../../api/types";
import { hostAPI } from "../../host/bridge";
import { setActiveKind } from "../../stores/notes-store";
import styles from "./ParsingPage.module.css";

interface ParsingSourceDetailPanelProps {
  pdfDoc: PDFDocumentProxy | null;
  notesCount: number;
  selectedSource: SourceRectangle | null;
  selectedSourceStatus: string | null;
  parsedFields: ParsedSource | null;
  parsedFieldsLoading: boolean;
  rawTextExpanded: boolean;
  onToggleRawText: () => void;
  onRemoveSource: (sourceId: string) => void;
}

export function ParsingSourceDetailPanel({
  pdfDoc,
  notesCount,
  selectedSource,
  selectedSourceStatus,
  parsedFields,
  parsedFieldsLoading,
  rawTextExpanded,
  onToggleRawText,
  onRemoveSource,
}: ParsingSourceDetailPanelProps) {
  const { t } = useTranslation();

  return (
    <>
      <div className={styles["panel-header"]}>
        <div className={styles["source-detail-heading"]}>
          <div className={styles["panel-tabs"]}>
            <button
              type="button"
              className={`${styles["panel-tab"]} ${styles["panel-tab-active"]}`}
              onClick={() => setActiveKind(null)}
              title={t("parsing.showSourceDetail")}
            >
              {t("parsing.sourceDetail")}
            </button>
            <span className={styles["panel-tab-sep"]}>|</span>
            <button
              type="button"
              className={`${styles["panel-tab"]}`}
              onClick={() => setActiveKind("highlight")}
              title={t("parsing.showNotes")}
              disabled={!pdfDoc}
            >
              {t("parsing.notesTab")}
              {notesCount > 0 ? ` (${notesCount})` : ""}
            </button>
          </div>
        </div>
      </div>

      <div className={styles["actions-content"]}>
        {selectedSource ? (
          <div className={styles["source-detail"]}>
            <div className={styles["detail-meta-row"]}>
              <div className={styles["detail-meta-group"]}>
                <span className={styles["detail-label"]}>
                  {t("parsing.refHash")}
                </span>
                <span className={styles["detail-value"]}>
                  {selectedSource.ref_number != null
                    ? selectedSource.ref_number
                    : "-"}
                </span>
              </div>
              <div className={styles["detail-meta-group"]}>
                <span className={styles["detail-label"]}>
                  {t("parsing.page")}
                </span>
                <span className={styles["detail-value"]}>
                  {selectedSource.bbox.page + 1}
                </span>
              </div>
              <button
                className={styles["detail-remove-icon"]}
                onClick={() => onRemoveSource(selectedSource.id)}
                title={t("parsing.removeSource")}
                aria-label={t("parsing.removeSource")}
              >
                &#x2715;
              </button>
            </div>

            {parsedFieldsLoading && (
              <div className={styles["fields-loading"]}>
                {t("parsing.extractingFields")}
              </div>
            )}
            {parsedFields && !parsedFieldsLoading && (
              <div className={styles["parsed-fields"]}>
                {parsedFields.title && (
                  <div className={styles["field-row"]}>
                    <span className={styles["field-label"]}>
                      {t("parsing.fields.title")}
                    </span>
                    <span className={styles["field-value"]}>
                      {parsedFields.title}
                    </span>
                  </div>
                )}
                {parsedFields.authors.length > 0 && (
                  <div className={styles["field-row"]}>
                    <span className={styles["field-label"]}>
                      {t("parsing.fields.authors")}
                    </span>
                    <span className={styles["field-value"]}>
                      {parsedFields.authors.join(", ")}
                    </span>
                  </div>
                )}
                {parsedFields.year && (
                  <div className={styles["field-row"]}>
                    <span className={styles["field-label"]}>
                      {t("parsing.fields.year")}
                    </span>
                    <span className={styles["field-value"]}>
                      {parsedFields.year}
                    </span>
                  </div>
                )}
                {parsedFields.journal && (
                  <div className={styles["field-row"]}>
                    <span className={styles["field-label"]}>
                      {t("parsing.fields.journal")}
                    </span>
                    <span className={styles["field-value"]}>
                      {parsedFields.journal}
                    </span>
                  </div>
                )}
                {parsedFields.url && (
                  <div className={styles["field-row"]}>
                    <span className={styles["field-label"]}>
                      {t("parsing.fields.url")}
                    </span>
                    <a
                      className={styles["field-link"]}
                      href={parsedFields.url}
                      onClick={(e) => {
                        e.preventDefault();
                        hostAPI
                          .openExternal(parsedFields.url!)
                          .catch((err) =>
                            console.error("Failed to open URL:", err),
                          );
                      }}
                    >
                      {parsedFields.url.length > 50
                        ? parsedFields.url.slice(0, 50) + "..."
                        : parsedFields.url}
                    </a>
                  </div>
                )}
                <div className={styles["field-row"]}>
                  <span className={styles["field-label"]}>
                    {t("parsing.fields.method")}
                  </span>
                  <span className={styles["extraction-method-badge"]}>
                    {parsedFields.extraction_method.toUpperCase()}
                  </span>
                  <span className={styles["confidence-value"]}>
                    {Math.round(parsedFields.parse_confidence * 100)}%
                  </span>
                </div>
              </div>
            )}

            <div className={styles["raw-text-section"]}>
              <div className={styles["raw-text-header"]}>
                <button
                  className={styles["raw-text-toggle"]}
                  onClick={onToggleRawText}
                >
                  <span className={styles["raw-text-toggle-icon"]}>
                    {rawTextExpanded ? "\u25BC" : "\u25B6"}
                  </span>
                  {t("parsing.rawText")}
                </button>
                {selectedSourceStatus && (
                  <div className={styles["source-status-tags"]}>
                    <span
                      className={`${styles["source-status-tag"]} ${styles["source-status-tag-active"]}`}
                    >
                      {t(`parsing.sourceStatus.${selectedSourceStatus}`)}
                    </span>
                  </div>
                )}
              </div>
              {rawTextExpanded && (
                <div className={styles["detail-text-display"]}>
                  {selectedSource.text || t("parsing.noTextDetected")}
                </div>
              )}
            </div>
          </div>
        ) : (
          <div className={styles["actions-empty"]}>
            <p className={styles["actions-empty-text"]}>
              {t("parsing.selectSourceBox")}
            </p>
          </div>
        )}
      </div>
    </>
  );
}
