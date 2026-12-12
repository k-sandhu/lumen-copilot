export function TaskReadStatus({
  waiting,
  failed,
  resource,
  retry,
}: {
  waiting: boolean;
  failed: boolean;
  resource: string;
  retry: () => void;
}) {
  if (waiting)
    return (
      <p className="tasks-state" role="status">
        Checking {resource}…
      </p>
    );
  if (!failed) return null;
  return (
    <div className="tasks-state" role="alert">
      <p>Could not load {resource}.</p>
      <button className="tasks-button" type="button" onClick={retry}>
        Try again
      </button>
    </div>
  );
}

export function TaskPager({
  page,
  next,
}: {
  page: { hasPrevious: boolean; previous: () => void; next: (cursor: string) => void };
  next?: string | null;
}) {
  if (!page.hasPrevious && !next) return null;
  return (
    <div className="tasks-actions">
      <button
        className="tasks-button"
        type="button"
        disabled={!page.hasPrevious}
        onClick={page.previous}
      >
        Previous page
      </button>
      <button
        className="tasks-button"
        type="button"
        disabled={!next}
        onClick={() => next && page.next(next)}
      >
        Next page
      </button>
    </div>
  );
}
