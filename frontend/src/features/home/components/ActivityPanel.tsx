import { useId, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { Icon, type IconName } from '@/ui';
import { useActivityPage, type ActivityFeed } from '../model/queries';

const DATE = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' });

const DETAILS: Record<
  ActivityFeed,
  {
    title: string;
    icon: IconName;
    empty: string;
    emptyPage: string;
    failure: string;
    emptyAction: { label: string; to: string };
  }
> = {
  chats: {
    title: 'Recent chats',
    icon: 'message-square',
    empty: 'Your conversations will appear here.',
    emptyPage: 'No chats on this page.',
    failure: 'Couldn’t load recent chats.',
    emptyAction: { label: 'Open Assistant', to: '/chat' },
  },
  uploads: {
    title: 'My uploads',
    icon: 'file-text',
    empty: 'Your files will appear here when they’re ready.',
    emptyPage: 'No uploads on this page.',
    failure: 'Couldn’t load uploads.',
    emptyAction: { label: 'Go to uploads', to: '/documents#upload' },
  },
  additions: {
    title: 'New files',
    icon: 'file-text',
    empty: 'No new files yet.',
    emptyPage: 'No new files on this page.',
    failure: 'Couldn’t load new files.',
    emptyAction: { label: 'Explore Spaces', to: '/documents' },
  },
};

export function ActivityPanel({ feed, iteration }: { feed: ActivityFeed; iteration: number }) {
  const [trail, setTrail] = useState<string[]>([]);
  const cursor = trail.at(-1) ?? null;
  const page = useActivityPage(feed, cursor, iteration);
  const details = DETAILS[feed];
  const headingId = useId();
  const heading = useRef<HTMLHeadingElement>(null);
  // Do not display earlier permission results while a revalidation is in flight.
  const current = page.isSuccess && !page.isFetching && page.isFetchedAfterMount ? page.data : null;

  function move(next: string | null) {
    heading.current?.focus();
    setTrail((previous) => (next ? [...previous, next] : previous.slice(0, -1)));
  }

  return (
    <WorkspacePanel
      workspace="home"
      panel={feed}
      label={details.title}
      className="lc-home-feed"
      aria-labelledby={headingId}
    >
      <h2 id={headingId} ref={heading} tabIndex={-1}>
        <Icon name={details.icon} className="lc-home-feed__head-icon" />
        {details.title}
      </h2>
      <div className="lc-home-feed__body" aria-busy={page.isFetching}>
        {page.isError && !page.isFetching ? (
          <div className="lc-home-feed__empty lc-home-feed__empty--error">
            <Icon name="alert-triangle" className="lc-home-feed__empty-icon" />
            <p className="lc-home-feed__state" role="alert">
              {details.failure}
            </p>
            <button
              className="lc-home__text-button"
              type="button"
              onClick={() => void page.refetch()}
            >
              Try again
            </button>
          </div>
        ) : !current ? (
          <div className="lc-home-feed__loading">
            <div className="lc-home-feed__skeletons" aria-hidden="true">
              <span className="lc-skeleton lc-home-feed__skeleton" />
              <span className="lc-skeleton lc-home-feed__skeleton lc-home-feed__skeleton--short" />
              <span className="lc-skeleton lc-home-feed__skeleton" />
            </div>
            <p className="sr-only" role="status">
              Loading {details.title.toLowerCase()}…
            </p>
          </div>
        ) : current.rows.length === 0 ? (
          <div className="lc-home-feed__empty">
            <Icon name={details.icon} className="lc-home-feed__empty-icon" />
            <p className="lc-home-feed__state" role="status">
              {cursor ? details.emptyPage : details.empty}
            </p>
            {!cursor && (
              <Link to={details.emptyAction.to} className="lc-home-feed__empty-link">
                {details.emptyAction.label}
                <Icon name="arrow-up-right" />
              </Link>
            )}
          </div>
        ) : (
          <ul>
            {current.rows.map((row) => (
              <li key={row.id}>
                <Link to={row.href} aria-label={row.label}>
                  <Icon name={details.icon} className="lc-home-feed__item-icon" />
                  <span className="lc-home-feed__item-main">
                    <span className="lc-home-feed__name">{row.label}</span>
                    {Number.isFinite(Date.parse(row.time)) && (
                      <time dateTime={row.time}>{DATE.format(new Date(row.time))}</time>
                    )}
                  </span>
                  <Icon name="arrow-up-right" className="lc-home-feed__item-arrow" />
                </Link>
              </li>
            ))}
          </ul>
        )}
      </div>
      {(cursor || current?.nextCursor) && (
        <div className="lc-home-feed__page">
          {cursor && (
            <button className="lc-home__text-button" type="button" onClick={() => move(null)}>
              Previous page
            </button>
          )}
          {current?.nextCursor && (
            <button
              className="lc-home__text-button"
              type="button"
              onClick={() => move(current.nextCursor)}
            >
              Next page
            </button>
          )}
        </div>
      )}
    </WorkspacePanel>
  );
}
