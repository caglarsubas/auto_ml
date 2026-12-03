import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { SimpleChange } from '@angular/core';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { AuthService } from '../services/auth.service';
import { ActionRule, AuthorityVersion } from './mission-contracts';
import { MissionGrantsComponent } from './mission-grants.component';

const grantsUrl = '/api/projects/project/mission-contracts/mission/grants/';
const jobsUrl = '/api/jobs/datasets/7/?project_id=project';
const rule: ActionRule = {
  stage: 'modeling',
  action: 'train',
  tool: 'native_training',
  mode: 'hitl',
  partitions: ['development'],
  oversight_roles: ['reviewer'],
  required_checks: [],
  response_deadline_seconds: 600,
  independent_oversight: true,
  on_unavailable: 'block',
  escalate_to: 'admin',
  origins: {},
};
const mission: AuthorityVersion = {
  version_id: 'mission',
  sha256: 'doc',
  resolution_sha256: 'resolved',
  receipt_sha256: 'saved',
  document: {
    dataset_id: 7,
    dataset_sha256: 'dataset',
    prediction_contract_sha256: 'prediction',
    training_sha256: 'plan',
  },
  effective_rules: [rule],
  limits: { max_actions: 4, max_runtime_seconds: 120, max_parallel_jobs: 1 },
  limit_origins: {
    max_actions: 'mission',
    max_runtime_seconds: 'mission',
    max_parallel_jobs: 'mission',
  },
  policy_versions: {},
  data_binding: { training_options: { features: ['x'], data_role: 'development_only' } },
};
const grant = {
  grant_id: 'grant',
  grant_type: 'exact',
  status: 'pending',
  reason: '',
  issued_to_actor_id: 1,
  approved_by_actor_id: null,
  mission_receipt_sha256: 'saved',
  proposal_sha256: 'proposal',
  receipt_sha256: 'event',
  grant_sha256: null,
  exact_job_id: 'one-job',
  max_uses: 1,
  used: 0,
  remaining_uses: 1,
  runtime_seconds: 120,
  respond_by: '2026-01-02T13:00:00Z',
  expires_at: '2026-01-02T13:00:00Z',
  supervision_until: null,
  can_approve: false,
  can_check_in: false,
  can_revoke: true,
  can_execute: false,
  jobs: [],
};
const directory = { mission_version_id: 'mission', can_propose: true, reason: '', grants: [grant] };

describe('Mission execution authority', () => {
  let http: HttpTestingController;
  let component: MissionGrantsComponent;
  let fixture: ComponentFixture<MissionGrantsComponent>;
  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: AuthService, useValue: { apiRoot: '/api/' } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(MissionGrantsComponent);
    component = fixture.componentInstance;
    component.projectId = 'project';
    component.mission = mission;
    component.rule = rule;
    component.ngOnChanges({ mission: new SimpleChange(undefined, mission, true) });
  });
  afterEach(() => {
    component.ngOnDestroy();
    http.verify();
  });

  it('keeps an uncertain bounded proposal bound to the same expiry, scope and request', () => {
    http.expectOne(grantsUrl).flush(directory);
    component.type = 'bounded';
    component.rationale = 'Check variability';
    component.expectedEffect = 'Produce a fit';
    component.alternativesText = 'Defer the experiment';
    component.uses = 5;
    component.propose();
    http.expectNone(grantsUrl);
    component.uses = 2;
    component.propose();
    const first = http.expectOne(grantsUrl);
    expect(first.request.body).toEqual({
      operation: 'propose',
      request_id: jasmine.any(String),
      mission_receipt_sha256: 'saved',
      grant_type: 'bounded',
      proposal_context: {
        rationale: 'Check variability',
        expected_effect: 'Produce a fit',
        alternatives: ['Defer the experiment'],
      },
      max_uses: 2,
      expires_at: jasmine.any(String),
    });
    first.flush({}, { status: 503, statusText: 'Unavailable' });
    component.uses = 3;
    component.rationale = 'Changed after uncertain response';
    component.propose();
    component.refresh(true);
    http.expectNone(grantsUrl);
    component.retry();
    const retry = http.expectOne(grantsUrl);
    expect(retry.request.body).toEqual(first.request.body);
    retry.flush({ grant_id: 'grant', replayed: true });
    http.expectOne(grantsUrl).flush(directory);
    expect(component.grant?.grant_id).toBe('grant');
    expect(component.pending).toBeUndefined();
  });

  it('keeps the requested source ID and keyboard focus through older grant pages', async () => {
    component.inspectSource('older-source');
    http.expectOne(grantsUrl).flush({ ...directory, next_cursor: 'older' });
    fixture.detectChanges();
    expect(component.grant).toBeUndefined();
    expect(fixture.nativeElement.textContent).toContain('Looking for proposal older-source');
    const older = document.activeElement as HTMLButtonElement;
    expect(older.textContent).toContain('Older grants');
    older.click();
    http.expectOne(grantsUrl + '?before=older').flush({
      ...directory,
      grants: [grant, { ...grant, grant_id: 'older-source' }],
    });
    await fixture.whenStable();
    const control = fixture.nativeElement.querySelector('#mission-grant-id') as HTMLSelectElement;
    expect(control.value).toBe('older-source');
    expect(document.activeElement).toBe(control);
    expect(component.sourceId).toBe('');
  });

  it('requires an explicit rationale and effect; keeps absent alternatives empty', () => {
    http.expectOne(grantsUrl).flush(directory);
    component.rationale = '   ';
    component.expectedEffect = 'Produce a reproducible fit.';
    expect(component.validProposal).toBeFalse();
    component.rationale = 'Assess the approved folds.';
    component.alternativesText = '1\n2\n3\n4\n5\n6';
    expect(component.validProposal).toBeFalse();
    component.alternativesText = 'a'.repeat(501);
    expect(component.validProposal).toBeFalse();
    component.alternativesText = '';
    component.propose();
    const proposed = http.expectOne(grantsUrl);
    expect(proposed.request.body.proposal_context).toEqual({
      rationale: component.rationale,
      expected_effect: component.expectedEffect,
      alternatives: [],
    });
    proposed.flush(
      { error: 'Current authority changed.' },
      { status: 409, statusText: 'Conflict' },
    );
  });

  for (const action of ['reject', 'abandon'] as const) {
    it('binds ' + action + ' and the reason to the exact visible proposal', () => {
      const allowed = {
        ...grant,
        can_reject: action === 'reject',
        can_abandon: action === 'abandon',
        can_approve: action === 'reject',
      };
      http.expectOne(grantsUrl).flush({ ...directory, grants: [allowed] });
      component.decisionReason = '   ';
      component.decide(action);
      http.expectNone(grantsUrl);
      component.decisionReason = 'Scope needs review.';
      component.decide(action === 'reject' ? 'abandon' : 'reject');
      http.expectNone(grantsUrl);
      component.decide(action);
      const request = http.expectOne(grantsUrl);
      expect(request.request.body).toEqual({
        operation: action,
        expected_receipt_sha256: grant.receipt_sha256,
        request_id: jasmine.any(String),
        grant_id: grant.grant_id,
        decision_rationale: 'Scope needs review.',
      });
      request.flush({ grant_id: grant.grant_id });
      http.expectOne(grantsUrl).flush({
        ...directory,
        grants: [
          {
            ...grant,
            operation: action,
            publication_authority: { actor_id: 9 },
            status: action === 'reject' ? 'rejected' : 'abandoned',
            decision_rationale: 'Scope needs review.',
            can_revoke: false,
          },
        ],
      });
      fixture.detectChanges();
      expect(fixture.nativeElement.textContent).toContain('Scope needs review.');
      expect(fixture.nativeElement.textContent).toContain('account 9');
      expect(component.decisionReason).toBe('');
    });
  }

  it('authorizes only the reviewed event and clears the confirmation after a new receipt', () => {
    const pending = { ...grant, can_approve: true };
    http.expectOne(grantsUrl).flush({ ...directory, grants: [pending] });
    component.decide('approve');
    http.expectNone(grantsUrl);
    component.confirmed = true;
    component.refresh(true);
    http
      .expectOne(grantsUrl)
      .flush({ ...directory, grants: [{ ...pending, receipt_sha256: 'updated' }] });
    expect(component.confirmed).toBeFalse();
    component.decide('approve');
    http.expectNone(grantsUrl);
    component.confirmed = true;
    component.decide('approve');
    const decision = http.expectOne(grantsUrl);
    expect(decision.request.body.expected_receipt_sha256).toBe('updated');
    decision.flush({ error: 'The grant changed.' }, { status: 409, statusText: 'Conflict' });
    expect(component.error).toContain('The grant changed');
    expect(component.grant).toBeUndefined();
  });

  it('accepts a parent from another grant by UUID and requires a complete identifier', () => {
    http.expectOne(grantsUrl).flush({
      ...directory,
      grants: [{ ...grant, status: 'approved', can_execute: true, grant_sha256: 'approval' }],
    });
    component.parentJob = 'invalid';
    component.execute();
    http.expectNone(jobsUrl);
    const parent = '09741579-baf6-429e-90f5-08289afadbaa';
    component.parentJob = parent;
    component.execute();
    const admission = http.expectOne(jobsUrl);
    expect(admission.request.body.mission_authority).toEqual({
      grant_id: 'grant',
      grant_sha256: 'approval',
      parent_job_id: parent,
    });
    admission.flush({ id: 'one-job' });
    http.expectOne(grantsUrl).flush(directory);
    expect(component.parentJob).toBe('');
  });

  it('uses the approved grant digest and retries the exact server-reserved job identity', () => {
    http.expectOne(grantsUrl).flush({
      ...directory,
      grants: [{ ...grant, status: 'approved', can_execute: true, grant_sha256: 'approval' }],
    });
    component.execute();
    const first = http.expectOne(jobsUrl);
    expect(first.request.body).toEqual({
      features: ['x'],
      data_role: 'development_only',
      kind: 'native_numeric_training_search_v1',
      request_id: 'one-job',
      input_sha256: 'dataset',
      training_sha256: 'plan',
      mission_authority: { grant_id: 'grant', grant_sha256: 'approval' },
    });
    first.flush({}, { status: 502, statusText: 'Upstream unavailable' });
    component.execute();
    http.expectNone(jobsUrl);
    component.retry();
    const retry = http.expectOne(jobsUrl);
    expect(retry.request.body).toEqual(first.request.body);
    retry.flush({ id: 'one-job' });
    http.expectOne(grantsUrl).flush(directory);
    expect(component.notice).toContain('one-job');
  });

  for (const quiet of [true, false]) {
    it(`accepts an enabled action during a ${quiet ? 'background' : 'manual'} status read`, () => {
      http.expectOne(grantsUrl).flush({
        ...directory,
        grants: [{ ...grant, status: 'approved', can_execute: true, grant_sha256: 'approval' }],
      });
      component.refresh(quiet);
      const priorRead = http.expectOne(grantsUrl);
      expect(component.busy).toBeFalse();
      component.execute();
      expect(priorRead.cancelled).toBeTrue();
      const admission = http.expectOne(jobsUrl);
      expect(admission.request.body.request_id).toBe('one-job');
      admission.flush({ id: 'one-job' });
      expect(component.grant).toBeUndefined();
      component.execute();
      http.expectNone(jobsUrl);
      http.expectOne(grantsUrl).flush(directory);
    });
  }

  it('renders the reservation-integrity reason and removes the launch control when authority cannot be verified', () => {
    const reason = 'The mission reservation history could not be verified.';
    http.expectOne(grantsUrl).flush({
      ...directory,
      grants: [
        { ...grant, status: 'approved', grant_sha256: 'approval', reason, can_execute: false },
      ],
    });
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain(reason);
    const buttons = Array.from<HTMLButtonElement>(fixture.nativeElement.querySelectorAll('button'));
    expect(
      buttons.some((button) => button.textContent?.includes('Queue training under this grant')),
    ).toBeFalse();
    component.execute();
    http.expectNone(jobsUrl);
  });

  it('keeps a historical mission without frozen training options inspect-only', () => {
    component.mission = { ...mission, data_binding: undefined };
    http.expectOne(grantsUrl).flush({
      ...directory,
      can_propose: false,
      grants: [{ ...grant, can_execute: true, grant_sha256: 'old-approval' }],
    });
    component.execute();
    expect(component.options).toBeUndefined();
    http.expectNone(jobsUrl);
  });

  it('keeps historical grants reachable and cancels old reads when the project changes', () => {
    http.expectOne(grantsUrl).flush({ ...directory, next_cursor: 'older' });
    component.changePage('older');
    http
      .expectOne(grantsUrl + '?before=older')
      .flush({ ...directory, grants: [{ ...grant, grant_id: 'previous' }] });
    expect(component.grant?.grant_id).toBe('previous');
    component.refresh(true);
    const old = http.expectOne(grantsUrl + '?before=older');
    component.refresh(true);
    expect(old.cancelled).toBeFalse();
    component.projectId = 'new-project';
    component.ngOnChanges({ projectId: new SimpleChange('project', 'new-project', false) });
    expect(old.cancelled).toBeTrue();
    expect(component.cursor).toBe('');
    expect(component.grant).toBeUndefined();
    http
      .expectOne(grantsUrl.replace('/projects/project/', '/projects/new-project/'))
      .flush({}, { status: 403, statusText: 'Forbidden' });
    expect(component.directory).toBeUndefined();
    expect(component.error).toContain('could not be verified');
  });
});
