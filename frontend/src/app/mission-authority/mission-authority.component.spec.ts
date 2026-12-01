import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { AuthService } from '../services/auth.service';
import { MissionAuthorityComponent } from './mission-authority.component';
import { TrainingMissionComponent } from './training-mission.component';

const url = '/api/projects/project-one/mission-contracts/';
const policy = {
  version_id: null,
  sha256: 'project-digest',
  document: {},
  policy_versions: {},
  effective_rules: [
    {
      stage: 'modeling',
      action: 'train',
      tool: 'native_training',
      mode: 'hotl',
      partitions: ['development'],
      oversight_roles: ['reviewer'],
      required_checks: ['prediction_contract'],
      independent_oversight: true,
      response_deadline_seconds: 100,
      on_unavailable: 'block',
      escalate_to: 'admin',
      origins: { mode: 'mandatory' },
    },
  ],
  limits: { max_actions: 4, max_parallel_jobs: 2, max_runtime_seconds: 100 },
  limit_origins: {
    max_actions: 'project',
    max_parallel_jobs: 'mandatory',
    max_runtime_seconds: 'installation',
  },
};
const directory = {
  installation_policy: { ...policy, sha256: 'installation-digest' },
  project_policy: policy,
  mission_specs: [{ version_id: 'old-mission' }],
};

describe('Mission contract workspace', () => {
  let http: HttpTestingController;
  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: AuthService, useValue: { apiRoot: '/api/' } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
  });
  afterEach(() => http.verify());

  it('drops the previous project and cancels requests when access changes', () => {
    const component = TestBed.createComponent(MissionAuthorityComponent).componentInstance;
    component.projectId = 'project-one';
    component.toggle();
    http.expectOne(url).flush(directory);
    expect(component.rule?.mode).toBe('hotl');
    component.selectVersion('old-mission');
    const outdated = http.expectOne(url + 'old-mission/');
    component.membershipRevision = 'new-revision';
    component.ngOnChanges();
    expect(outdated.cancelled).toBeTrue();
    expect(component.directory).toBeUndefined();
    expect(component.version).toBeUndefined();
    expect(component.rule).toBeUndefined();
    expect(component.open).toBeFalse();
  });

  it('shows a failed historical read without displaying an unrelated policy', () => {
    const component = TestBed.createComponent(MissionAuthorityComponent).componentInstance;
    component.projectId = 'project-one';
    component.toggle();
    http.expectOne(url).flush(directory);
    component.selectVersion('old-mission');
    http.expectOne(url + 'old-mission/').flush({}, { status: 404, statusText: 'Not found' });
    expect(component.version).toBeUndefined();
    expect(component.error).toContain('could not be loaded');
    component.selectVersion('installation');
    expect(component.error).toBe('');
    expect(component.version?.sha256).toBe('installation-digest');
  });

  it('can inspect an older saved version by UUID and rejects an unrelated policy record', () => {
    const component = TestBed.createComponent(MissionAuthorityComponent).componentInstance;
    component.projectId = 'project-one';
    component.toggle();
    http.expectOne(url).flush(directory);
    const older = '00000000-0000-4000-8000-000000000001';
    component.inspectId(older);
    http.expectOne(url + older + '/').flush({
      ...policy,
      version_id: older,
      document: { dataset_id: 3, training_sha256: 'plan' },
    });
    expect(component.version?.version_id).toBe(older);
    component.inspectId(older);
    http.expectOne(url + older + '/').flush({ ...policy, version_id: older });
    expect(component.version).toBeUndefined();
    expect(component.error).toContain('could not be verified');
  });

  function training() {
    const component = TestBed.createComponent(TrainingMissionComponent).componentInstance;
    component.projectId = 'project-one';
    component.datasetId = 2;
    component.datasetSha = 'input';
    component.trainingSha = 'plan';
    component.predictionSha = 'prediction';
    component.options = { features: ['x'] };
    component.previewSeconds = 180;
    component.prepare();
    return component;
  }

  it('keeps an uncertain save bound to its original request and reviewed caps', () => {
    const component = training();
    http.expectOne(url).flush(directory);
    expect(component.seconds).toBe(100);
    component.seconds = 101;
    component.save();
    http.expectNone(url);
    component.seconds = 90;
    component.save();
    const first = http.expectOne(url);
    expect(first.request.body.document.limits).toEqual({
      max_actions: 1,
      max_parallel_jobs: 1,
      max_runtime_seconds: 90,
    });
    expect(first.request.body.expected_training_sha256).toBe('plan');
    expect(first.request.body.expected_project_policy).toEqual({
      version_id: null,
      sha256: 'project-digest',
    });
    first.flush({}, { status: 503, statusText: 'Unavailable' });
    component.save();
    const retry = http.expectOne(url);
    expect(retry.request.body).toEqual(first.request.body);
    retry.flush({ version_id: 'saved-version', replayed: true });
    expect(component.savedId).toBe('saved-version');
    component.save();
    http.expectNone(url);
  });

  it('blocks saving a training contract when the installation invalidated project authority', () => {
    const component = training();
    http.expectOne(url).flush({ ...directory, policy_conflict: 'new installation policy' });
    expect(component.project).toBeUndefined();
    expect(component.error).toContain('administrator');
    component.save();
    http.expectNone(url);
  });
});
