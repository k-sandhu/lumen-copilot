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

  const hasActiveFilters = filters.mine || filters.status !== 'all';

  return (
    <section className="tasks-list tasks-card" aria-label="Tasks in this list">
      <div className="tasks-card-header tasks-list__header">
        <div className="tasks-list__heading">
          <p className="tasks-kind-pill" data-kind={list.kind}>
            <Icon name={list.kind === 'team' ? 'user' : 'lock'} aria-hidden="true" />{' '}
            {list.kind === 'team' ? 'Team list' : 'Personal list'}
          </p>
          <h2>{list.name}</h2>
        </div>
        {list.kind === 'team' && (
          <button
            className="tasks-button tasks-button--compact"
            type="button"
            aria-expanded={members}
            data-active={members || undefined}
            onClick={() => setMembers(!members)}
          >
            <Icon name="user" aria-hidden="true" /> Members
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
      <div className="tasks-filters" role="group" aria-label="Filter tasks">
        <span className="tasks-filters__icon" aria-hidden="true">
          <Icon name="filter" />
        </span>
        <label className="tasks-filter-field">
          <span>Assigned to</span>
          <select
            value={filters.mine ? 'mine' : 'everyone'}
            onChange={(event) => applyFilter({ ...filters, mine: event.target.value === 'mine' })}
          >
            <option value="everyone">Everyone</option>
            <option value="mine">Me</option>
          </select>
        </label>
        <label className="tasks-filter-field">
          <span>Status</span>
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
        {hasActiveFilters && (
          <button
            type="button"
            className="tasks-filter-reset"
            onClick={() => applyFilter({ mine: false, status: 'all' })}
          >
            Clear filters
          </button>
        )}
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
              {tasks.data.items.map((task) => {
                const isDone = Boolean(task.completed_at);
                const assigneeLabel = memberNames.get(task.assignee_id) ?? 'Assignee unavailable';
                return (
                  <li key={task.id}>
                    <TaskLink
                      className="tasks-row tasks-item-row"
                      to={taskHref(list.id, task.id)}
                      data-done={isDone || undefined}
                    >
                      <span className="tasks-status-dot" data-done={isDone} aria-hidden="true">
                        {isDone && <Icon name="check" aria-hidden="true" />}
                      </span>
                      <span className="tasks-row-text">
                        <strong>{task.title}</strong>
                        <span className="tasks-row-meta">
                          <span className="tasks-status-pill" data-done={isDone}>
                            {isDone ? 'Completed' : 'Open'}
                          </span>
                          <span className="tasks-meta-chip">
                            <Icon name="user" aria-hidden="true" /> {assigneeLabel}
                          </span>
                          {task.due_date && (
                            <span className="tasks-due-chip">
                              <Icon name="calendar" aria-hidden="true" /> Due{' '}
                              <time dateTime={task.due_date}>{task.due_date}</time>
                            </span>
                          )}
                        </span>
                      </span>
                      <Icon
                        name="arrow-up-right"
                        className="tasks-row-chevron"
                        aria-hidden="true"
                      />
                    </TaskLink>
                  </li>
                );
              })}
            </ul>
          ) : (
            <div className="tasks-empty-card">
              <span className="tasks-empty-card__icon" aria-hidden="true">
                <Icon name={hasActiveFilters ? 'filter' : 'inbox'} />
              </span>
              <strong>
                {hasActiveFilters ? 'No tasks match these filters.' : 'Add your first task above.'}
              </strong>
              <p>
                {hasActiveFilters
                  ? 'Try broadening the assignee or status filter to view other items in this list.'
                  : 'Type a title in the quick-add bar and press Enter to capture a task right away.'}
              </p>
              {hasActiveFilters && (
                <button
                  type="button"
                  className="tasks-button tasks-button--compact"
                  onClick={() => applyFilter({ mine: false, status: 'all' })}
                >
                  Reset filters
                </button>
              )}
            </div>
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
            autoComplete="off"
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
          <Icon name="plus" aria-hidden="true" /> Add task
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
