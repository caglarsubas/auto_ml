import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import {
  ChangeDetectionStrategy,
  ChangeDetectorRef,
  Component,
  inject,
  Input,
  Output,
  EventEmitter,
  OnChanges,
  OnDestroy,
} from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Subscription } from 'rxjs';
import { AuthService } from '../services/auth.service';
import { AuthorityVersion, MissionDirectory } from './mission-contracts';

@Component({
  selector: 'app-training-mission',
  standalone: true,
  imports: [FormsModule],
  templateUrl: './training-mission.component.html',
  styleUrl: './mission-authority.component.css',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class TrainingMissionComponent implements OnChanges, OnDestroy {
  @Input({ required: true }) projectId!: string;
  @Input({ required: true }) datasetId!: number;
  @Input({ required: true }) options!: Record<string, unknown>;
  @Input({ required: true }) datasetSha!: string;
  @Input({ required: true }) predictionSha!: string;
  @Input({ required: true }) trainingSha!: string;
  @Input({ required: true }) previewSeconds!: number;

  @Output() savedMission = new EventEmitter<string>();
  @Output() inspectMission = new EventEmitter<string>();

  project?: AuthorityVersion;
  installation?: AuthorityVersion;
  seconds: number | null = null;
  actions: number | null = 1;
  mode: 'hitl' | 'hotl' = 'hitl';
  standingAvailable = false;
  busy = false;
  error = '';
  savedId = '';
  pending?: Record<string, unknown>;

  private request?: Subscription;
  private readonly http = inject(HttpClient);
  private readonly auth = inject(AuthService);
  private readonly changeDetector = inject(ChangeDetectorRef);

  ngOnChanges(): void {
    this.request?.unsubscribe();
    this.project = this.installation = undefined;
    this.pending = undefined;
    this.busy = false;
    this.error = this.savedId = '';
    this.seconds = null;
    this.actions = 1;
    this.mode = 'hitl';
    this.standingAvailable = false;
  }

  ngOnDestroy(): void {
    this.request?.unsubscribe();
  }

  get validBudget(): boolean {
    return (
      this.seconds !== null &&
      Number.isInteger(this.seconds) &&
      this.seconds >= 1 &&
      !!this.project &&
      this.seconds <= this.project.limits.max_runtime_seconds &&
      Number.isInteger(this.actions) &&
      this.actions !== null &&
      this.actions >= 1 &&
      this.actions <= this.project.limits.max_actions &&
      (this.mode === 'hitl' || (this.mode === 'hotl' && this.standingAvailable))
    );
  }

  private get url(): string {
    return (
      this.auth.apiRoot + 'projects/' + encodeURIComponent(this.projectId) + '/mission-contracts/'
    );
  }

  prepare(): void {
    if (this.busy || this.pending || this.savedId) return;
    this.busy = true;
    this.error = '';
    this.request = this.http.get<MissionDirectory>(this.url, { transferCache: false }).subscribe({
      next: (list) => {
        this.busy = false;
        const train = list.project_policy.effective_rules.find(
          (rule) => rule.stage === 'modeling' && rule.action === 'train',
        );
        if (list.policy_conflict || !train || !['hitl', 'hotl'].includes(train.mode)) {
          this.error =
            'The current project policy does not permit a new training mission. Ask the project administrator to review its rules.';
        } else {
          this.standingAvailable = train.mode === 'hotl';
          this.mode = 'hitl';
          this.project = list.project_policy;
          this.installation = list.installation_policy;
          this.seconds = Math.min(this.project.limits.max_runtime_seconds, this.previewSeconds);
        }
        this.changeDetector.markForCheck();
      },
      error: () =>
        this.failed('Could not check current mission policies. Refresh access and try again.'),
    });
  }

  save(): void {
    if (this.busy || !this.project || !this.installation || this.savedId || !this.validBudget)
      return;
    const ref = (policy: AuthorityVersion) => ({
      version_id: policy.version_id,
      sha256: policy.sha256,
    });
    const request = this.pending ?? {
      kind: 'mission_spec',
      request_id: crypto.randomUUID(),
      expected_installation: ref(this.installation),
      expected_project_policy: ref(this.project),
      dataset_id: this.datasetId,
      training_options: this.options,
      expected_training_sha256: this.trainingSha,
      document: {
        schema_version: 1,
        project_id: this.projectId,
        installation_sha256: this.installation.sha256,
        project_policy_sha256: this.project.sha256,
        dataset_id: this.datasetId,
        dataset_sha256: this.datasetSha,
        training_sha256: this.trainingSha,
        prediction_contract_sha256: this.predictionSha,
        actions: [{ stage: 'modeling', action: 'train', mode: this.mode }],
        limits: {
          max_actions: this.actions,
          max_parallel_jobs: 1,
          max_runtime_seconds: this.seconds,
        },
      },
    };
    this.pending = request;
    this.error = '';
    this.busy = true;
    this.request = this.http.post<{ version_id: string }>(this.url, request).subscribe({
      next: (receipt) => {
        this.savedId = receipt.version_id;
        this.savedMission.emit(this.savedId);
        this.pending = undefined;
        this.busy = false;
        this.changeDetector.markForCheck();
      },
      error: (error: HttpErrorResponse) => {
        if (error.status === 0 || error.status >= 500) {
          this.failed(
            'The save could not be confirmed. Retry to recover the same mission receipt.',
          );
        } else {
          this.pending = undefined;
          this.project = this.installation = undefined;
          this.failed(
            'The mission was refused. Check project access, prepare a fresh training preview and review the current policy.',
          );
        }
      },
    });
  }

  private failed(message: string): void {
    this.busy = false;
    this.error = message;
    this.changeDetector.markForCheck();
  }
}
