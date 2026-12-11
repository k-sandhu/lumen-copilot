/**
 * DeleteAssistant (#601) — the owner/admin deletion workflow for the editor, over
 * the existing `DELETE /assistants/{id}` (204). The server is the enforcement: a
 * caller who may not manage the assistant gets 404 (existence non-disclosure,
 * INV-1/INV-5). This component only mirrors that rule so the control is not
 * offered to someone the server would refuse (owner or tenant admin, as the
 * service's `_may_manage`).
 *
 * What the UI offers (the conservative reading of the documented lifecycle):
 *   • a NEVER-PUBLISHED draft (`version == null`) can be deleted. Runs, schedules
 *     and chats all require a published assistant, so such a draft has no versions
 *     and no dependents; deleting it loses nothing beyond the draft itself;
 *   • a published or disabled assistant is NOT deletable here. Its versions are an
 *     immutable, write-once history (ADR-0011 §1), and the delete path's behaviour
 *     for that history is not settled (the contract says it is preserved; the
 *     database cascades it — #933). The control stays visible but disabled with that
 *     reason, pointing at the documented alternative — an admin disables it.
 *
 * The confirm is the shared focus-managed `ConfirmDialog` (alertdialog: Escape and
 * Cancel are safe; buttons disabled while pending). A ref guard makes a double
 * click delete exactly once. An error stays inside the dialog and the confirm
 * button retries. On success the editor (whose head is now gone) is replaced by the
 * library, so Back does not return to a 404.
 */
import { useId, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ApiError } from '@/api';
import type { Assistant } from '@/api';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { useCurrentUser } from '@/features/auth';
import { Icon } from '@/ui';
import { useDeleteAssistant } from '../model/queries';

export function DeleteAssistant({ assistant }: { assistant: Assistant }) {
  const me = useCurrentUser();
  const navigate = useNavigate();
  const del = useDeleteAssistant();
  const inFlight = useRef(false);
  const reasonId = useId();
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Mirror the server's owner-or-admin rule; while the principal is unknown, offer
  // nothing rather than a control that might 404.
  const user = me.data;
  const canManage =
    user !== undefined &&
    (assistant.owner === user.id || (Array.isArray(user.roles) && user.roles.includes('admin')));
  if (!canManage) return null;

  const deletable = assistant.version == null && assistant.status === 'draft';

  const handleConfirm = () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setError(null);
    del.mutate(assistant.id, {
      onSuccess: () => {
        setConfirming(false);
        navigate('/assistants', { replace: true });
      },
      onError: (err) => setError(deleteErrorMessage(err)),
      onSettled: () => {
        inFlight.current = false;
      },
    });
  };

  return (
    <section
      aria-labelledby={`${reasonId}-title`}
      className="space-y-2 border-t border-border pt-6"
    >
      <h2 id={`${reasonId}-title`} className="text-sm font-medium">
        Delete assistant
      </h2>
      <p id={reasonId} className="text-xs text-foreground-muted">
        {deletable
          ? 'This draft has never been published. Deleting it removes it for everyone and can’t be undone.'
          : 'Published assistants can’t be deleted: their immutable version history is kept as an audit record. Ask an admin to disable it instead.'}
      </p>
      <button
        type="button"
        disabled={!deletable}
        aria-describedby={reasonId}
        onClick={() => {
          setError(null);
          setConfirming(true);
        }}
        className="inline-flex items-center gap-1.5 rounded-md border border-danger/60 px-3 py-1.5 text-sm font-medium text-danger hover:bg-danger/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger disabled:cursor-not-allowed disabled:opacity-50"
      >
        <Icon name="trash" className="shrink-0" aria-hidden="true" />
        {deletable ? 'Delete draft' : 'Delete'}
      </button>

      <ConfirmDialog
        open={confirming}
        title={`Delete “${assistant.name}”?`}
        description="This permanently deletes this draft assistant for everyone, and it can’t be undone. It has never been published, so it has no versions, runs, schedules, or chats that depend on it."
        confirmLabel="Delete draft"
        busy={del.isPending}
        busyLabel="Deleting…"
        error={error}
        onConfirm={handleConfirm}
        onCancel={() => {
          setConfirming(false);
          setError(null);
        }}
      />
    </section>
  );
}

function deleteErrorMessage(error: unknown): string {
  const status = error instanceof ApiError ? error.status : 0;
  if (status === 404) {
    return 'Couldn’t delete: this assistant no longer exists, or you don’t have access to it.';
  }
  if (status === 401) return 'Couldn’t delete: your session expired. Sign in again.';
  if (status === 403) return 'Couldn’t delete: you don’t have permission to delete this assistant.';
  const detail =
    error instanceof ApiError && error.displayMessage ? ` ${error.displayMessage}` : '';
  return `Couldn’t delete this assistant.${detail} Try again.`;
}
