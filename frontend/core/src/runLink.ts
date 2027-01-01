export type InteractiveRole = 'manager' | 'executor' | 'auditor';

export interface RunDeepLink {
  present: boolean;
  runId: string;
  interactive: boolean;
  attemptId: string;
  role: InteractiveRole;
  error: string;
}

const VALID_ROLES = new Set<InteractiveRole>(['manager', 'executor', 'auditor']);

function validId(value: string): boolean {
  return Boolean(value)
    && value.length <= 128
    && value !== '.'
    && value !== '..'
    && !value.includes('/')
    && !value.includes('\\')
    && !Array.from(value).some((char) => char.charCodeAt(0) < 0x20 || char.charCodeAt(0) === 0x7f);
}

function invalid(error: string): RunDeepLink {
  return { present: true, runId: '', interactive: false, attemptId: '', role: 'executor', error };
}

export function parseRunDeepLink(search: string): RunDeepLink {
  const params = new URLSearchParams(search);
  const present = ['run', 'interactive', 'attempt', 'role'].some((key) => params.has(key));
  const runValues = params.getAll('run');
  if (runValues.length > 1) return invalid('Only one run may be selected.');
  if (!runValues.length) {
    if (present) return invalid('An interactive projection requires exactly one run.');
    return { present: false, runId: '', interactive: false, attemptId: '', role: 'executor', error: '' };
  }

  const runId = runValues[0].trim();
  if (!validId(runId)) return invalid('The requested run identifier is invalid.');
  const interactive = params.get('interactive') === '1';
  const attemptId = (params.get('attempt') || '').trim();
  if (attemptId && !validId(attemptId)) return invalid('The requested attempt identifier is invalid.');
  const role = (params.get('role') || 'executor').trim() as InteractiveRole;
  if (!VALID_ROLES.has(role)) return invalid('The requested role is invalid.');
  if (params.getAll('interactive').length > 1 || params.getAll('attempt').length > 1 || params.getAll('role').length > 1) {
    return invalid('Duplicate deep-link parameters are not allowed.');
  }
  return { present: true, runId, interactive, attemptId, role, error: '' };
}

export function currentRunDeepLink(): RunDeepLink {
  return parseRunDeepLink(window.location.search);
}

export function interactiveQuery(link: RunDeepLink): URLSearchParams | null {
  if (!link.interactive || !link.runId || link.error) return null;
  const query = new URLSearchParams({ interactive: '1', role: link.role });
  if (link.attemptId) query.set('attempt', link.attemptId);
  return query;
}

export function shouldAutoSelectRun(link: RunDeepLink, selectedRunId: string): boolean {
  return !link.present && !selectedRunId;
}
