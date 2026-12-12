import { useLayoutEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import skills from '../catalog.generated.json';

type Skill = (typeof skills)[number];
const families = [...new Set(skills.map((skill) => skill.family))];

export function SkillGuide() {
  const [query, setQuery] = useState('');
  const [family, setFamily] = useState('');
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => heading.current?.focus(), []);
  const search = query.trim().toLowerCase();
  const visible = skills.filter((skill) => {
    if (family && skill.family !== family) return false;
    const terms = [
      skill.title,
      skill.family,
      `${skill.id}@${skill.version}`,
      skill.example,
      ...skill.input,
      ...skill.output,
    ];
    return terms.join(' ').toLowerCase().includes(search);
  });

  return (
    <div className="min-h-0 flex-1 overflow-auto bg-surface">
      <div className="mx-auto flex max-w-4xl flex-col gap-6 p-4 sm:p-8">
        <header>
          <Link to="/assistants" className="text-sm text-accent underline">
            Back to Assistants
          </Link>
          <h1 ref={heading} tabIndex={-1} className="mt-2 text-2xl font-semibold">
            Built-in skills
          </h1>
          <p className="mt-2 max-w-prose text-sm text-foreground-muted">
            Inspect the workflows and versions included in this build. Lumen checks the assistant’s
            tools and your permissions when you use a skill in chat.
          </p>
        </header>
        <div className="grid gap-3 sm:grid-cols-[1fr_auto]">
          <label className="grid gap-1 text-sm font-medium">
            Search skills
            <input
              type="search"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              className="min-w-0 rounded-md border border-border bg-surface px-3 py-2 focus-visible:outline-accent"
            />
          </label>
          <label className="grid gap-1 text-sm font-medium">
            Family
            <select
              value={family}
              onChange={(event) => setFamily(event.target.value)}
              className="rounded-md border border-border bg-surface px-3 py-2 focus-visible:outline-accent"
            >
              <option value="">All families</option>
              {families.map((name) => (
                <option key={name}>{name}</option>
              ))}
            </select>
          </label>
        </div>

        <p role="status" className="sr-only">
          {visible.length === 1 ? '1 matching skill' : `${visible.length} matching skills`}
        </p>
        {visible.length ? (
          <ul className="grid list-none gap-3">
            {visible.map((skill) => (
              <li key={`${skill.id}@${skill.version}`}>
                <SkillDetails skill={skill} />
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-sm text-foreground-muted">No skills match your search.</p>
        )}
      </div>
    </div>
  );
}

function SkillDetails({ skill }: { skill: Skill }) {
  const sections = [
    { title: 'Inputs', items: skill.input },
    { title: 'Workflow', items: skill.instructions },
    { title: 'Output', items: skill.output },
    { title: 'Evidence rules', items: skill.evidence },
  ];
  return (
    <details className="rounded-lg border border-border bg-surface-muted">
      <summary className="cursor-pointer rounded-lg px-4 py-3 font-medium focus-visible:outline-accent">
        {skill.title}
        <span className="ml-2 text-sm font-normal text-foreground-muted">
          {skill.family} · Version {skill.version}
        </span>
      </summary>
      <div className="grid gap-4 border-t border-border px-4 py-3 text-sm sm:grid-cols-2">
        <div className="space-y-2 sm:col-span-2">
          <p>{skill.example}</p>
          <p>
            To use this version, start your message with{' '}
            <code className="break-all text-accent">{`/skill ${skill.id}@${skill.version}`}</code>{' '}
            and add your task.
          </p>
        </div>
        {sections.map(({ title, items }) => (
          <div key={title}>
            <h2 className="font-semibold">{title}</h2>
            <ul className="list-disc space-y-1 pl-5">
              {items.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          </div>
        ))}
        <div className="sm:col-span-2">
          <h2 className="font-semibold">Required tools</h2>
          <ul className="flex flex-wrap gap-2 pt-1">
            {skill.required_tools.map((tool) => (
              <li key={tool}>
                <code className="rounded border border-border bg-surface px-2 py-0.5">{tool}</code>
              </li>
            ))}
          </ul>
        </div>
      </div>
    </details>
  );
}
