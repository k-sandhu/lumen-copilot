import { useState, type FormEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  getTaskList,
  inviteTaskMember,
  removeTaskMember,
  type TaskListDetail,
  type TaskMember,
} from '@/api';
import {
  isConflict,
  isDenied,
  listIndexKey,
  listKey,
  taskIndexKey,
  useTaskAction,
} from './taskState';

type Change =
  | { type: 'grant'; email: string; version: number }
  | { type: 'revoke'; member: TaskMember; version: number };

export function TaskMembers({
  list,
  ownsList,
  recheckList,
}: {
  list: TaskListDetail;
  ownsList: boolean;
  recheckList: () => void;
}) {
  const client = useQueryClient();
  const action = useTaskAction();
  const [email, setEmail] = useState('');
  const [change, setChange] = useState<Change>();
  const [message, setMessage] = useState<{ kind: 'error' | 'success'; text: string }>();

  async function publish(fresh: TaskListDetail, signal: AbortSignal) {
    await client.cancelQueries({ queryKey: listKey(list.id), exact: true });
    if (!signal.aborted) client.setQueryData(listKey(list.id), fresh);
  }

  function review(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!email.trim()) return;
    setMessage(undefined);
    setChange({ type: 'grant', email: email.trim(), version: list.version });
  }

  function confirm(current: Change) {
    setMessage(undefined);
    void action.run(
      async (signal) => {
        const fresh = await getTaskList(list.id, signal);
        signal.throwIfAborted();
        if (fresh.version !== current.version) {
          await updateConfirmation(current, fresh, signal);
          return;
        }
        try {
          const updated =
            current.type === 'grant'
              ? await inviteTaskMember(list.id, current.email, current.version, signal)
              : await removeTaskMember(list.id, current.member.id, current.version, signal);
          signal.throwIfAborted();
          await publish(updated, signal);
          if (signal.aborted) return;
          setChange(undefined);
          setEmail('');
          setMessage({
            kind: 'success',
            text: current.type === 'grant' ? 'Access granted.' : 'Access removed.',
          });
          void client.invalidateQueries({ queryKey: listIndexKey });
          void client.invalidateQueries({ queryKey: taskIndexKey(list.id) });
        } catch (error) {
          signal.throwIfAborted();
          if (isConflict(error)) {
            await updateConfirmation(current, await getTaskList(list.id, signal), signal);
          } else if (isDenied(error)) {
            const checked = await getTaskList(list.id, signal);
            await publish(checked, signal);
            if (signal.aborted) return;
            setChange(undefined);
            setMessage({ kind: 'error', text: 'Could not change access for that account.' });
          } else {
            throw error;
          }
        }
      },
      (error) => {
        if (isDenied(error)) {
          setChange(undefined);
          setEmail('');
          recheckList();
        }
        setMessage({ kind: 'error', text: 'Could not change list access.' });
      },
    );
  }

  async function updateConfirmation(current: Change, fresh: TaskListDetail, signal: AbortSignal) {
    await publish(fresh, signal);
    if (signal.aborted) return;
    const targetStillPresent =
      current.type === 'grant' || fresh.members.some((member) => member.id === current.member.id);
    setChange(targetStillPresent ? { ...current, version: fresh.version } : undefined);
    setMessage({
      kind: 'error',
      text: targetStillPresent
        ? 'List access changed or this change is already in effect. Review the current members before confirming again.'
        : 'That account no longer has access to this list.',
    });
  }

  return (
    <section className="tasks-members tasks-inset" aria-label="List members">
      <h3>List members</h3>
      <ul className="tasks-member-rows">
        {list.members.map((member) => (
          <li key={member.id}>
            <span className="tasks-member-identity">
              <span>{member.email}</span>
              {member.id === list.owner_id && <span className="tasks-owner-badge">Owner</span>}
            </span>
            {ownsList && member.id !== list.owner_id && (
              <button
                className="tasks-button tasks-button--compact"
                type="button"
                disabled={action.busy}
                aria-label={`Remove access for ${member.email}`}
                onClick={() => {
                  setMessage(undefined);
                  setChange({ type: 'revoke', member, version: list.version });
                }}
              >
                Remove
              </button>
            )}
          </li>
        ))}
      </ul>
      {ownsList && !change && (
        <form className="tasks-form" onSubmit={review}>
          <label>
            Account email
            <input
              type="email"
              required
              maxLength={320}
              autoComplete="off"
              spellCheck={false}
              placeholder="teammate@company.com…"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
            />
          </label>
          <div className="tasks-actions">
            <button className="tasks-button" type="submit" disabled={!email.trim() || action.busy}>
              Review access
            </button>
          </div>
        </form>
      )}
      {ownsList && change && (
        <div className="tasks-notice">
          {change.type === 'grant' ? (
            <p>
              Grant <strong>{change.email}</strong> access to all existing and future tasks in this
              list. No email will be sent.
            </p>
          ) : (
            <p>
              Remove <strong>{change.member.email}</strong> from this list. Their open and completed
              tasks will be reassigned to you.
            </p>
          )}
          <div className="tasks-actions">
            <button
              className="tasks-button tasks-primary"
              type="button"
              disabled={action.busy}
              onClick={() => confirm(change)}
            >
              {change.type === 'grant' ? 'Grant access' : 'Remove access'}
            </button>
            <button
              className="tasks-button"
              type="button"
              disabled={action.busy}
              onClick={() => {
                setChange(undefined);
                setMessage(undefined);
              }}
            >
              Cancel
            </button>
          </div>
        </div>
      )}
      {message && <p role={message.kind === 'error' ? 'alert' : 'status'}>{message.text}</p>}
    </section>
  );
}
