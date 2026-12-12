import { useEffect, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";

import { api, ApiError } from "../api/client";
import { CandidateAvatar } from "../components/resultShared";
import { EmptyState } from "../components/EmptyState";
import { ErrorNote, NOTE_TITLES } from "../components/SystemNote";
import { Icon } from "../components/Icon";
import { MatchDetailsPanel } from "../components/MatchDetailsPanel";
import { PageIntro } from "../components/PageIntro";
import { Skeleton } from "../components/Skeleton";
import { useResource } from "../hooks/useResource";
import { PANELS, panelPath, useCorpus } from "../panels";
import { formatDay } from "../format";
import type {
  CorpusKind,
  CreatorSnapshot,
  ProspectSnapshot,
  SavedMatch,
  SavedMatchListResponse,
  SavedMatchStatus,
  SavedList,
  SavedListDetail,
  SavedListListResponse,
  SavedListStatus,
} from "../types";

const savedStatusLabels: Record<SavedMatchStatus, string> = {
  to_review: "To review",
  contacted: "Contacted",
  in_conversation: "In conversation",
  partnered: "Partnered",
  passed: "Passed",
};

const listStatusLabels: Record<SavedListStatus, string> = {
  shortlisted: "Shortlisted",
  contacted: "Contacted",
  replied: "Replied",
  passed: "Passed",
};

export function SavedMatchesPage() {
  const kind = useCorpus();
  const panel = PANELS[kind];
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [loadedKind, setLoadedKind] = useState<CorpusKind | null>(null);
  const [selectedListId, setSelectedListId] = useState<string | null>(null);
  const [listName, setListName] = useState("");
  const [addListId, setAddListId] = useState("");
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [updatingId, setUpdatingId] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [workflowError, setWorkflowError] = useState<string | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  const [noteDrafts, setNoteDrafts] = useState<Record<string, string>>({});
  const saved = useResource<SavedMatchListResponse>(
    (signal) => api.listSavedMatches(kind, { signal }),
    [kind],
    { fallbackError: "Could not load your saved matches.", onLoad: () => setLoadedKind(kind) },
  );
  const lists = useResource<SavedListListResponse>(
    (signal) => api.listSavedLists(kind, { signal }),
    [kind],
    { fallbackError: "Could not load your lists." },
  );
  const detail = useResource<SavedListDetail>(
    (signal) => api.getSavedList(selectedListId!, { signal }),
    [kind, selectedListId],
    { enabled: Boolean(selectedListId), fallbackError: "Could not load this list." },
  );

  useEffect(() => {
    setSelectedListId(null);
    setSelectedId(null);
  }, [kind]);

  const allItems = loadedKind === kind
    ? (saved.data?.items ?? []).filter((item) => item.kind === kind)
    : [];
  const currentList = detail.data?.list_id === selectedListId ? detail.data : null;
  const visibleItems = selectedListId
    ? (currentList?.items.map((entry) => entry.match) ?? [])
    : allItems;
  const loading = saved.loading || lists.loading || loadedKind !== kind
    || (Boolean(selectedListId) && (detail.loading || !currentList));
  const selected = visibleItems.find((item) => item.saved_id === selectedId) ?? visibleItems[0];
  const selectedEntry = currentList?.items.find((entry) => entry.saved_id === selected?.saved_id);
  const workflowStatus = selectedEntry?.status ?? selected?.status;
  const workflowNote = selectedEntry?.note ?? selected?.note ?? "";
  const noteKey = selected ? `${selectedListId ?? "saved"}:${selected.saved_id}` : "";
  const noteValue = noteDrafts[noteKey] ?? workflowNote;
  const pageError = saved.error || lists.error || (selectedListId ? detail.error : null)
    || deleteError || workflowError || listError;

  async function createList(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const name = listName.trim();
    if (!name) return;
    setListError(null);
    try {
      const created = await api.createSavedList(name, kind);
      lists.setData({ items: [...(lists.data?.items ?? []), created].sort((a, b) => a.name.localeCompare(b.name)) });
      setListName("");
      setSelectedListId(created.list_id);
      setSelectedId(null);
    } catch (caught) {
      setListError(caught instanceof ApiError ? caught.message : "Could not create this list.");
    }
  }

  async function remove(savedId: string) {
    if (deletingId) return;
    setDeletingId(savedId);
    setDeleteError(null);
    try {
      if (selectedListId && currentList) {
        await api.removeSavedListItem(selectedListId, savedId);
        const remaining = currentList.items.filter((entry) => entry.saved_id !== savedId);
        detail.setData({ ...currentList, items: remaining, entry_count: remaining.length });
        lists.setData({ items: (lists.data?.items ?? []).map((list) => list.list_id === selectedListId
          ? { ...list, entry_count: remaining.length } : list) });
      } else {
        await api.deleteSavedMatch(savedId);
        saved.setData({ items: allItems.filter((item) => item.saved_id !== savedId) });
        lists.retry();
      }
      if (selectedId === savedId) setSelectedId(null);
    } catch (caught) {
      setDeleteError(caught instanceof ApiError ? caught.message : "Could not remove this saved match.");
    } finally {
      setDeletingId(null);
    }
  }

  async function addToList(item: SavedMatch) {
    if (!addListId) return;
    setListError(null);
    try {
      const updated = await api.addSavedListItem(addListId, item.saved_id);
      const count = updated.entry_count;
      lists.setData({ items: (lists.data?.items ?? []).map((list) => list.list_id === addListId
        ? { ...list, dataset: updated.dataset, entry_count: count, updated_at: updated.updated_at } : list) });
      if (selectedListId === addListId) detail.setData(updated);
    } catch (caught) {
      setListError(caught instanceof ApiError ? caught.message : "Could not add this match to the list.");
    }
  }

  async function updateWorkflow(item: SavedMatch, update: { status?: SavedListStatus | SavedMatchStatus; note?: string }) {
    if (updatingId) return;
    setUpdatingId(item.saved_id);
    setWorkflowError(null);
    try {
      if (selectedListId && currentList) {
        const result = await api.updateSavedListItem(selectedListId, item.saved_id, {
          status: update.status as SavedListStatus | undefined,
          note: update.note,
        });
        detail.setData(result);
      } else {
        const updated = await api.updateSavedMatch(item.saved_id, {
          status: update.status as SavedMatchStatus | undefined,
          note: update.note,
        });
        saved.setData({ items: allItems.map((current) => current.saved_id === updated.saved_id ? updated : current) });
      }
      if (update.note !== undefined) setNoteDrafts((current) => ({ ...current, [noteKey]: update.note! }));
    } catch (caught) {
      setWorkflowError(caught instanceof ApiError ? caught.message : "Could not update this saved match.");
    } finally {
      setUpdatingId(null);
    }
  }

  async function deleteList(list: SavedList) {
    if (!window.confirm(`Delete “${list.name}”? Saved matches will remain in your archive.`)) return;
    setListError(null);
    try {
      await api.deleteSavedList(list.list_id);
      lists.setData({ items: (lists.data?.items ?? []).filter((item) => item.list_id !== list.list_id) });
      if (selectedListId === list.list_id) {
        setSelectedListId(null);
        setSelectedId(null);
      }
    } catch (caught) {
      setListError(caught instanceof ApiError ? caught.message : "Could not delete this list.");
    }
  }

  async function exportList(list: SavedListDetail) {
    setExporting(true);
    setListError(null);
    const filename = `${list.name.trim().replace(/[^a-z0-9]+/gi, "-").replace(/^-|-$/g, "").toLowerCase() || "saved-list"}.csv`;
    try {
      await api.downloadSavedList(list.list_id, filename);
    } catch (caught) {
      setListError(caught instanceof ApiError ? caught.message : "Could not export this list.");
    } finally {
      setExporting(false);
    }
  }

  return (
    <section className="page-section">
      <PageIntro
        eyebrow="Workspace / Saved"
        title="Saved matches"
        description={`Keep ${panel.plural} in campaign lists and track what happens next.`}
        meta={(
          <button className="btn btn-secondary" type="button" disabled={saved.loading || lists.loading} onClick={() => { saved.retry(); lists.retry(); }}>
            {saved.loading || lists.loading ? "Refreshing..." : "Refresh"}
          </button>
        )}
      />

      {pageError && (
        <ErrorNote title={NOTE_TITLES.archive} action={saved.error || lists.error || (selectedListId && detail.error)
          ? <button className="btn btn-ghost" type="button" onClick={() => { saved.retry(); lists.retry(); if (selectedListId) detail.retry(); }}>Retry</button>
          : undefined}>
          {pageError}
        </ErrorNote>
      )}

      <div className="saved-list-toolbar">
        <label className="brief-field" htmlFor="saved-list-select">
          <span>Viewing</span>
          <select id="saved-list-select" value={selectedListId ?? ""} onChange={(event) => { setSelectedListId(event.target.value || null); setSelectedId(null); }}>
            <option value="">All saved matches ({allItems.length})</option>
            {(lists.data?.items ?? []).map((list) => <option key={list.list_id} value={list.list_id}>{list.name} · {list.dataset === "real" ? "Real data" : list.dataset === "synthetic" ? "Synthetic data" : "Source set by first match"} ({list.entry_count})</option>)}
          </select>
        </label>
        {selectedListId && currentList && (
          <div className="saved-list-actions">
            <button className="btn btn-secondary" type="button" disabled={exporting} onClick={() => void exportList(currentList)}>
            <Icon name="download" size={14} /> {exporting ? "Exporting..." : "Export list"}
            </button>
            <button className="btn btn-ghost btn-danger-ghost" type="button" onClick={() => void deleteList(currentList)}>Delete list</button>
          </div>
        )}
        <form className="saved-list-create" onSubmit={(event) => void createList(event)}>
          <label className="visually-hidden" htmlFor="new-saved-list">New list name</label>
          <input id="new-saved-list" value={listName} maxLength={120} placeholder="Name a campaign list" onChange={(event) => setListName(event.target.value)} />
          <button className="btn btn-secondary" type="submit" disabled={!listName.trim()}>Create list</button>
        </form>
      </div>

      {loading && <Skeleton variant="ledger" label={selectedListId ? "Loading list" : "Loading saved matches"} />}

      {!loading && !pageError && visibleItems.length === 0 && (
        <EmptyState
          icon="bookmark"
          index={selectedListId ? "CAMPAIGN LIST" : "SHORTLIST"}
          title={selectedListId ? "This list is ready for matches." : "Keep a match for later."}
          body={selectedListId
            ? "Add saved matches from your archive to build this campaign list."
            : "Save a creator or company from its match profile, then organize it into a list."}
          steps={selectedListId ? ["Return to all saved matches", "Choose a match", "Add it to this list"] : [`Browse ${panel.plural}`, "Review profile evidence", "Save matches"]}
        />
      )}

      {!loading && visibleItems.length > 0 && (
        <div className="saved-matches-layout">
          <section className="saved-match-list" aria-label={selectedListId ? currentList?.name : "All saved matches"}>
            <div className="ledger-heading"><span>{selectedListId ? currentList?.name : panel.plural}</span><span>{visibleItems.length}</span></div>
            {visibleItems.map((item) => {
              const name = item.kind === "creator"
                ? (item.candidate as CreatorSnapshot).name || (item.candidate as CreatorSnapshot).handle
                : (item.candidate as ProspectSnapshot).name;
              const entry = currentList?.items.find((candidate) => candidate.saved_id === item.saved_id);
              const active = selected?.saved_id === item.saved_id;
              return (
                <article className={`saved-match-row ${active ? "saved-match-row-active" : ""}`} key={item.saved_id}>
                  <button className="saved-match-open" type="button" aria-pressed={active} onClick={() => setSelectedId(item.saved_id)}>
                    <CandidateAvatar name={name} kind={item.kind} />
                    <span className="saved-match-copy">
                      <strong>{name}</strong>
                      <span>{item.brief.goal}</span>
                      <small>{entry ? listStatusLabels[entry.status] : savedStatusLabels[item.status]}</small>
                      <small>Rank #{String(item.ranked.rank).padStart(2, "0")} · Saved {formatDay(item.created_at)}</small>
                    </span>
                  </button>
                  <button
                    className="btn btn-ghost btn-danger-ghost saved-match-remove"
                    type="button"
                    disabled={Boolean(deletingId)}
                    aria-busy={deletingId === item.saved_id}
                    aria-label={selectedListId ? `Remove ${name} from this list` : `Remove ${name} from saved matches`}
                    onClick={() => void remove(item.saved_id)}
                  >
                    <Icon name="trash" size={13} />
                  </button>
                </article>
              );
            })}
          </section>
          <div className="saved-detail-column">
            {selected ? (
              <>
              <MatchDetailsPanel
                kind={selected.kind}
                dataset={selected.dataset ?? "synthetic"}
                candidate={selected.candidate}
                entry={selected.ranked}
              />
              <section className="saved-workflow" aria-labelledby="saved-workflow-title">
                <div className="saved-workflow-heading">
                  <h2 id="saved-workflow-title">{selectedListId ? "Campaign progress" : "Saved match progress"}</h2>
                  <span>{workflowStatus
                    ? (selectedEntry ? listStatusLabels[selectedEntry.status] : selected ? savedStatusLabels[selected.status] : "")
                    : ""}</span>
                </div>
                <label className="brief-field" htmlFor="saved-match-status">
                  <span>Status</span>
                  <select
                    id="saved-match-status"
                    value={workflowStatus ?? "shortlisted"}
                    disabled={updatingId === selected.saved_id}
                    onChange={(event) => void updateWorkflow(selected, { status: event.target.value as SavedListStatus | SavedMatchStatus })}
                  >
                    {Object.entries(selectedListId ? listStatusLabels : savedStatusLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                  </select>
                </label>
                <label className="brief-field" htmlFor="saved-match-note">
                  <span>Notes</span>
                  <textarea id="saved-match-note" rows={3} maxLength={2000} value={noteValue} placeholder="Add context for your next step." onChange={(event) => setNoteDrafts((current) => ({ ...current, [noteKey]: event.target.value }))} />
                </label>
                <div className="saved-workflow-actions">
                  <button className="btn btn-secondary" type="button" disabled={updatingId === selected.saved_id || noteValue === workflowNote} onClick={() => void updateWorkflow(selected, { note: noteValue })}>
                    {updatingId === selected.saved_id ? "Saving..." : "Save note"}
                  </button>
                  {!selectedListId && lists.data?.items.length ? (
                    <div className="saved-list-add-control">
                      <label className="visually-hidden" htmlFor="add-match-to-list">Add match to list</label>
                      <select id="add-match-to-list" value={addListId} onChange={(event) => setAddListId(event.target.value)}>
                        <option value="">Choose a list</option>
                        {lists.data.items.map((list) => <option key={list.list_id} value={list.list_id}>{list.name}{list.dataset ? ` · ${list.dataset}` : ""}</option>)}
                      </select>
                      <button className="btn btn-secondary" type="button" disabled={!addListId} onClick={() => void addToList(selected)}>Add to list</button>
                    </div>
                  ) : null}
                </div>
                {workflowError && <p className="saved-workflow-error" role="alert">{workflowError}</p>}
                {listError && <p className="saved-workflow-error" role="alert">{listError}</p>}
              </section>
              </>
            ) : (
              <EmptyState
                icon="bookmark"
                index="SELECT"
                title="Choose a saved match"
                body="Select an item from the list to review its profile evidence and update its progress."
              />
            )}
          </div>
        </div>
      )}
      <div className="saved-match-footer">
        <Link to={panelPath(kind)}>Find more {panel.plural} <Icon name="arrow-right" size={13} /></Link>
      </div>
    </section>
  );
}
