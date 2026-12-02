import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { AuthService } from '../services/auth.service';
import { HistoryEvent, MissionHistoryComponent } from './mission-history.component';

const mission = '1f5e0af3-ba29-42ce-b885-e8a73278a995',
  project = 'project-a';
const root = '/api/projects/' + project + '/mission-contracts/' + mission + '/history/';
const original: HistoryEvent = {
  project_id: project,
  mission_version_id: mission,
  event_id: 'authority:first',
  event_sha256: 'a'.repeat(64),
  kind: 'grant',
  operation: 'propose',
  outcome: 'pending',
  stage: 'modeling',
  executor: 'browser_session',
  actor_id: 7,
  verifier_id: null,
  source_sha256: 'b'.repeat(64),
  recorded_at: '2026-12-01T16:00:00Z',
  evidence: { dataset_sha256: 'c'.repeat(64) },
  details: { grant_id: 'one', alternatives_count: 1 },
  provenance: 'recorded',
};
const second: HistoryEvent = {
  ...original,
  event_id: 'job:second',
  event_sha256: 'd'.repeat(64),
  kind: 'job',
  operation: 'succeeded',
  outcome: 'succeeded',
  executor: 'native_worker',
  actor_id: null,
  verifier_id: 8,
};
function page(events: HistoryEvent[], next_cursor: string, has_more = false, can_correct = true) {
  return { events, next_cursor, has_more, can_correct, mission_version_id: mission };
}
describe('Mission decision history', () => {
  let fixture: ComponentFixture<MissionHistoryComponent>,
    view: MissionHistoryComponent,
    http: HttpTestingController;
  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: AuthService, useValue: { apiRoot: '/api/' } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(MissionHistoryComponent);
    view = fixture.componentInstance;
    view.missionId = mission;
    view.projectId = project;
    view.show();
  });
  afterEach(() => {
    fixture.destroy();
    http.verify();
  });
  function read(cursor = '') {
    const req = http.expectOne(
      (r) => r.method === 'GET' && r.url === root && r.params.get('cursor') === (cursor || null),
    );
    expect(req.request.params.get('limit')).toBe('10');
    expect(req.request.transferCache).toBe(false);
    return req;
  }
  it('shows allowed evidence, bounded pages and appended events after reconnect', () => {
    const event = {
      ...original,
      details: { ...original.details, rationale: 'sensitive raw note' },
      evidence: { ...original.evidence, raw: 'hidden location' },
    };
    read().flush(page([event], 'after-first', true));
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('Training proposed');
    expect(fixture.nativeElement.textContent).toContain('Alternatives recorded');
    expect(fixture.nativeElement.textContent).not.toContain('sensitive raw note');
    expect(fixture.nativeElement.textContent).not.toContain('hidden location');
    expect(view.replayLink).toBe('/home?project_id=project-a&mission_history=' + mission);
    view.read('next');
    read('after-first').flush(page([second], 'tail'));
    expect(view.previous).toEqual(['']);
    view.reconnect();
    read('tail').flush(page([], 'tail'));
    expect(view.page?.events).toEqual([second]);
    view.read('previous');
    read().flush(page([original], 'after-first', true));
    expect(view.previous).toEqual([]);
    expect(view.page?.events).toEqual([original]);
  });
  it('removes private evidence from a cached page and checks current access before restoring it', () => {
    read().flush(page([original], 'tail'));
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('Training proposed');
    view.chooseTarget(original);
    view.replacement = 'exploratory_only';
    view.submitCorrection();
    const interrupted = http.expectOne(root);
    view.suspend(new PageTransitionEvent('pagehide', { persisted: true }));
    expect(interrupted.cancelled).toBeTrue();
    expect(view.pending).toBeUndefined();
    expect(fixture.nativeElement.textContent).not.toContain('Training proposed');
    view.restore(new PageTransitionEvent('pageshow', { persisted: true }));
    read().flush({}, { status: 403, statusText: 'Forbidden' });
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('unavailable with your current access');
    expect(view.page).toBeUndefined();
  });
  it('revokes displayed evidence on scope errors, invalid cursor, and wrong project', () => {
    read().flush(page([original], 'tail'));
    view.chooseTarget(original);
    view.read('next');
    read('tail').flush({}, { status: 409, statusText: 'Conflict' });
    expect(view.page).toBeUndefined();
    expect(view.target).toBeUndefined();
    expect(view.cursor).toBe('');
    view.read('first');
    read().flush(page([{ ...original, project_id: 'foreign' }], 'unexpected'));
    expect(view.page).toBeUndefined();
    expect(view.error).toContain('could not be verified');
    view.read('first');
    read().flush(page([original], 'tail'));
    view.reconnect();
    read('tail').flush({}, { status: 403, statusText: 'Forbidden' });
    expect(view.page).toBeUndefined();
    expect(view.error).toContain('access');
  });
  it('keeps corrections attributable to the displayed target and evidence across pages and a lost reply', () => {
    read().flush(page([original], 'first', true));
    view.chooseTarget(original);
    view.replacement = 'reference_corrected';
    view.submitCorrection();
    http.expectNone((r) => r.method === 'POST');
    view.read('next');
    read('first').flush(page([second], 'tail'));
    view.supporting = second;
    view.submitCorrection();
    const write = http.expectOne(root);
    const body = write.request.body;
    expect(body).toEqual({
      request_id: jasmine.any(String),
      target_event_id: original.event_id,
      target_sha256: original.event_sha256,
      aspect: 'evidence_reference',
      replacement: 'reference_corrected',
      evidence_event_id: second.event_id,
      evidence_sha256: second.event_sha256,
    });
    write.flush({}, { status: 503, statusText: 'Unavailable' });
    expect(view.error).toContain('Retry the same correction');
    view.read('first');
    http.expectNone((r) => r.method === 'GET');
    view.send();
    const retry = http.expectOne(root);
    expect(retry.request.body).toEqual(body);
    const correction: HistoryEvent = {
      ...original,
      event_id: 'authority:correction',
      kind: 'correction',
      operation: 'append_correction',
      details: body,
    };
    retry.flush({ event: correction, replayed: true });
    read('first').flush(page([second, correction], 'new-tail'));
    expect(view.notice).toContain('Correction recorded');
    expect(view.target).toBeUndefined();
  });
  it('clears draft annotations when permission changes or the project switches', () => {
    read().flush(page([original], 'tail'));
    view.chooseTarget(original);
    view.replacement = 'exploratory_only';
    view.reconnect();
    read('tail').flush(page([], 'tail', false, false));
    expect(view.target).toBeUndefined();
    view.chooseTarget(original);
    expect(view.target).toBeUndefined();
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).not.toContain('Correct this record');
    view.read('current');
    const stale = read();
    view.projectId = 'project-b';
    view.ngOnChanges();
    expect(stale.cancelled).toBeTrue();
    expect(view.page).toBeUndefined();
    expect(view.open).toBeFalse();
  });
});
