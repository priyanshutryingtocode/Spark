import { useEffect, useRef } from "react";
import type { CreatorSnapshot, CorpusKind, DatasetMode, MatchFeedbackReason, MatchRating, ProspectSnapshot, RankedEntry, RunCandidateAction } from "../types";
import { MatchDetailsPanel } from "./MatchDetailsPanel";

export function MatchDetailsDialog({
  kind,
  dataset = "synthetic",
  candidate,
  entry,
  saved,
  saving,
  saveError,
  onSave,
  controlAction,
  controlSaving,
  controlError,
  onControl,
  feedbackRating,
  feedbackReason,
  feedbackSaving,
  feedbackLoading,
  feedbackError,
  onFeedback,
  onClose,
}: {
  kind: CorpusKind;
  dataset?: DatasetMode;
  candidate: CreatorSnapshot | ProspectSnapshot;
  entry: RankedEntry;
  saved?: boolean;
  saving?: boolean;
  saveError?: string | null;
  onSave?: () => void;
  controlAction?: RunCandidateAction | null;
  controlSaving?: boolean;
  controlError?: string | null;
  onControl?: (action: RunCandidateAction | "none") => void;
  feedbackRating?: MatchRating | null;
  feedbackReason?: string;
  feedbackSaving?: boolean;
  feedbackLoading?: boolean;
  feedbackError?: string | null;
  onFeedback?: (rating: MatchRating, reason?: MatchFeedbackReason) => void;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const cleanupCloseRef = useRef(false);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    dialog.showModal();
    return () => {
      if (dialog.open) {
        cleanupCloseRef.current = true;
        dialog.close();
      }
    };
  }, []);

  function handleClose() {
    if (cleanupCloseRef.current) {
      cleanupCloseRef.current = false;
      return;
    }
    onClose();
  }

  return (
    <dialog
      ref={dialogRef}
      className="match-profile-dialog"
      aria-labelledby="match-details-title"
      onClose={handleClose}
      onClick={(event) => {
        if (event.target === event.currentTarget) dialogRef.current?.close();
      }}
    >
      <div className="match-profile-dialog-header">
        <span className="eyebrow">Profile details</span>
        <button className="btn btn-ghost" type="button" onClick={() => dialogRef.current?.close()}>
          Close
        </button>
      </div>
      <MatchDetailsPanel
        kind={kind}
        dataset={dataset}
        candidate={candidate}
        entry={entry}
        saved={saved ?? false}
        saving={saving ?? false}
        saveError={saveError}
        onSave={onSave}
        controlAction={controlAction}
        controlSaving={controlSaving}
        controlError={controlError}
        onControl={onControl}
        feedbackRating={feedbackRating ?? null}
        feedbackReason={feedbackReason ?? ""}
        feedbackSaving={feedbackSaving ?? false}
        feedbackLoading={feedbackLoading ?? false}
        feedbackError={feedbackError}
        onFeedback={onFeedback}
      />
    </dialog>
  );
}
