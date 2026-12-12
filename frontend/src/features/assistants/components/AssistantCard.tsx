/**
 * AssistantCard (#212) — one assistant in the library grid. Shows name, owner,
 * model, lifecycle status, and tool badges, and offers the two primary actions:
 * "Start chat" (creates a session bound to this assistant → navigates to chat)
 * and "Edit" (opens the builder). Purely presentational: the parent owns the
 * mutations and passes the in-flight flag for THIS card so only it shows a busy
 * "Starting…" label.
 *
 * Start availability comes from the shared `startAvailability` status policy
 * (#600): a draft or disabled assistant renders Start chat disabled, with the
 * visible reason tied to the button via `aria-describedby` — never an active
 * control that fails only after the click. A draft's Edit link reads
 * "Edit & publish" because the editor is where it gets published.
 *
 * A11y: a labelled <article>; the card title is a heading; every action is a real
 * keyboard-reachable button. Long names/emails truncate rather than break layout.
 */
import { useId } from 'react';
import { Link } from 'react-router-dom';
import { Card } from '@/components/Card';
import { StatusBadge } from '@/components/StatusBadge';
import { Icon } from '@/ui';
import type { Assistant, ChatModelInfo, Member } from '@/api';
import {
  effectiveAutonomyDisplay,
  certificationBadge,
  modelLabel,
  ownerLabel,
  STATUS_LABEL,
  startAvailability,
  statusTone,
} from '../model/presentation';

/** Cap tool badges so a long allow-list never blows out the card. */
const MAX_TOOL_BADGES = 4;

interface AssistantCardProps {
  assistant: Assistant;
  models: ChatModelInfo[] | undefined;
  members: Member[] | undefined;
  /** Signed-in user's id so their own assistants show "You" instead of a raw id. */
  currentUserId?: string;
  /** True while THIS card's "Start chat" mutation is in flight. */
  starting: boolean;
  onStart: (assistant: Assistant) => void;
  /** A per-card start error message (e.g. a 422/404 from create-session). */
  startError?: string | null;
}

export function AssistantCard({
  assistant,
  models,
  members,
  currentUserId,
  starting,
  onStart,
  startError,
}: AssistantCardProps) {
  const owner = ownerLabel(assistant.owner, members, currentUserId);
  const model = modelLabel(assistant.model, models);
  const autonomy = effectiveAutonomyDisplay(assistant);
  const tools = assistant.toolAllowlist;
  const shownTools = tools.slice(0, MAX_TOOL_BADGES);
  const overflow = tools.length - shownTools.length;
  const certification = certificationBadge(assistant.certificationState);
  const availability = startAvailability(assistant.status);
  const reasonId = useId();

  const isFeatured = assistant.featured;
  const isCertified = assistant.certificationState === 'certified';
  const isDeprecated = assistant.certificationState === 'deprecated';
  const accentBarClass = isFeatured
    ? 'bg-accent'
    : isCertified
      ? 'bg-ok'
      : isDeprecated
        ? 'bg-warn'
        : null;

  return (
    <Card
      role="article"
      aria-label={`Assistant ${assistant.name}`}
      className="lc-surface-card--interactive relative flex h-full min-w-0 flex-col overflow-hidden p-5 shadow-sm transition-all hover:shadow-md"
    >
      {accentBarClass ? (
        <span aria-hidden="true" className={`absolute inset-x-0 top-0 h-1 ${accentBarClass}`} />
      ) : null}

      <div className="flex min-w-0 flex-col gap-2.5">
        <div className="flex min-w-0 items-center gap-3">
          <span
            aria-hidden="true"
            className={
              isFeatured || isCertified
                ? 'grid h-10 w-10 shrink-0 place-items-center rounded-xl border border-[var(--accent-line)] bg-[var(--accent-weak)] text-[var(--accent-strong)]'
                : 'grid h-10 w-10 shrink-0 place-items-center rounded-xl border border-border bg-[var(--surface-2)] text-foreground-muted'
            }
          >
            <Icon name="sparkles" />
          </span>
          <h3
            className="line-clamp-2 min-w-0 flex-1 break-words text-base font-semibold leading-snug tracking-tight text-foreground"
            title={assistant.name}
          >
            {assistant.name}
          </h3>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {assistant.featured ? (
            <span
              className="inline-flex items-center gap-1 rounded-full border border-[var(--accent-line)] bg-[var(--accent-weak)] px-2 py-0.5 text-xs font-medium text-[var(--accent-strong)]"
              title="Featured in the library by an admin"
            >
              <Icon name="sparkles" className="shrink-0" aria-hidden="true" />
              Featured
            </span>
          ) : null}
          {certification ? (
            <StatusBadge tone={certification.tone}>{certification.label}</StatusBadge>
          ) : null}
          <StatusBadge tone={statusTone(assistant.status)}>
            {STATUS_LABEL[assistant.status]}
          </StatusBadge>
        </div>
      </div>

      {assistant.description ? (
        <p
          className="mt-3 line-clamp-2 text-sm leading-relaxed text-foreground-muted"
          title={assistant.description}
        >
          {assistant.description}
        </p>
      ) : (
        <p className="mt-3 text-sm italic text-foreground-muted">No description</p>
      )}

      <dl className="mt-3.5 grid grid-cols-1 gap-1.5 rounded-lg border border-border/80 bg-[var(--surface-2)] p-2.5 text-xs text-foreground-muted">
        <div className="flex min-w-0 items-center gap-2">
          <Icon name="user" className="shrink-0 text-[var(--text-subtle)]" />
          <dt className="sr-only">Owner</dt>
          <dd className="truncate" title={owner}>
            {owner}
          </dd>
        </div>
        <div className="flex min-w-0 items-center gap-2">
          <Icon name="sliders" className="shrink-0 text-[var(--text-subtle)]" />
          <dt className="sr-only">Model</dt>
          <dd className="truncate" title={model}>
            {model}
          </dd>
        </div>
        <div className="flex min-w-0 items-center gap-2">
          <Icon name="shield-check" className="shrink-0 text-[var(--text-subtle)]" />
          <dt className="sr-only">Autonomy</dt>
          <dd
            className="flex min-w-0 items-center gap-1.5 truncate"
            title={
              autonomy.capped
                ? `Autonomy ${autonomy.label} (capped by the tenant admin ceiling)`
                : `Autonomy ${autonomy.label}`
            }
          >
            <span className="truncate">{autonomy.label}</span>
            {autonomy.capped ? (
              <span className="shrink-0 rounded-full bg-warn/15 px-1.5 py-0.5 text-[10px] font-semibold text-warn">
                capped
              </span>
            ) : null}
          </dd>
        </div>
      </dl>

      <div className="mt-3 flex flex-wrap gap-1.5" aria-label="Allowed tools">
        {tools.length === 0 ? (
          <span className="rounded-full border border-border bg-[var(--surface-2)] px-2.5 py-0.5 text-xs text-foreground-muted">
            Default tools
          </span>
        ) : (
          <>
            {shownTools.map((tool) => (
              <span
                key={tool}
                className="rounded-full border border-[var(--accent-line)] bg-[var(--accent-weak)] px-2.5 py-0.5 text-xs font-medium text-[var(--accent-strong)]"
              >
                {tool}
              </span>
            ))}
            {overflow > 0 ? (
              <span className="rounded-full border border-border bg-[var(--surface-2)] px-2.5 py-0.5 text-xs text-foreground-muted">
                +{overflow}
              </span>
            ) : null}
          </>
        )}
      </div>

      <div className="mt-auto flex items-center gap-2 pt-4">
        <button
          type="button"
          onClick={() => {
            if (availability.canStart) onStart(assistant);
          }}
          disabled={starting || !availability.canStart}
          aria-describedby={availability.reason ? reasonId : undefined}
          className="lc-btn-primary flex-1"
        >
          <Icon name="message-square" className="shrink-0" />
          {starting ? 'Starting…' : 'Start chat'}
        </button>
        <Link to={`/assistants/${assistant.id}`} className="lc-btn-secondary">
          <Icon name="pencil" className="shrink-0" />
          {assistant.status === 'draft' ? 'Edit & publish' : 'Edit'}
        </Link>
      </div>

      {availability.reason ? (
        <p id={reasonId} className="mt-2.5 flex items-start gap-1.5 text-xs text-foreground-muted">
          <Icon name="lock" className="mt-px shrink-0" />
          <span>{availability.reason}</span>
        </p>
      ) : null}

      {startError ? (
        <p role="alert" className="mt-2.5 flex items-start gap-1.5 text-xs text-danger">
          <Icon name="alert-triangle" className="mt-px shrink-0" />
          <span>{startError}</span>
        </p>
      ) : null}
    </Card>
  );
}
