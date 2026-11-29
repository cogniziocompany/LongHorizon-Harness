import assert from 'node:assert/strict';
import test from 'node:test';
import { conversationFor } from '../../web/src/App';
import { createRunFeedState, reduceRunFeed } from '../src/runFeed';
import type { Snapshot } from '../src/types';

const snapshot: Snapshot = {
  schema_version: 1,
  run: { id: 'interactive-office-ai-dev03', status: 'completed', log_dir: '/workspace/attempt-011', started_at: 1, finished_at: 2, final_response: 'final answer' },
  mission: { task: 'Build a text task report with tests', contract_path: '', plan_path: '', verified_state_path: '', report_path: '' },
  rounds: [
    { round_index: 1, plan_text: 'manager plan', final_response: 'final answer' },
    { round_index: 2, executor_output: 'Verified response' },
  ],
  active_round: null,
  active_role: null,
  events: [
    { schema_version: 1, event_id: 'evt-new', type: 'role_turn_done', ts: 2, run_id: 'interactive-office-ai-dev03', round: null, role: 'executor', status: null, payload: {}, legacy: {} },
    { schema_version: 1, event_id: 'round-1-manager.completed', type: 'round.manager.completed', ts: 1, run_id: 'interactive-office-ai-dev03', round: 1, role: 'manager', status: 'completed', payload: {}, legacy: {} },
    { schema_version: 1, event_id: 'round-1-final_response.completed', type: 'round.final_response.completed', ts: 2, run_id: 'interactive-office-ai-dev03', round: 1, role: 'final_response', status: 'completed', payload: {}, legacy: {} },
    { schema_version: 1, event_id: 'round-2-executor-completed', type: 'round.executor.completed', ts: 2, run_id: 'interactive-office-ai-dev03', round: 2, role: 'executor', status: 'completed', payload: {}, legacy: {} },
  ],
  approvals: [],
  operator_messages: [{ id: 'turn-question', text: 'Review the result', created_at: 1.5, status: 'applied' }],
  controls: { can_inject: false, can_abort: false, can_resume: false },
  diagnostics: { last_event_id: 'round-2-executor-completed', event_count: 4, warnings: [] },
};

const emptyArtifacts = {
  files: { scope: 'none' as const, totalFiles: 0, knownFiles: 0, shownFiles: 0, hiddenFiles: 0, additions: null, deletions: null, lineCountCoverage: 'unavailable' as const, items: [] },
  validations: { total: 0, shown: 0, hidden: 0, passed: 0, failed: 0, running: 0, unknown: 0, items: [] },
};

test('customer question sorts before its role reply without duplicate polling entries', () => {
  const first = conversationFor(snapshot, {}, null, emptyArtifacts, 'en');
  const second = conversationFor(snapshot, {}, null, emptyArtifacts, 'en');
  const ids = first.map((message) => message.id);
  assert.deepEqual(ids, second.map((message) => message.id));
  assert.ok(ids.indexOf('plan-1') < ids.indexOf('operator-turn-question'));
  assert.ok(ids.indexOf('operator-turn-question') < ids.indexOf('executor-2'));
  assert.equal(ids.filter((id) => id === 'operator-turn-question').length, 1);
  assert.equal(ids.filter((id) => id === 'executor-2').length, 1);
});


test('lightweight replay followed by full snapshot preserves IDs and chronology', () => {
  const replayed = reduceRunFeed(createRunFeedState('interactive-office-ai-dev03'), {
    type: 'replay',
    events: snapshot.events,
  });
  const merged = reduceRunFeed(replayed, { type: 'snapshot', snapshot });
  const messages = conversationFor(merged.snapshot, {}, null, emptyArtifacts, 'en');
  const ids = messages.map((message) => message.id);
  assert.ok(ids.indexOf('plan-1') < ids.indexOf('operator-turn-question'));
  assert.ok(ids.indexOf('operator-turn-question') < ids.indexOf('executor-2'));
  const eventIds = merged.events.map((event) => event.event_id);
  assert.equal(new Set(eventIds).size, eventIds.length);
});
