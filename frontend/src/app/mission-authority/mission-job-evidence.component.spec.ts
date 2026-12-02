import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { AuthService } from '../services/auth.service';
import { MissionJobEvidenceComponent } from './mission-job-evidence.component';

const decision = {
  schema_version: 1,
  state: 'succeeded',
  source: 'native_worker',
  actor_id: null,
  proposal_actor_id: 7,
  approving_actor_id: 18,
  proposal_sha256: 'proposal',
  approval_sha256: 'approval',
  attempt: 1,
  runtime_reserved_seconds: 30,
  elapsed_since_submission_ms: 122,
  result_sha256: 'confirmed-result',
  findings: ['native_development_candidate_published'],
};
const receipt = {
  id: 'job-a',
  project_id: 'pr-a',
  specification: { mission_authority: { grant_id: 'grant-a' } },
  events: [
    { event_type: 'mission_reserved', revision: 2, detail: { reserved: true } },
    {
      revision: 4,
      created_at: '2026-10-02T11:00:00Z',
      event_type: 'succeeded',
      detail: { decision },
    },
  ],
};
const base = '/api/jobs/job-a/?project_id=pr-a';

describe('Mission job decision evidence', () => {
  let http: HttpTestingController;
  let fixture: ComponentFixture<MissionJobEvidenceComponent>;
  let view: MissionJobEvidenceComponent;
  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: AuthService, useValue: { apiRoot: '/api/' } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(MissionJobEvidenceComponent);
    view = fixture.componentInstance;
    view.jobId = 'job-a';
    view.projectId = 'pr-a';
    view.grantId = 'grant-a';
    view.revision = 4;
    view.ngOnChanges();
  });
  afterEach(() => {
    view.ngOnDestroy();
    http.verify();
  });
  it('shows recorded state, authority, findings and resource units for the selected job', () => {
    http.expectOne(base).flush(receipt);
    fixture.detectChanges();
    const text = fixture.nativeElement.textContent;
    for (const expected of [
      'succeeded',
      'Account 7',
      'Account 18',
      'confirmed-result',
      '122 ms',
      '30 seconds',
      'Development candidate published',
    ])
      expect(text).toContain(expected);
    expect(view.evidence?.length).toBe(1);
  });
  it('cancels old reads and clears visible evidence on project changes', () => {
    const stale = http.expectOne(base);
    view.projectId = 'pr-b';
    view.ngOnChanges();
    expect(stale.cancelled).toBeTrue();
    http.expectOne('/api/jobs/job-a/?project_id=pr-b').flush(receipt);
    expect(view.error).toContain('does not match');
    expect(view.evidence).toBeUndefined();
  });
  it('shows historical gaps and removes a previously displayed receipt on access failure', () => {
    http.expectOne(base).flush({ ...receipt, events: [receipt.events[0]] });
    fixture.detectChanges();
    expect(fixture.nativeElement.textContent).toContain('no supported decision records');
    view.load();
    http.expectOne(base).flush({}, { status: 403, statusText: 'Forbidden' });
    expect(view.error).toContain('Check project access');
    expect(view.evidence).toBeUndefined();
  });
});
