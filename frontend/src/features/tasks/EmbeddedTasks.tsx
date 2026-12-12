import { useMemo, useState } from 'react';
import { TaskWorkspaceView } from './TaskWorkspace';
import { TaskNavigationContext } from './TaskNavigation';

export function EmbeddedTasks({ active }: { active: boolean }) {
  const [href, navigate] = useState('/tasks');
  const navigation = useMemo(() => ({ href, navigate }), [href]);
  const [, , listId, taskId] = href.split('/');
  return (
    <TaskNavigationContext.Provider value={navigation}>
      <TaskWorkspaceView
        listId={listId && decodeURIComponent(listId)}
        taskId={taskId && decodeURIComponent(taskId)}
        active={active}
        embedded
      />
    </TaskNavigationContext.Provider>
  );
}
