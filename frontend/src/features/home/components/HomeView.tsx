import { useRef, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import type { HomeLayout } from '@/api';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Icon, type IconName } from '@/ui';
import { useHomeLayout, useStartQuestion } from '../model/useHomeActions';
import { ActivityPanel } from './ActivityPanel';
import './home.css';

const LAYOUTS: Record<HomeLayout, { label: string; title: string }> = {
  ask_resume: { label: 'Ask and resume', title: 'What would you like to work on?' },
  start_task: { label: 'Start a task', title: 'Start a task' },
  team_workspace: { label: 'Team workspace', title: 'Team workspace' },
};

const STARTER_PROMPTS = [
  'Summarize my latest uploaded documents',
  'Find key action items across recent files',
  'Draft a brief with verified citations',
] as const;

const ACTIONS: { href: string; label: string; detail: string; icon: IconName }[] = [
  {
    href: '/tasks',
    label: 'Open Tasks',
    detail: 'Create or update tasks in your lists',
    icon: 'check',
  },
  {
    href: '/documents#upload',
    label: 'Upload a file',
    detail: 'Add a document to a Space',
    icon: 'plus',
  },
  {
    href: '/search',
    label: 'Find a file',
    detail: 'Search the work you can access',
    icon: 'search',
  },
  {
    href: '/assistants',
    label: 'Choose an assistant',
    detail: 'Use a configured assistant',
    icon: 'sparkles',
  },
];

export function HomeView() {
  const scope = usePrincipalScopeKey();
  return <AccountHome key={scope} />;
}

function AccountHome() {
  const preference = useHomeLayout();
  const [iteration, setIteration] = useState(0);
  const [question, setQuestion] = useState('');
  const inputRef = useRef<HTMLInputElement>(null);
  const start = useStartQuestion();
  const { layout } = preference;
  const taskLayout = layout === 'start_task';
  const workspace = layout === 'team_workspace';

  function ask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!start.isPending && question.trim()) start.mutate(question.trim());
  }

  return (
    <div className="lc-home" data-layout={layout}>
      <div className="lc-home__page">
        <div className="lc-home__tools">
          <div className="lc-home__trust">
            <Icon name="shield-check" />
            <span>Permissioned · Cited · Auditable</span>
          </div>
          <div className="lc-home__controls">
            <label className="lc-home__picker">
              Home layout
              <select
                value={layout}
                aria-disabled={preference.pending || preference.loading}
                onChange={(event) => {
                  if (preference.pending || preference.loading) return;
                  const choice = event.target.value as HomeLayout;
                  if (choice !== layout) preference.select(choice);
                }}
              >
                {Object.entries(LAYOUTS).map(([value, info]) => (
                  <option value={value} key={value}>
                    {info.label}
                  </option>
                ))}
              </select>
            </label>
            <button
              className="lc-home__text-button"
              type="button"
              disabled={preference.pending || preference.loading || preference.readError}
              onClick={() => preference.select(null)}
            >
              Reset layout
            </button>
          </div>
        </div>
        <p className="sr-only" role="status">
          {preference.pending
            ? 'Saving layout…'
            : preference.loading
              ? 'Loading saved layout…'
              : ''}
        </p>
        {preference.saveError && (
          <div className="lc-home__notice">
            <p role="alert">Couldn’t save your layout.</p>
            <button type="button" className="lc-home__text-button" onClick={preference.retrySave}>
              Retry layout save
            </button>
          </div>
        )}
        {preference.readError && (
          <div className="lc-home__notice">
            <p role="alert">Couldn’t load your saved layout.</p>
            <button type="button" className="lc-home__text-button" onClick={preference.retryRead}>
              Retry layout read
            </button>
          </div>
        )}

        <div className="lc-home__hero">
          <div className="lc-home__intro">
            <div className="lc-home__eyebrow">
              <Icon name="sparkles" />
              <span>Lumen Workspace</span>
            </div>
            <h1>{LAYOUTS[layout].title}</h1>
            <form className="lc-home__question" onSubmit={ask}>
              <span className="lc-home__question-icon" aria-hidden="true">
                <Icon name="sparkles" />
              </span>
              <input
                ref={inputRef}
                aria-label="Ask Lumen"
                placeholder="Ask Lumen about your work"
                required
                value={question}
                onChange={(event) => setQuestion(event.target.value)}
                readOnly={start.isPending}
              />
              <button
                type="submit"
                className="lc-home__submit"
                disabled={start.isPending || !question.trim()}
              >
                <Icon name="arrow-up-right" />
                <span>{start.isPending ? 'Opening chat…' : 'Continue in chat'}</span>
              </button>
            </form>
            <div className="lc-home__starters" role="group" aria-label="Suggested prompts">
              {STARTER_PROMPTS.map((prompt) => (
                <button
                  key={prompt}
                  type="button"
                  className="lc-home__starter"
                  disabled={start.isPending}
                  onClick={() => {
                    setQuestion(prompt);
                    inputRef.current?.focus();
                  }}
                >
                  <Icon name="sparkles" />
                  <span>{prompt}</span>
                </button>
              ))}
            </div>
            {start.isError && (
              <p className="lc-home__notice" role="alert">
                Couldn’t start a chat. Try again.
              </p>
            )}
          </div>

          <nav className="lc-home__actions" aria-label="Start working">
            {ACTIONS.map(({ href, label, detail, icon }) => (
              <Link to={href} key={href} className="lc-home__action">
                <span className="lc-home__action-icon" aria-hidden="true">
                  <Icon name={icon} />
                </span>
                <span className="lc-home__action-text">
                  {label}
                  {taskLayout && <small>{detail}</small>}
                </span>
                {taskLayout && <Icon name="arrow-up-right" className="lc-home__action-arrow" />}
              </Link>
            ))}
          </nav>
        </div>

        <div className="lc-home__activity-heading">
          <h2>Activity</h2>
          <button
            type="button"
            className="lc-home__text-button"
            onClick={() => setIteration((previous) => previous + 1)}
          >
            Refresh activity
          </button>
        </div>
        <div className="lc-home__workspace">
          {workspace && (
            <WorkspacePanel
              workspace="home"
              panel="spaces"
              label="Spaces"
              initialWidth={220}
              maxWideWidth={0.5}
              className="lc-home__spaces"
              aria-labelledby="home-spaces-heading"
            >
              <h2 id="home-spaces-heading">
                <span className="lc-home-feed__head-icon" aria-hidden="true">
                  <Icon name="inbox" />
                </span>
                Spaces
              </h2>
              <div className="lc-home__spaces-body">
                <p>Open Spaces to browse the files you can access.</p>
                <Link to="/documents" className="lc-home__action">
                  Browse Spaces <Icon name="arrow-up-right" />
                </Link>
              </div>
            </WorkspacePanel>
          )}
          <div className="lc-home__activity" key={iteration}>
            <ActivityPanel feed="chats" iteration={iteration} />
            <ActivityPanel feed="uploads" iteration={iteration} />
            <ActivityPanel feed="additions" iteration={iteration} />
          </div>
        </div>
      </div>
    </div>
  );
}
