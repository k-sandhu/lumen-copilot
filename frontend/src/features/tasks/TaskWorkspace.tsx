import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { getTaskList, getWorkTask, listTaskLists, type TaskListSummary } from '@/api';
import { useCurrentUser } from '@/features/auth';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Icon } from '@/ui';
import { TaskLink, useTaskNavigate } from './TaskNavigation';
import { ListDirectory } from './ListDirectory';
import { TaskDetail } from './TaskDetail';
import { TaskListPane } from './TaskListPane';
import { TaskReadStatus } from './TaskReadStatus';
import {
  isDenied,
  listHref,
  listIndexKey,
  listKey,
  taskKey,
  usePage,
  useTaskRead,
} from './taskState';
import './tasks.css';

export function TaskWorkspace() {
  const { listId, taskId } = useParams();
  return <TaskWorkspaceView listId={listId} taskId={taskId} />;
}

interface WorkspaceView {
  listId?: string;
  taskId?: string;
  active?: boolean;
  embedded?: boolean;
}

export function TaskWorkspaceView(props: WorkspaceView) {
  const scope = usePrincipalScopeKey();
  return <AccountTasks {...props} key={scope} />;
}

function AccountTasks({ listId, taskId, active = true, embedded = false }: WorkspaceView) {
  const heading = useRef<HTMLHeadingElement>(null);
  const [creatingList, setCreatingList] = useState(false);
  const [excludedLists, setExcludedLists] = useState(() => new Set<string>());
  const directoryPage = usePage();
  const directoryActive = active && (!embedded || !listId);
  const directoryLists = useTaskRead(
    [...listIndexKey, directoryPage.cursor],
    (signal) => listTaskLists(directoryPage.cursor, signal),
    directoryActive,
  );
  const directoryReady = !directoryLists.isFetching && !directoryLists.isError;
  const visibleLists = directoryReady
    ? (directoryLists.data?.items.filter((item) => !excludedLists.has(item.id)) ?? [])
    : [];

  const excludeList = useCallback((id: string, excluded: boolean) => {
    setExcludedLists((current) => {
      if (current.has(id) === excluded) return current;
      const next = new Set(current);
      if (excluded) next.add(id);
      else next.delete(id);
      return next;
    });
  }, []);
  const location = useRef({ listId, taskId });
  useEffect(() => {
    if (location.current.listId === listId && location.current.taskId === taskId) return;
    location.current = { listId, taskId };
    heading.current?.focus();
  }, [listId, taskId]);

  return (
    <div
      className="tasks-workspace"
      data-embedded={embedded || undefined}
      data-view={taskId ? 'task' : listId ? 'list' : 'directory'}
    >
      {embedded ? (
        <header className="tasks-top">
          <div>
            {listId && (
              <TaskLink className="tasks-back" to={taskId ? listHref(listId) : '/tasks'}>
                <Icon name="corner-down-left" aria-hidden="true" />
                {taskId ? 'Back to list' : 'All lists'}
              </TaskLink>
            )}
            <h1 ref={heading} tabIndex={-1}>
              Tasks
            </h1>
          </div>
        </header>
      ) : (
        <header className="lc-page-header tasks-page-header">
          <div className="lc-page-header__inner">
            <div className="tasks-page-header__lead">
              {listId && (
                <TaskLink className="tasks-back" to={taskId ? listHref(listId) : '/tasks'}>
                  <Icon name="corner-down-left" aria-hidden="true" />
                  {taskId ? 'Back to list' : 'All lists'}
                </TaskLink>
              )}
              <h1 ref={heading} tabIndex={-1} className="lc-page-header__title">
                Tasks
              </h1>
              <p className="lc-page-header__sub">
                Capture personal next steps or coordinate team checklists with explicit per-list
                access.
              </p>
            </div>
            <div className="lc-page-header__actions">
              <Link className="lc-btn-secondary tasks-header-link" to="/">
                <Icon name="corner-down-left" aria-hidden="true" /> Back to Home
              </Link>
              <Link className="lc-btn-secondary tasks-header-link" to="/runs">
                <Icon name="play" aria-hidden="true" /> Run history
              </Link>
            </div>
          </div>
        </header>
      )}
      <div className="tasks-body">
        <div className="tasks-grid">
          <ListDirectory
            lists={directoryLists}
            page={directoryPage}
            visibleLists={visibleLists}
            creating={creatingList}
            onCreatingChange={setCreatingList}
          />
          {listId ? (
            <SelectedList
              key={listId}
              listId={listId}
              taskId={taskId}
              excludeList={excludeList}
              active={active}
              embedded={embedded}
            />
          ) : (
            <TasksWelcome
              lists={visibleLists}
              loading={directoryLists.isFetching}
              onCreateList={() => setCreatingList(true)}
            />
          )}
        </div>
      </div>
    </div>
  );
}

function TasksWelcome({
  lists,
  loading,
  onCreateList,
}: {
  lists: TaskListSummary[];
  loading: boolean;
  onCreateList: () => void;
}) {
  const navigate = useTaskNavigate();
  const hasLists = lists.length > 0;

  return (
    <section className="tasks-welcome lc-empty-state" aria-label="Get started">
      <div className="lc-empty-state__icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" className="lc-icon" aria-hidden="true" focusable="false">
          <path d="M9 11l3 3 8-8M20 12v6a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h9" />
        </svg>
      </div>
      <div>
        <h2 className="lc-empty-state__title">
          {hasLists ? 'Choose a list' : 'Organize work in personal and shared lists'}
        </h2>
        <p className="lc-empty-state__body">
          Keep your next steps in a personal list or share responsibility in a team list with
          explicit per-list access.
        </p>
      </div>
      {hasLists ? (
        <div className="tasks-welcome-jumps" aria-label="Available lists">
          <div className="tasks-jump-list">
            {lists.slice(0, 6).map((item) => (
              <button
                key={item.id}
                type="button"
                className="tasks-jump-row"
                onClick={() => navigate(listHref(item.id))}
              >
                <Icon
                  name={item.kind === 'team' ? 'user' : 'lock'}
                  className="tasks-jump-row__icon"
                  aria-hidden="true"
                />
                <span className="tasks-jump-row__name">{item.name}</span>
                <span className="tasks-kind-tag">
                  {item.kind === 'team' ? 'Team list' : 'Personal list'}
                </span>
                <Icon name="arrow-up-right" className="tasks-jump-row__arrow" aria-hidden="true" />
              </button>
            ))}
          </div>
          <div className="lc-empty-state__actions">
            <button type="button" className="lc-btn-secondary" onClick={onCreateList}>
              <Icon name="plus" aria-hidden="true" /> Create a new list
            </button>
          </div>
        </div>
      ) : (
        !loading && (
          <div className="lc-empty-state__actions">
            <button type="button" className="lc-btn-primary" onClick={onCreateList}>
              <Icon name="plus" aria-hidden="true" /> Create your first list
            </button>
          </div>
        )
      )}
    </section>
  );
}

function SelectedList({
  listId,
  taskId,
  excludeList,
  active,
  embedded,
}: {
  listId: string;
  taskId?: string;
  excludeList: (id: string, excluded: boolean) => void;
  active: boolean;
  embedded: boolean;
}) {
  const list = useTaskRead(listKey(listId), (signal) => getTaskList(listId, signal), active);
  const viewer = useCurrentUser();
  const [pageDenied, setPageDenied] = useState(false);
  const denied = pageDenied || isDenied(list.error);
  const task = useTaskRead(
    taskKey(listId, taskId ?? ''),
    (signal) => getWorkTask(listId, taskId ?? '', signal),
    Boolean(active && taskId && list.data && !denied),
  );
  const taskDenial = isDenied(task.error) ? task.error : null;
  const [checkedTaskDenial, setCheckedTaskDenial] = useState<Error | null>(null);
  const recheckParent = Boolean(
    active && taskDenial && taskDenial !== checkedTaskDenial && !denied,
  );
  const refetchList = list.refetch;
  const visible = !recheckParent && !list.isFetching && !list.isError;

  useLayoutEffect(() => {
    if (denied || recheckParent) excludeList(listId, true);
    else if (visible && list.data) excludeList(listId, false);
  }, [denied, excludeList, list.data, listId, recheckParent, visible]);

  // A task denial may follow revocation after the first list read. Confirm the
  // parent again before showing its name, task rows or roster.
  useLayoutEffect(() => {
    if (!recheckParent) return;
    let current = true;
    void refetchList().then(() => {
      if (current) setCheckedTaskDenial(taskDenial);
    });
    return () => {
      current = false;
    };
  }, [refetchList, recheckParent, taskDenial]);

  const recheck = () => {
    void refetchList();
  };

  if (denied)
    return (
      <p className="tasks-state" role="alert">
        This list is unavailable.
      </p>
    );
  return (
    <div className="tasks-selection">
      <TaskReadStatus
        waiting={recheckParent || list.isFetching}
        failed={list.isError}
        resource="this list"
        retry={recheck}
      />
      {list.data && !recheckParent && (
        <div className="tasks-selected-grid" hidden={!visible} data-detail={!!taskId}>
          <TaskListPane
            list={list.data}
            viewer={viewer.data?.id}
            ownsList={viewer.data?.id === list.data.owner_id}
            recheckList={recheck}
            onUnavailable={() => setPageDenied(true)}
            active={active && (!embedded || !taskId)}
          />
          {taskId && (
            <TaskDetail
              key={taskId}
              task={task}
              panelEnabled={!embedded}
              list={list.data}
              viewer={viewer.data?.id}
              recheckList={recheck}
            />
          )}
        </div>
      )}
    </div>
  );
}
