import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { AuthService } from '../services/auth.service';
import { Execution, MissionExecutionComponent } from './mission-execution.component';

const mission = 'e89675b9-cfe2-49a3-b769-b9134e14f851';
const endpoint = '/api/projects/private/mission-contracts/' + mission + '/execution/';
const effects = {
  queued: 0,
  running: 1,
  cancellation_requested: 0,
  cancelled: 0,
  published: 1,
  blocked: 0,
  failed: 0,
  started_unpublished: 1,
};
const working: Execution = {
  mission_version_id: mission,
  mission_receipt_sha256: 'a'.repeat(64),
  state: 'active',
  revision: 0,
  snapshot_sha256: 'b'.repeat(64),
  allowed_operations: ['pause', 'cancel'],
  budget: {
    actions_used: 2,
    max_actions: 4,
    active_jobs: 1,
    max_parallel_jobs: 2,
    reserved_seconds: 100,
    max_runtime_seconds: 200,
  },
  effects,
  jobs: [
    {
      job_id: 'job-first',
      parent_job_id: null,
      role: 'modeling',
      worker_id: null,
      state: 'succeeded',
      checkpoint: 'published',
      attempts: 1,
      reserved_seconds: 50,
    },
    {
      job_id: 'job-second',
      parent_job_id: 'job-first',
      role: 'modeling',
      worker_id: 'worker-second',
      state: 'running',
      checkpoint: 'fitting',
      attempts: 1,
      reserved_seconds: 50,
    },
  ],
  last_control: null,
};
describe('Mission execution', () => {
  let fixture: ComponentFixture<MissionExecutionComponent>,
    view: MissionExecutionComponent,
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
    fixture = TestBed.createComponent(MissionExecutionComponent);
    view = fixture.componentInstance;
    view.projectId = 'private';
    view.missionId = mission;
    view.missionReceipt = working.mission_receipt_sha256;
    fixture.detectChanges();
    http.expectNone(endpoint);
    view.toggle();
  });
  afterEach(() => {
    fixture.destroy();
    http.verify();
  });
  function read() {
    const req = http.expectOne({ method: 'GET', url: endpoint });
    expect(req.request.transferCache).toBe(false);
    return req;
  }
  function dom() {
    fixture.detectChanges();
    return fixture.nativeElement as HTMLElement;
  }
  it('shows shared limits and child worker checkpoints to a read-only reviewer', () => {
    read().flush({ ...working, allowed_operations: [] });
    expect(dom().textContent).toContain('Shared mission budget');
    const children = dom().querySelectorAll('li');
    expect(children[1].textContent).toContain('job-first');
    expect(children[1].textContent).toContain('worker-second');
    expect(children[1].textContent).toContain('fitting');
    expect(dom().textContent).not.toContain('Pause mission');
    view.review('cancel');
    view.confirm();
    http.expectNone(endpoint);
  });
  it('requires a fresh deliberate confirmation and returns focus after backing out', () => {
    read().flush(working);
    view.review('pause');
    expect(dom().querySelector('h5[tabindex="-1"]')).toBe(document.activeElement);
    http.expectNone(endpoint);
    expect(dom().textContent).toContain('Work already running can finish');
    view.discard();
    expect(document.activeElement).toBe(dom().querySelector('h4'));
    view.confirm();
    http.expectNone(endpoint);
  });
  it('recovers an uncertain cancellation by repeating its exact request and shows partial effects', () => {
    read().flush(working);
    view.review('cancel');
    view.confirm();
    const first = http.expectOne({ method: 'POST', url: endpoint });
    const body = first.request.body;
    expect(body).toEqual({
      operation: 'cancel',
      request_id: jasmine.any(String),
      expected_snapshot_sha256: working.snapshot_sha256,
    });
    first.flush({}, { status: 502, statusText: 'Connection interrupted' });
    expect(dom().textContent).toContain('Retry the same request');
    view.discard();
    view.review('pause');
    view.reconnect();
    http.expectNone(endpoint);
    view.confirm();
    const retry = http.expectOne({ method: 'POST', url: endpoint });
    expect(retry.request.body).toEqual(body);
    const last = {
      operation: 'cancel',
      request_id: body.request_id,
      version_id: body.request_id,
      expected_snapshot_sha256: working.snapshot_sha256,
      sequence: 1,
      previous_state: 'active',
      state: 'cancelled',
      recorded_at: '2026-12-02T12:00:00Z',
      receipt_sha256: 'c'.repeat(64),
      effects_before: effects,
      effects_after: { ...effects, running: 0, cancellation_requested: 1 },
    };
    retry.flush({
      ...working,
      state: 'cancelled',
      revision: 1,
      allowed_operations: [],
      last_control: last,
      receipt: last,
      replayed: true,
      effects: last.effects_after,
    });
    expect(view.draft).toBeUndefined();
    expect(dom().textContent).toContain('Last intervention');
    const table = Array.from(dom().querySelectorAll('table')).find(
      (t) => t.caption?.textContent?.trim() === 'Effects at intervention',
    );
    const cancelled = Array.from(table!.rows).find(
      (r) => r.cells[0].textContent === 'Cancellation requested',
    );
    expect(Array.from(cancelled!.cells).map((c) => c.textContent)).toEqual([
      'Cancellation requested',
      '0',
      '1',
    ]);
  });
  it('refreshes a stale snapshot and requires a new review before another intervention', () => {
    read().flush(working);
    view.review('pause');
    view.confirm();
    http
      .expectOne({ method: 'POST', url: endpoint })
      .flush({}, { status: 409, statusText: 'Conflict' });
    read().flush({
      ...working,
      state: 'paused',
      revision: 1,
      snapshot_sha256: 'e'.repeat(64),
      allowed_operations: ['resume', 'cancel'],
    });
    expect(dom().textContent).toContain('The mission changed');
    expect(view.draft).toBeUndefined();
    view.review('pause');
    expect(view.draft).toBeUndefined();
    view.review('resume');
    expect(view.draft?.expected_snapshot_sha256).toBe('e'.repeat(64));
  });
  it('does not accept a receipt for another request or execution data for another mission', () => {
    read().flush(working);
    view.review('pause');
    view.confirm();
    http.expectOne({ method: 'POST', url: endpoint }).flush({
      ...working,
      receipt: {
        operation: 'pause',
        version_id: 'other',
        request_id: 'other',
        receipt_sha256: 'c'.repeat(64),
      },
    });
    expect(view.uncertain).toBeTrue();
    expect(view.notice).toBe('');
    view.toggle();
    view.toggle();
    read().flush({ ...working, mission_version_id: 'other' });
    expect(view.snapshot).toBeUndefined();
    expect(dom().textContent).toContain('did not match');
  });
  it('clears private execution and intent before restoring a browser-cached page and checks access again', () => {
    read().flush(working);
    view.review('cancel');
    view.suspend({ persisted: true } as PageTransitionEvent);
    expect(dom().textContent).not.toContain('job-first');
    expect(view.draft).toBeUndefined();
    view.restore({ persisted: true } as PageTransitionEvent);
    read().flush({}, { status: 403, statusText: 'Forbidden' });
    expect(dom().textContent).toContain('unavailable to your current account');
    expect(view.snapshot).toBeUndefined();
    view.confirm();
    http.expectNone(endpoint);
  });
});
