/**
 * CodeRunInspector state coverage (#232). The inspector must render code +
 * stdout/stderr + exit/duration + artifact links for a succeeded run (AC-1);
 * show a live status + streamed output while running; surface a failed / timeout /
 * killed run's stderr and a denied run's refusal distinctly — never a blank pane
 * (AC-2); and keep long output inside its own scroll container (AC-3).
 */
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { CodeRunInspector } from './CodeRunInspector';
import type { CodeRunView } from '../model/view';

function view(over: Partial<CodeRunView> = {}): CodeRunView {
  return {
    runId: 'run-1',
    status: 'succeeded',
    code: 'print("hello world")',
    stdout: 'hello world\n',
    stderr: '',
    exitCode: 0,
    durationMs: 820,
    resourceUsage: { peak_memory_bytes: 2048, cpu_time_ms: 40, max_pids: 2, output_bytes: 12 },
    artifactIds: [],
    imageDigest: null,
    sandboxSessionId: null,
    sandboxGeneration: null,
    requestedPackages: [],
    createdAt: '2026-07-02T00:00:00Z',
    startedAt: null,
    finishedAt: null,
    streaming: false,
    ...over,
  };
}

describe('CodeRunInspector', () => {
  it('renders code + stdout + exit + duration + resource usage for a succeeded run (AC-1)', () => {
    render(<CodeRunInspector view={view()} />);
    // Code is rendered through the markdown/highlight pipeline (a real code block).
    expect(screen.getByText(/print/)).toBeInTheDocument();
    // stdout output pane.
    const stdout = screen.getByLabelText('stdout output');
    expect(within(stdout).getByText(/hello world/)).toBeInTheDocument();
    // Exit + duration + status.
    expect(screen.getByText('Succeeded')).toBeInTheDocument();
    expect(screen.getByText('820ms')).toBeInTheDocument();
    expect(screen.getByText('2.0 KB')).toBeInTheDocument();
  });

  it('links produced artifacts when a resolver is given (AC-1)', () => {
    render(
      <CodeRunInspector
        view={view({ artifactIds: ['aaaaaaaa-1111-2222-3333-444444444444'] })}
        resolveArtifactHref={(id) => `/artifacts/${id}`}
      />,
    );
    const link = screen.getByRole('link', { name: /open output file/i });
    expect(link).toHaveAttribute('href', '/artifacts/aaaaaaaa-1111-2222-3333-444444444444');
  });

  it('shows artifacts as inert chips (still surfaced) when no resolver is given', () => {
    render(<CodeRunInspector view={view({ artifactIds: ['aaaaaaaa-1111'] })} />);
    expect(screen.getByLabelText('Produced artifacts')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /open output file/i })).not.toBeInTheDocument();
  });

  it('distinguishes verified no output from legacy unknown capture', () => {
    const { rerender } = render(<CodeRunInspector view={view()} />);
    expect(screen.getByText('Output capture is unknown for this run.')).toBeInTheDocument();
    expect(screen.queryByText('No output files were produced.')).not.toBeInTheDocument();
    rerender(<CodeRunInspector view={view({ outputCaptureStatus: 'complete' })} />);
    expect(screen.getByText('No output files were produced.')).toBeInTheDocument();
  });

  it('shows partial capture and links only committed artifact IDs', () => {
    render(
      <CodeRunInspector
        view={view({ outputCaptureStatus: 'partial', artifactIds: ['run-1', 'file-exact'] })}
        resolveArtifactHref={(id) => `/artifacts?artifact=${id}`}
      />,
    );
    expect(screen.getByText(/some output files could not be captured/i)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open output file file-exact' })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Open output file run-1' })).not.toBeInTheDocument();
  });

  it('does not offer links for failed or unattempted capture', () => {
    const { rerender } = render(
      <CodeRunInspector
        view={view({ outputCaptureStatus: 'failed', artifactIds: ['unconfirmed-file'] })}
        resolveArtifactHref={(id) => `/artifacts?artifact=${id}`}
      />,
    );
    expect(
      screen.getByText('Output file capture failed. No files were saved.'),
    ).toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
    rerender(<CodeRunInspector view={view({ outputCaptureStatus: 'not_attempted' })} />);
    expect(screen.getByText('Output files were not collected.')).toBeInTheDocument();
  });

  it('shows a live status + streamed output while running (AC-1)', () => {
    render(
      <CodeRunInspector
        view={view({
          status: 'running',
          code: null,
          stdout: 'partial…',
          exitCode: null,
          durationMs: null,
          resourceUsage: null,
          streaming: true,
        })}
      />,
    );
    expect(screen.getByText('Running')).toBeInTheDocument();
    expect(screen.getByText(/Running code…/)).toBeInTheDocument();
    const stdout = screen.getByLabelText('stdout output');
    expect(within(stdout).getByText(/partial/)).toBeInTheDocument();
    // A live output pane is a polite log region so a screen reader hears new bytes.
    expect(stdout).toHaveAttribute('role', 'log');
  });

  it('shows the reusable generation, package requirements, and explicit cancel recovery', () => {
    const onCancel = vi.fn();
    render(
      <CodeRunInspector
        view={view({
          status: 'running',
          streaming: true,
          sandboxSessionId: 'sandbox-1',
          sandboxGeneration: 4,
          requestedPackages: ['numpy==2.1.0'],
        })}
        onCancel={onCancel}
      />,
    );

    expect(screen.getByText(/generation 4.*root inside container.*offline/i)).toBeInTheDocument();
    expect(screen.getByText('numpy==2.1.0')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /cancel execution/i }));
    expect(onCancel).toHaveBeenCalledOnce();
  });

  it('surfaces a FAILED run’s stderr tail prominently — not a blank pane (AC-2)', () => {
    render(
      <CodeRunInspector
        view={view({
          status: 'failed',
          exitCode: 1,
          stdout: '',
          stderr: 'Traceback…\nZeroDivisionError',
        })}
      />,
    );
    const alert = screen.getByRole('alert');
    expect(within(alert).getByText(/Code run failed/i)).toBeInTheDocument();
    expect(within(alert).getByText(/ZeroDivisionError/)).toBeInTheDocument();
  });

  it('surfaces a TIMEOUT run distinctly (AC-2)', () => {
    render(
      <CodeRunInspector
        view={view({ status: 'timeout', exitCode: null, stderr: 'killed by watchdog' })}
      />,
    );
    const alert = screen.getByRole('alert');
    expect(within(alert).getByText(/timed out/i)).toBeInTheDocument();
  });

  it('surfaces a DENIED run as a policy refusal, not a stderr dump (AC-2)', () => {
    render(
      <CodeRunInspector
        view={view({ status: 'denied', exitCode: null, stdout: '', stderr: '' })}
      />,
    );
    const alert = screen.getByRole('alert');
    expect(within(alert).getByText(/not allowed/i)).toBeInTheDocument();
    expect(screen.getByText('Denied')).toBeInTheDocument();
  });

  it('keeps long output inside its own scroll container (AC-3)', () => {
    const long = Array.from({ length: 500 }, (_, i) => `line ${i} ${'x'.repeat(200)}`).join('\n');
    render(<CodeRunInspector view={view({ stdout: long })} />);
    const stdout = screen.getByLabelText('stdout output');
    // The pane wraps + scrolls (overflow-auto + whitespace-pre-wrap) so the huge
    // output never forces whole-page scroll or breaks layout.
    expect(stdout.className).toMatch(/overflow-auto/);
    expect(stdout.className).toMatch(/whitespace-pre-wrap/);
    expect(stdout).toHaveTextContent(/line 499/);
  });

  it('renders a reproducibility line when an image digest is present (E3-7)', () => {
    render(<CodeRunInspector view={view({ imageDigest: 'sha256:deadbeef' })} />);
    expect(screen.getByText(/Reproducible/)).toBeInTheDocument();
    expect(screen.getByText('sha256:deadbeef')).toBeInTheDocument();
  });

  it('never renders a raw <script> from the code through the sanitizer', () => {
    // The code goes through rehype-sanitize; a script tag in the source is inert
    // text inside the code block, never executed markup.
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const { container } = render(
      <CodeRunInspector view={view({ code: 'x = "<script>alert(1)</script>"' })} />,
    );
    expect(container.querySelector('script')).toBeNull();
    spy.mockRestore();
  });
});
