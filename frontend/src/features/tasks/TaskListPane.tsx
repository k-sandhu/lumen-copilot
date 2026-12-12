import { useLayoutEffect, useState, type FormEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { TaskLink } from './TaskNavigation';
import {
  createWorkTask,
  getTaskList,
  listWorkTasks,
  type TaskFilters,
  type TaskListDetail,
} from '@/api';
import { Icon } from '@/ui';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { isDenied, taskHref, taskIndexKey, usePage, useTaskAction, useTaskRead } from './taskState';
import { TaskPager, TaskReadStatus } from './TaskReadStatus';
import { TaskMembers } from './TaskMembers';

export function TaskListPane({
  list,
  viewer,
  ownsList,
  recheckList,
  onUnavailable,
  active,
}: {
  list: TaskListDetail;
  viewer?: string;
  ownsList: boolean;
  recheckList: () => void;
  onUnavailable: () => void;
  active: boolean;
}) {
  const page = usePage();
  const [filters, setFilters] = useState<TaskFilters>({ mine: false, status: 'all' });
  const [members, setMembers] = useState(false);
  const tasks = useTaskRead(
    [...taskIndexKey(list.id), filters, page.cursor],
    (signal) => listWorkTasks(list.id, page.cursor, filters, signal),
    active,
  );
  const memberNames = new Map(
    list.members.map((member) => [member.id, member.id === viewer ? 'You' : member.email]),
  );
  const hidden = tasks.isFetching || tasks.isError;

  // The scoped index independently enforces access, including revocations
  // between the initial list check and this request.
  const denied = isDenied(tasks.error);
  useLayoutEffect(() => {
    if (denied) onUnavailable();
  }, [denied, onUnavailable]);
  if (denied) {
    return (
      <p className="tasks-state" role="alert">
        This list is unavailable.
      </p>
    );
  }

  function applyFilter(next: TaskFilters) {
    page.reset();
    setFilters(next);
  }

  return (
    <section className="tasks-list tasks-card" aria-label="Tasks in this list">
      <div className="tasks-card-header">
        <div>
          <p className="tasks-eyebrow">
            <Icon name={list.kind === 'team' ? 'user' : 'lock'} />{' '}
            {list.kind === 'team' ? 'Team list' : 'Personal list'}
          </p>
          <h2>{list.name}</h2>
        </div>
        {list.kind === 'team' && (
          <button
            className="tasks-button"
            type="button"
            aria-expanded={members}
            onClick={() => setMembers(!members)}
          >
            <Icon name="user" /> Members
          </button>
        )}
      </div>
      {members && (
        <WorkspacePanel
          workspace="tasks"
          panel="roster"
          label="List members"
          className="tasks-members-panel"
          clampParentHeight
          reveal
        >
          <TaskMembers list={list} ownsList={ownsList} recheckList={recheckList} />
        </WorkspacePanel>
      )}
      <QuickCreateTask listId={list.id} onCreated={page.reset} recheckList={recheckList} />
      <div className="tasks-filters">
        <label>
          Assigned to
          <select
            value={filters.mine ? 'mine' : 'everyone'}
            onChange={(event) => applyFilter({ ...filters, mine: event.target.value === 'mine' })}
          >
            <option value="everyone">Everyone</option>
            <option value="mine">Me</option>
          </select>
        </label>
        <label>
          Status
          <select
            value={filters.status}
            onChange={(event) => {
              const value = event.target.value;
              applyFilter({
                ...filters,
                status: value === 'open' || value === 'done' ? value : 'all',
              });
            }}
          >
            <option value="all">All tasks</option>
            <option value="open">Open</option>
            <option value="done">Completed</option>
          </select>
        </label>
      </div>
      <TaskReadStatus
        waiting={tasks.isFetching}
        failed={tasks.isError}
        resource="tasks"
        retry={() => {
          void tasks.refetch();
        }}
      />
      {!hidden && tasks.data && (
        <>
          {tasks.data.items.length ? (
            <ul className="tasks-rows">
              {tasks.data.items.map((task) => (
                <li key={task.id}>
                  <TaskLink className="tasks-row" to={taskHref(list.id, task.id)}>
                    <span className="tasks-status-dot" data-done={!!task.completed_at}>
                      {task.completed_at && <Icon name="check" />}
                    </span>
                    <span className="tasks-row-text">
                      <strong>{task.title}</strong>
                      <small>
                        {task.completed_at ? 'Completed' : 'Open'} ·{' '}
                        {memberNames.get(task.assignee_id) ?? 'Assignee unavailable'}
                        {task.due_date && (
                          <>
                            {' '}
                            · Due <time dateTime={task.due_date}>{task.due_date}</time>
                          </>
                        )}
                      </small>
                    </span>
                    <Icon name="arrow-up-right" />
                  </TaskLink>
                </li>
              ))}
            </ul>
          ) : (
            <p className="tasks-state">
              {filters.mine || filters.status !== 'all'
                ? 'No tasks match these filters.'
                : 'Add your first task above.'}
            </p>
          )}
          <TaskPager page={page} next={tasks.data.next_cursor} />
        </>
      )}
    </section>
  );
}

function QuickCreateTask({
  listId,
  onCreated,
  recheckList,
}: {
  listId: string;
  onCreated: () => void;
  recheckList: () => void;
}) {
  const client = useQueryClient();
  const action = useTaskAction();
  const [title, setTitle] = useState('');
  const [result, setResult] = useState<{ taskId: string } | 'failed' | null>(null);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = title.trim();
    if (!value) return;
    setResult(null);
    void action.run(
      async (signal) => {
        await getTaskList(listId, signal);
        signal.throwIfAborted();
        const task = await createWorkTask(listId, { title: value }, signal);
        if (signal.aborted) return;
        setTitle('');
        setResult({ taskId: task.id });
        onCreated();
        void client.invalidateQueries({ queryKey: taskIndexKey(listId) });
      },
      (error) => {
        if (isDenied(error)) {
          setTitle('');
          recheckList();
        }
        setResult('failed');
      },
    );
  }

  return (
    <>
      <form className="tasks-quick" onSubmit={submit}>
        <label>
          <span className="tasks-visually-hidden">New task title</span>
          <input
            placeholder="Add a task…"
            required
            maxLength={240}
            value={title}
            onChange={(event) => {
              setTitle(event.target.value);
              setResult(null);
            }}
          />
        </label>
        <button
          className="tasks-button tasks-primary"
          type="submit"
          disabled={action.busy || !title.trim()}
        >
          <Icon name="plus" /> Add task
        </button>
      </form>
      {result === 'failed' ? (
        <p role="alert">Could not add the task.</p>
      ) : (
        result && (
          <p role="status" className="tasks-muted">
            Task added. <TaskLink to={taskHref(listId, result.taskId)}>Open task</TaskLink>
          </p>
        )
      )}
    </>
  );
}
