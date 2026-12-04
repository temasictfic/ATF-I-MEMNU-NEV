import type React from "react";
import { useTranslation } from "react-i18next";
import type { PdfDocument } from "../../api/types";
import type { SessionPdfEntry } from "../../stores/session-pdfs-store";
import { parseStatusColor, parseStatusIcon } from "../../utils/status-helpers";
import styles from "./ParsingPage.module.css";

type SortKey = "name" | "status" | "count" | "numbered";

interface ParsingPdfSidebarProps {
  allPdfs: PdfDocument[];
  sortedPdfs: PdfDocument[];
  selectedPdfId: string | null;
  loading: boolean;
  isDragOver: boolean;
  sortKey: SortKey;
  sortAsc: boolean;
  lastSessionPdfs: SessionPdfEntry[];
  onDragEnter: (e: React.DragEvent) => void;
  onDragOver: (e: React.DragEvent) => void;
  onDragLeave: (e: React.DragEvent) => void;
  onDrop: (e: React.DragEvent) => void;
  onImport: () => void;
  onToggleAllApproval: () => Promise<void>;
  onToggleSort: (key: SortKey) => void;
  onImportPdfPaths: (paths: string[]) => Promise<void>;
  onRemoveFromLastSession: (path: string) => void;
  onSelectPdf: (id: string) => void;
  onToggleApproval: (id: string) => void;
  onRemovePdf: (id: string) => void;
}

export function ParsingPdfSidebar({
  allPdfs,
  sortedPdfs,
  selectedPdfId,
  loading,
  isDragOver,
  sortKey,
  sortAsc,
  lastSessionPdfs,
  onDragEnter,
  onDragOver,
  onDragLeave,
  onDrop,
  onImport,
  onToggleAllApproval,
  onToggleSort,
  onImportPdfPaths,
  onRemoveFromLastSession,
  onSelectPdf,
  onToggleApproval,
  onRemovePdf,
}: ParsingPdfSidebarProps) {
  const { t } = useTranslation();

  return (
    <aside
      className={`${styles["pdf-list-panel"]} ${isDragOver ? styles["pdf-list-panel-drag-over"] : ""}`}
      onDragEnter={onDragEnter}
      onDragOver={onDragOver}
      onDragLeave={onDragLeave}
      onDrop={onDrop}
    >
      <div className={styles["panel-header"]}>
        <h2 className={styles["panel-title"]}>{t("parsing.documents")}</h2>
        <button
          className={styles["import-btn"]}
          onClick={onImport}
          disabled={loading}
          title={t("parsing.import")}
          aria-label={t("parsing.import")}
        >
          {loading ? <span>&#x25CC;</span> : <span>+</span>}
        </button>
        {allPdfs.length > 0 && (() => {
          const eligible = allPdfs.filter(
            (p) => p.status !== "pending" && p.status !== "parsing",
          );
          const approvedCount = allPdfs.filter(
            (p) => p.status === "approved",
          ).length;
          const allEligibleApproved =
            eligible.length > 0 &&
            eligible.every((p) => p.status === "approved");
          return (
            <button
              type="button"
              className={styles["approve-all-btn"]}
              disabled={eligible.length === 0}
              onClick={() => {
                if (eligible.length === 0) return;
                void onToggleAllApproval();
              }}
              title={
                eligible.length === 0
                  ? t("parsing.noPdfsReadyToApprove")
                  : allEligibleApproved
                    ? t("parsing.unapproveAll")
                    : t("parsing.approveAll")
              }
            >
              {approvedCount} / {allPdfs.length}
            </button>
          );
        })()}
      </div>

      {allPdfs.length > 0 && (
        <div className={styles["sort-bar"]}>
          <button
            className={`${styles["sort-btn"]} ${styles["sort-btn-status"]} ${sortKey === "status" ? styles["sort-active"] : ""}`}
            onClick={() => onToggleSort("status")}
            title={t("parsing.sort.byStatus")}
          >
            &#x25CF;
            {sortKey === "status" && (
              <span className={styles["sort-arrow"]}>
                {sortAsc ? "\u2191" : "\u2193"}
              </span>
            )}
          </button>
          <button
            className={`${styles["sort-btn"]} ${styles["sort-btn-grow"]} ${sortKey === "name" ? styles["sort-active"] : ""}`}
            onClick={() => onToggleSort("name")}
            title={t("parsing.sort.byName")}
          >
            {t("parsing.sort.name")}
            {sortKey === "name" && (
              <span className={styles["sort-arrow"]}>
                {sortAsc ? "\u2191" : "\u2193"}
              </span>
            )}
          </button>
          <button
            className={`${styles["sort-btn"]} ${styles["sort-btn-numbered"]} ${sortKey === "numbered" ? styles["sort-active"] : ""}`}
            onClick={() => onToggleSort("numbered")}
            title={t("parsing.sort.byNumbered")}
          >
            N
            {sortKey === "numbered" && (
              <span className={styles["sort-arrow"]}>
                {sortAsc ? "\u2191" : "\u2193"}
              </span>
            )}
          </button>
          <button
            className={`${styles["sort-btn"]} ${styles["sort-btn-count"]} ${sortKey === "count" ? styles["sort-active"] : ""}`}
            onClick={() => onToggleSort("count")}
            title={t("parsing.sort.byCount")}
          >
            #
            {sortKey === "count" && (
              <span className={styles["sort-arrow"]}>
                {sortAsc ? "\u2191" : "\u2193"}
              </span>
            )}
          </button>
        </div>
      )}

      <div className={styles["pdf-list"]}>
        {allPdfs.length === 0 ? (
          <div className={styles["empty-state"]}>
            <div className={styles["empty-icon"]}>&#x1F4C4;</div>
            <p>{t("parsing.noPdfsImported")}</p>
            <p className={styles["empty-sub"]}>{t("parsing.emptyStateSub")}</p>
            {lastSessionPdfs.length > 0 && (
              <div className={styles["last-session-section"]}>
                <div className={styles["last-session-header"]}>
                  <span>{t("parsing.lastSessionHeader")}</span>
                  {lastSessionPdfs.length >= 2 && (
                    <button
                      type="button"
                      className={styles["last-session-import-all"]}
                      onClick={() => {
                        void onImportPdfPaths(
                          lastSessionPdfs.map((e) => e.path),
                        );
                      }}
                      disabled={loading}
                    >
                      {t("parsing.importAll")}
                    </button>
                  )}
                </div>
                {lastSessionPdfs.map((entry) => (
                  <div
                    key={entry.path}
                    className={styles["last-session-item"]}
                  >
                    <button
                      type="button"
                      className={styles["last-session-item-btn"]}
                      onClick={() => {
                        void onImportPdfPaths([entry.path]);
                      }}
                      disabled={loading}
                      title={entry.path}
                    >
                      <span className={styles["last-session-item-icon"]}>
                        &#x1F4C4;
                      </span>
                      <span className={styles["last-session-item-name"]}>
                        {entry.name}
                      </span>
                    </button>
                    <button
                      type="button"
                      className={styles["last-session-remove"]}
                      onClick={(e) => {
                        e.stopPropagation();
                        onRemoveFromLastSession(entry.path);
                      }}
                      title={t("parsing.removeFromRecent")}
                      aria-label={t("parsing.removeFromRecent")}
                    >
                      &#x2715;
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        ) : (
          sortedPdfs.map((pdf) => (
            <div key={pdf.id} className={styles["pdf-row"]}>
              <button
                className={`${styles["pdf-item"]} ${selectedPdfId === pdf.id ? styles["pdf-selected"] : ""}`}
                onClick={() => onSelectPdf(pdf.id)}
                onContextMenu={(e) => {
                  e.preventDefault();
                  onToggleApproval(pdf.id);
                }}
              >
                <span
                  className={`${styles["pdf-status"]} ${styles["pdf-status-removable"]}`}
                  title={t("parsing.removeFromList")}
                  onClick={(e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    onRemovePdf(pdf.id);
                  }}
                >
                  <span
                    className={styles["pdf-status-default"]}
                    style={{ color: parseStatusColor(pdf.status) }}
                  >
                    {parseStatusIcon(pdf.status)}
                  </span>
                  <span className={styles["pdf-status-remove"]}>&times;</span>
                </span>
                <span
                  className={`${styles["pdf-name"]} ${pdf.numbered ? styles["pdf-name-numbered"] : ""}`}
                  title={pdf.name}
                >
                  {pdf.name}
                </span>
                <span className={styles["pdf-count"]}>{pdf.source_count}</span>
              </button>
            </div>
          ))
        )}
      </div>
      {isDragOver && (
        <div className={styles["drop-overlay"]}>
          <div className={styles["drop-overlay-icon"]}>&#x1F4E5;</div>
          <div className={styles["drop-overlay-text"]}>
            {t("parsing.dropHint")}
          </div>
        </div>
      )}
    </aside>
  );
}
