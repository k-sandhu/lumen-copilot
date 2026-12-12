import { useRef, useState, type FormEvent } from 'react';
import { useQueryClient, type UseQueryResult } from '@tanstack/react-query';
import { TaskLink, useTaskNavigate } from './TaskNavigation';
import {
  createTaskList,
  type listTaskLists,
  type TaskListCreate,
  type TaskListSummary,
} from '@/api';
import { Icon } from '@/ui';
import { listHref, listIndexKey, usePage, useTaskAction } from './taskState';
import { TaskPager, TaskReadStatus } from './TaskReadStatus';

export function ListDirectory({
  lists,
  page,
  visibleLists,
  creating,
  onCreatingChange,
}: {
  lists: UseQueryResult<Awaited<ReturnType<typeof listTaskLists>>>;
  page: ReturnType<typeof usePage>;
  visibleLists: TaskListSummary[];
  creating: boolean;
  onCreatingChange: (open: boolean) => void;
}) {
  const trigger = useRef<HTMLButtonElement>(null);
  const visible = !lists.isFetching && !lists.isError;

  return (
    <nav className="tasks-directory tasks-card" aria-label="Task lists">
      <div className="tasks-card-header tasks-directory__header">
        <h2>Your lists</h2>
        <button
          ref={trigger}
          className="tasks-button tasks-button--compact"
          type="button"
          aria-expanded={creating}
          onClick={() => onCreatingChange(!creating)}
        >
          <Icon name="plus" aria-hidden="true" /> New list
        </button>
      </div>
      {creating && (
        <CreateListForm
          close={() => {
            onCreatingChange(false);
            trigger.current?.focus();
          }}
        />
      )}
      <TaskReadStatus
        waiting={lists.isFetching}
        failed={lists.isError}
        resource="task lists"
        retry={() => {
          void lists.refetch();
        }}
      />
      {visible && lists.data && (
        <>
          {visibleLists.length ? (
            <ul className="tasks-rows tasks-directory-rows">
              {visibleLists.map((list) => (
                <li key={list.id}>
                  <TaskLink
                    className="tasks-row tasks-list-row"
                    to={listHref(list.id)}
                    activeForChildren
                  >
                    <span className="tasks-row-icon" data-kind={list.kind} aria-hidden="true">
                      <Icon name={list.kind === 'team' ? 'user' : 'lock'} aria-hidden="true" />
                    </span>
                    <span className="tasks-row-text">
                      <strong>{list.name}</strong>
                      <small>{list.kind === 'team' ? 'Team' : 'Personal'}</small>
                    </span>
                  </TaskLink>
                </li>
              ))}
            </ul>
          ) : (
            <div className="tasks-empty-card tasks-empty-card--compact">
              <span className="tasks-empty-card__icon" aria-hidden="true">
                <Icon name="inbox" />
              </span>
              <strong>No lists yet</strong>
              <p>Create a personal list to start, or a team list to work together.</p>
            </div>
          )}
          <TaskPager page={page} next={lists.data.next_cursor} />
        </>
      )}
    </nav>
  );
}

function CreateListForm({ close }: { close: () => void }) {
  const [name, setName] = useState('');
  const [kind, setKind] = useState<TaskListCreate['kind']>('personal');
  const [error, setError] = useState(false);
  const action = useTaskAction();
  const navigate = useTaskNavigate();
  const client = useQueryClient();

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const title = name.trim();
    if (!title) return;
    setError(false);
    void action.run(
      async (signal) => {
        const list = await createTaskList({ name: title, kind }, signal);
        if (signal.aborted) return;
        void client.invalidateQueries({ queryKey: listIndexKey });
        close();
        navigate(listHref(list.id));
      },
      () => setError(true),
    );
  }

  return (
    <form className="tasks-form tasks-inset" onSubmit={submit}>
      <label>
        List name
        <input
          autoFocus
          required
          autoComplete="off"
          maxLength={100}
          placeholder="e.g. Launch checklist…"
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </label>
      <label>
        List type
        <select
          value={kind}
          onChange={(event) => setKind(event.target.value === 'team' ? 'team' : 'personal')}
        >
          <option value="personal">Personal</option>
          <option value="team">Team</option>
        </select>
      </label>
      <p className="tasks-muted">
        {kind === 'personal'
          ? 'Only you can access this list.'
          : 'You choose which teammates can access this list.'}
      </p>
      <div className="tasks-actions">
        <button
          className="tasks-button tasks-primary"
          disabled={action.busy || !name.trim()}
          type="submit"
        >
          Create list
        </button>
        <button className="tasks-button" type="button" disabled={action.busy} onClick={close}>
          Cancel
        </button>
      </div>
      {error && <p role="alert">Could not create the list. Your draft is still here.</p>}
    </form>
  );
}
