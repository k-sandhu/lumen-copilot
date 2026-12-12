import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type Dispatch,
  type SetStateAction,
} from 'react';
import { Link, useParams } from 'react-router-dom';
import { getTaskList } from '@/api';
import { useCurrentUser } from '@/features/auth';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Icon } from '@/ui';
import { ListDirectory } from './ListDirectory';
import { TaskDetail } from './TaskDetail';
import { TaskListPane } from './TaskListPane';
import { TaskReadStatus } from './TaskReadStatus';
import { isDenied, listHref, listKey, useTaskRead } from './taskState';
import './tasks.css';

export function TaskWorkspace() {
  const { listId, taskId } = useParams();
  const scope = usePrincipalScopeKey();
  return <AccountTasks listId={listId} taskId={taskId} key={scope} />;
}

function AccountTasks({ listId, taskId }: { listId?: string; taskId?: string }) {
  const heading = useRef<HTMLHeadingElement>(null);
  const [excludedList, setExcludedList] = useState<string>();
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
        <ListDirectory excludedList={excludedList} />
        {listId ? (
          <SelectedList
            key={listId}
            listId={listId}
            taskId={taskId}
            setExcludedList={setExcludedList}
          />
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
  setExcludedList,
}: {
  listId: string;
  taskId?: string;
  setExcludedList: Dispatch<SetStateAction<string | undefined>>;
}) {
  const list = useTaskRead(listKey(listId), (signal) => getTaskList(listId, signal));
  const viewer = useCurrentUser();
  const [pageDenied, setPageDenied] = useState(false);
  const denied = pageDenied || isDenied(list.error);
  const visible = !list.isFetching && !list.isError;
  useLayoutEffect(() => {
    if (denied) setExcludedList(listId);
    else if (visible && list.data)
      setExcludedList((previous) => (previous === listId ? undefined : previous));
  }, [denied, list.data, listId, setExcludedList, visible]);
  const recheck = () => {
    void list.refetch();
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
        waiting={list.isFetching}
        failed={list.isError}
        resource="this list"
        retry={recheck}
      />
      {list.data && (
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
              taskId={taskId}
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
