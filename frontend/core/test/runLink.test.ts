import assert from 'node:assert/strict';
import test from 'node:test';
import { interactiveQuery, parseRunDeepLink, shouldAutoSelectRun } from '../src/runLink';

test('native run deep link selects the exact run without interactive projection', () => {
  const result = parseRunDeepLink('?run=native-run-1');
  assert.equal(result.runId, 'native-run-1');
  assert.equal(result.interactive, false);
  assert.equal(result.error, '');
  assert.equal(interactiveQuery(result), null);
});

test('interactive deep link preserves run attempt and role in the projection query', () => {
  const result = parseRunDeepLink('?run=interactive-office-ai-dev03&interactive=1&attempt=attempt-011&role=auditor');
  assert.equal(result.runId, 'interactive-office-ai-dev03');
  assert.equal(result.attemptId, 'attempt-011');
  assert.equal(result.role, 'auditor');
  assert.equal(interactiveQuery(result)?.toString(), 'interactive=1&role=auditor&attempt=attempt-011');
});

test('duplicate run values are rejected instead of selecting one', () => {
  assert.match(parseRunDeepLink('?run=first&run=second').error, /Only one run/);
});

test('malformed identifiers and roles are rejected without a fallback run', () => {
  for (const search of ['?run=..', '?run=a/b', '?run=a%5Cb', '?run=', '?run=valid&attempt=..', '?run=valid&role=owner']) {
    const result = parseRunDeepLink(search);
    assert.equal(result.runId, '', search);
    assert.ok(result.error, search);
    assert.equal(result.present, true, search);
    assert.equal(shouldAutoSelectRun(result, ''), false, search);
  }
});

test('duplicate projection parameters are rejected', () => {
  assert.match(parseRunDeepLink('?run=valid&interactive=1&role=manager&role=executor').error, /Duplicate/);
});

test('an interactive projection without a run is malformed and cannot fall back', () => {
  const result = parseRunDeepLink('?interactive=1');
  assert.equal(result.runId, '');
  assert.equal(result.interactive, false);
  assert.ok(result.error);
  assert.equal(result.present, true);
  assert.equal(shouldAutoSelectRun(result, ''), false);
  assert.equal(interactiveQuery(result), null);
});

test('automatic selection happens only when no deep link was supplied and no run is selected', () => {
  assert.equal(shouldAutoSelectRun(parseRunDeepLink(''), ''), true);
  assert.equal(shouldAutoSelectRun(parseRunDeepLink(''), 'stored-run'), false);
  assert.equal(shouldAutoSelectRun(parseRunDeepLink('?run=native-run-1'), ''), false);
});
