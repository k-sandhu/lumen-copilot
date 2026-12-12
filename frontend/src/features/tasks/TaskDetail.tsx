import { useState, type FormEvent } from 'react';
import { useQueryClient, type UseQueryResult } from '@tanstack/react-query';
import {
  getTaskList,
  getWorkTask,
  updateWorkTask,
  type TaskListDetail,
  type WorkTask,
  type WorkTaskUpdate,
} from '@/api';
import { Icon } from '@/ui';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { isConflict, isDenied, listKey, taskIndexKey, taskKey, useTaskAction } from './taskState';
import { TaskReadStatus } from './TaskReadStatus';

type Fields = Omit<WorkTaskUpdate, 'version'>;
type Draft = { base: WorkTask; changes: Fields };

function valueAt(task: WorkTask, field: keyof Fields) {
  return field === 'done' ? task.completed_at !== null : task[field];
}

function changedFields(base: WorkTask, changes: Fields): Fields {
  return Object.fromEntries(
    Object.entries(changes).filter(
      ([field, value]) => value !== valueAt(base, field as keyof Fields),
    ),
  );
}

function canEdit(list: TaskListDetail, task: WorkTask, viewer?: string) {
  return viewer === list.owner_id || viewer === task.assignee_id;
}

export function TaskDetail({
  task,
  list,
  viewer,
  recheckList,
  panelEnabled,
}: {
  task: UseQueryResult<WorkTask>;
  list: TaskListDetail;
  viewer?: string;
  recheckList: () => void;
  panelEnabled: boolean;
}) {
  const visible = !task.isFetching && !task.isError;
  if (isDenied(task.error)) {
    return (
      <section className="tasks-detail tasks-card" aria-label="Task details">
        <p className="tasks-state" role="alert">
          This task is unavailable.
        </p>
      </section>
    );
  }

  const content = (
    <>
      <TaskReadStatus
        waiting={task.isFetching}
        failed={task.isError}
        resource="this task"
        retry={() => {
          void task.refetch();
        }}
      />
      {task.data && (
        <div hidden={!visible} className="tasks-detail-body">
          <header className="tasks-detail-header">
            <p className="tasks-status-pill" data-done={Boolean(task.data.completed_at)}>
              <Icon name={task.data.completed_at ? 'check' : 'clock'} aria-hidden="true" />
              {task.data.completed_at ? 'Completed' : 'Open'}
            </p>
            <h2>{task.data.title}</h2>
          </header>
          {canEdit(list, task.data, viewer) ? (
            <TaskEditor
              task={task.data}
              list={list}
              viewer={viewer}
              recheckList={recheckList}
              recheckTask={task.refetch}
            />
          ) : (
            <TaskFacts task={task.data} list={list} viewer={viewer} />
          )}
        </div>
      )}
    </>
  );
  if (!panelEnabled) {
    return (
      <section className="tasks-detail tasks-card" aria-label="Task details">
        {content}
      </section>
    );
  }

  return (
    <WorkspacePanel
      workspace="tasks"
      panel="detail"
      label="Task details"
      aria-label="Task details"
      className="tasks-detail tasks-card tasks-detail--panel lc-workspace-panel--fill"
      widthEdge="start"
      maxWideWidth={0.6}
      clampParentHeight
      reveal
    >
      {content}
    </WorkspacePanel>
  );
}

function TaskFacts({
  task,
  list,
  viewer,
}: {
  task: WorkTask;
  list: TaskListDetail;
  viewer?: string;
}) {
  return (
    <dl className="tasks-facts">
      <div>
        <dt>Assignee</dt>
        <dd>
          {task.assignee_id === viewer
            ? 'You'
            : (list.members.find(({ id }) => id === task.assignee_id)?.email ?? 'Unavailable')}
        </dd>
      </div>
      <div>
        <dt>Due date</dt>
        <dd>
          {task.due_date ? <time dateTime={task.due_date}>{task.due_date}</time> : 'No due date'}
        </dd>
      </div>
      <div>
        <dt>Notes</dt>
        <dd className="tasks-notes">{task.notes || 'No notes'}</dd>
      </div>
    </dl>
  );
}

function TaskEditor({
  task,
  list,
  viewer,
  recheckList,
  recheckTask,
}: {
  task: WorkTask;
  list: TaskListDetail;
  viewer?: string;
  recheckList: () => void;
  recheckTask: () => void;
}) {
  const client = useQueryClient();
  const action = useTaskAction();
  const [draft, setDraft] = useState<Draft>();
  const [forcedConflict, setForcedConflict] = useState(false);
  const [result, setResult] = useState<'saved' | 'failed' | undefined>();
  const base = draft?.base ?? task;
  const changes = draft?.changes ?? {};
  const conflict = !!draft && (forcedConflict || task.version !== base.version);
  const title = changes.title ?? base.title;
  const oldAssignee = changes.assignee_id ?? base.assignee_id;
  const ownsList = list.owner_id === viewer;
  const assigneeStillPresent = list.members.some((member) => member.id === oldAssignee);
  const assignee = assigneeStillPresent ? oldAssignee : '';
  const dueDate = changes.due_date === undefined ? base.due_date : changes.due_date;
  const done = changes.done ?? base.completed_at !== null;

  function change(next: Fields) {
    const patch = changedFields(base, { ...changes, ...next });
    setDraft(Object.keys(patch).length ? { base, changes: patch } : undefined);
    if (!Object.keys(patch).length) setForcedConflict(false);
    setResult(undefined);
  }

  async function publish(latest: WorkTask, signal: AbortSignal) {
    const key = taskKey(list.id, task.id);
    await client.cancelQueries({ queryKey: key, exact: true });
    if (!signal.aborted) client.setQueryData(key, latest);
  }

  async function latestAccess(signal: AbortSignal) {
    const freshList = await getTaskList(list.id, signal);
    signal.throwIfAborted();
    const freshTask = await getWorkTask(list.id, task.id, signal);
    signal.throwIfAborted();
    return { freshList, freshTask };
  }

  async function publishAccess(
    freshList: TaskListDetail,
    freshTask: WorkTask,
    signal: AbortSignal,
  ) {
    const key = listKey(list.id);
    await client.cancelQueries({ queryKey: key, exact: true });
    if (signal.aborted) return;
    client.setQueryData(key, freshList);
    await publish(freshTask, signal);
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!draft || conflict || !title.trim() || (ownsList && !assignee)) return;
    const normalized = changedFields(base, {
      ...changes,
      ...(changes.title !== undefined ? { title: changes.title.trim() } : {}),
      ...(changes.notes !== undefined ? { notes: changes.notes.trim() } : {}),
    });
    if (!Object.keys(normalized).length) {
      setDraft(undefined);
      return;
    }
    setResult(undefined);
    void action.run(
      async (signal) => {
        const { freshList, freshTask } = await latestAccess(signal);
        if (!canEdit(freshList, freshTask, viewer)) {
          await publishAccess(freshList, freshTask, signal);
          if (!signal.aborted) setDraft(undefined);
          return;
        }
        if (freshTask.version !== base.version) {
          await publishAccess(freshList, freshTask, signal);
          if (!signal.aborted) setForcedConflict(true);
          return;
        }
        if (
          normalized.assignee_id &&
          !freshList.members.some(({ id }) => id === normalized.assignee_id)
        ) {
          await publishAccess(freshList, freshTask, signal);
          if (!signal.aborted) setResult('failed');
          return;
        }
        try {
          const saved = await updateWorkTask(
            list.id,
            task.id,
            { ...normalized, version: base.version },
            signal,
          );
          await publish(saved, signal);
          if (signal.aborted) return;
          setDraft(undefined);
          setForcedConflict(false);
          setResult('saved');
          void client.invalidateQueries({ queryKey: taskIndexKey(list.id) });
        } catch (error) {
          signal.throwIfAborted();
          if (!isConflict(error) && !isDenied(error)) throw error;
          const latest = await latestAccess(signal);
          await publishAccess(latest.freshList, latest.freshTask, signal);
          if (signal.aborted) return;
          if (!canEdit(latest.freshList, latest.freshTask, viewer) || isDenied(error)) {
            setDraft(undefined);
            setForcedConflict(false);
            setResult('failed');
          } else {
            setForcedConflict(true);
          }
        }
      },
      (error) => {
        if (isDenied(error)) {
          setDraft(undefined);
          setForcedConflict(false);
          recheckList();
          recheckTask();
        }
        setResult('failed');
      },
    );
  }

  function resolve(keep: boolean) {
    const patch = keep ? changedFields(task, changes) : {};
    setDraft(Object.keys(patch).length ? { base: task, changes: patch } : undefined);
    setForcedConflict(false);
  }

  return (
    <form className="tasks-form" onSubmit={submit}>
      {conflict && (
        <div className="tasks-notice" role="alert">
          <p>
            <strong>This task changed.</strong> Compare the latest details with your edits before
            saving again.
          </p>
          <TaskFacts task={task} list={list} viewer={viewer} />
          <div className="tasks-actions">
            <button className="tasks-button" type="button" onClick={() => resolve(true)}>
              Keep my edits
            </button>
            <button className="tasks-button" type="button" onClick={() => resolve(false)}>
              Use latest
            </button>
          </div>
        </div>
      )}
      <fieldset disabled={action.busy}>
        <label>
          Task title
          <input
            required
            autoComplete="off"
            maxLength={240}
            value={title}
            onChange={(event) => change({ title: event.target.value })}
          />
        </label>
        <label>
          Notes
          <textarea
            rows={5}
            maxLength={4000}
            value={changes.notes ?? base.notes}
            onChange={(event) => change({ notes: event.target.value })}
          />
        </label>
        {ownsList ? (
          <label>
            Assignee
            <select
              value={assignee}
              onChange={(event) => change({ assignee_id: event.target.value })}
            >
              {!assigneeStillPresent && (
                <option value="" disabled>
                  Choose a current member
                </option>
              )}
              {list.members.map((member) => (
                <option key={member.id} value={member.id}>
                  {member.id === viewer ? 'You' : member.email}
                </option>
              ))}
            </select>
          </label>
        ) : (
          <p className="tasks-muted">Assigned to you</p>
        )}
        <label>
          Due date
          <input
            type="date"
            value={dueDate ?? ''}
            onChange={(event) => change({ due_date: event.target.value || null })}
          />
        </label>
        <label className="tasks-check">
          <input
            type="checkbox"
            checked={done}
            onChange={(event) => change({ done: event.target.checked })}
          />
          Completed
        </label>
      </fieldset>
      <div className="tasks-actions">
        <button
          className="tasks-button tasks-primary"
          type="submit"
          disabled={action.busy || conflict || !draft || !title.trim() || (ownsList && !assignee)}
        >
          {action.busy ? 'Saving…' : 'Save changes'}
        </button>
      </div>
      {result === 'saved' && <p role="status">Changes saved.</p>}
      {result === 'failed' && (
        <p role="alert">Could not save the task. Check your current access and assignee.</p>
      )}
    </form>
  );
}
