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

  return (
    <Card
      role="article"
      aria-label={`Assistant ${assistant.name}`}
      className="lc-surface-card--interactive flex h-full min-w-0 flex-col p-5 transition-[border-color,background-color] duration-150"
    >
      <div className="flex min-w-0 flex-col gap-2">
        <div className="min-w-0">
          <h3
            className="line-clamp-2 min-w-0 break-words text-[0.9375rem] font-semibold leading-snug tracking-[-0.015em] text-foreground"
            title={assistant.name}
          >
            {assistant.name}
          </h3>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <StatusBadge tone={statusTone(assistant.status)}>
            {STATUS_LABEL[assistant.status]}
          </StatusBadge>
          {certification ? (
            <StatusBadge tone={certification.tone}>{certification.label}</StatusBadge>
          ) : null}
          {assistant.featured ? (
            <span
              className="inline-flex items-center gap-1 rounded-full border border-[var(--accent-line)] bg-[var(--accent-weak)] px-2 py-0.5 text-xs font-medium text-[var(--accent-strong)]"
              title="Featured in the library by an admin"
            >
              Featured
            </span>
          ) : null}
        </div>
      </div>

      {assistant.description ? (
        <p
          className="mt-2.5 line-clamp-2 text-sm leading-relaxed text-foreground-muted"
          title={assistant.description}
        >
          {assistant.description}
        </p>
      ) : (
        <p className="mt-2.5 text-sm text-[var(--text-subtle)]">No description</p>
      )}

      <dl className="mt-3.5 grid grid-cols-[auto_minmax(0,1fr)] items-baseline gap-x-3 gap-y-1.5 border-t border-border/70 pt-3 text-xs">
        <dt className="text-[var(--text-subtle)]">Owner</dt>
        <dd className="min-w-0 truncate font-medium text-foreground-muted" title={owner}>
          {owner}
        </dd>
        <dt className="text-[var(--text-subtle)]">Model</dt>
        <dd className="min-w-0 truncate font-medium text-foreground-muted" title={model}>
          {model}
        </dd>
        <dt className="text-[var(--text-subtle)]">Autonomy</dt>
        <dd
          className="flex min-w-0 items-center gap-1.5"
          title={
            autonomy.capped
              ? `Autonomy ${autonomy.label} (capped by the tenant admin ceiling)`
              : `Autonomy ${autonomy.label}`
          }
        >
          <span className="truncate font-medium text-foreground-muted">{autonomy.label}</span>
          {autonomy.capped ? (
            <span className="shrink-0 rounded-full border border-warn/30 bg-warn/10 px-1.5 py-0.5 text-[0.6875rem] font-semibold text-warn">
              capped
            </span>
          ) : null}
        </dd>
      </dl>

      <div className="mt-3 flex flex-wrap gap-1.5" aria-label="Allowed tools">
        {tools.length === 0 ? (
          <span className="rounded-full border border-border bg-[var(--surface-2)] px-2 py-0.5 text-xs text-foreground-muted">
            Default tools
          </span>
        ) : (
          <>
            {shownTools.map((tool) => (
              <span
                key={tool}
                translate="no"
                className="rounded-full border border-border bg-[var(--surface-2)] px-2 py-0.5 font-mono text-[0.71875rem] text-foreground-muted"
              >
                {tool}
              </span>
            ))}
            {overflow > 0 ? (
              <span className="rounded-full border border-border bg-[var(--surface-2)] px-2 py-0.5 text-xs text-foreground-muted tabular-nums">
                +{overflow}
              </span>
            ) : null}
          </>
        )}
      </div>

      <div className="mt-auto flex items-center gap-2 border-t border-border/70 pt-3.5">
        <button
          type="button"
          onClick={() => {
            if (availability.canStart) onStart(assistant);
          }}
          disabled={starting || !availability.canStart}
          aria-describedby={availability.reason ? reasonId : undefined}
          className="lc-btn-primary flex-1"
        >
          <Icon name="message-square" className="shrink-0" aria-hidden="true" />
          {starting ? 'Starting…' : 'Start chat'}
        </button>
        <Link to={`/assistants/${assistant.id}`} className="lc-btn-secondary">
          <Icon name="pencil" className="shrink-0" aria-hidden="true" />
          {assistant.status === 'draft' ? 'Edit & publish' : 'Edit'}
        </Link>
      </div>

      {availability.reason ? (
        <p id={reasonId} className="mt-2.5 flex items-start gap-1.5 text-xs text-foreground-muted">
          <Icon name="lock" className="mt-px shrink-0" aria-hidden="true" />
          <span>{availability.reason}</span>
        </p>
      ) : null}

      {startError ? (
        <p role="alert" className="mt-2.5 flex items-start gap-1.5 text-xs text-danger">
          <Icon name="alert-triangle" className="mt-px shrink-0" aria-hidden="true" />
          <span>{startError}</span>
        </p>
      ) : null}
    </Card>
  );
}
