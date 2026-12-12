import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { getTaskList, getWorkTask } from '@/api';
import { useCurrentUser } from '@/features/auth';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Icon } from '@/ui';
import { ListDirectory } from './ListDirectory';
import { TaskDetail } from './TaskDetail';
import { TaskListPane } from './TaskListPane';
import { TaskReadStatus } from './TaskReadStatus';
import { isDenied, listHref, listKey, taskKey, useTaskRead } from './taskState';
import './tasks.css';

export function TaskWorkspace() {
  const { listId, taskId } = useParams();
  const scope = usePrincipalScopeKey();
  return <AccountTasks listId={listId} taskId={taskId} key={scope} />;
}

function AccountTasks({ listId, taskId }: { listId?: string; taskId?: string }) {
  const heading = useRef<HTMLHeadingElement>(null);
  const [excludedLists, setExcludedLists] = useState(() => new Set<string>());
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
    <div className="tasks-workspace" data-view={taskId ? 'task' : listId ? 'list' : 'directory'}>
      <header className="tasks-top">
        <div>
          {listId && (
            <Link className="tasks-back" to={taskId ? listHref(listId) : '/tasks'}>
              ← {taskId ? 'Back to list' : 'All lists'}
            </Link>
          )}
          <h1 ref={heading} tabIndex={-1}>
            Tasks
          </h1>
        </div>
        <Link className="tasks-runs" to="/runs">
          <Icon name="play" /> Run history
        </Link>
      </header>
      <div className="tasks-grid">
        <ListDirectory excludedLists={excludedLists} />
        {listId ? (
          <SelectedList key={listId} listId={listId} taskId={taskId} excludeList={excludeList} />
        ) : (
          <section className="tasks-card tasks-welcome" aria-label="Get started">
            <Icon name="list" />
            <h2>Choose a list</h2>
            <p>Keep your next steps in a personal list or share responsibility in a team list.</p>
          </section>
        )}
      </div>
    </div>
  );
}

function SelectedList({
  listId,
  taskId,
  excludeList,
}: {
  listId: string;
  taskId?: string;
  excludeList: (id: string, excluded: boolean) => void;
}) {
  const list = useTaskRead(listKey(listId), (signal) => getTaskList(listId, signal));
  const viewer = useCurrentUser();
  const [pageDenied, setPageDenied] = useState(false);
  const denied = pageDenied || isDenied(list.error);
  const task = useTaskRead(
    taskKey(listId, taskId ?? ''),
    (signal) => getWorkTask(listId, taskId ?? '', signal),
    Boolean(taskId && list.data && !denied),
  );
  const taskDenial = isDenied(task.error) ? task.error : null;
  const [checkedTaskDenial, setCheckedTaskDenial] = useState<Error | null>(null);
  const recheckParent = Boolean(taskDenial && taskDenial !== checkedTaskDenial && !denied);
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
          />
          {taskId && (
            <TaskDetail
              key={taskId}
              task={task}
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
