import { DatePipe } from '@angular/common';
import { HttpClient } from '@angular/common/http';
import {
  ChangeDetectionStrategy,
  ChangeDetectorRef,
  Component,
  inject,
  Input,
  OnChanges,
  OnDestroy,
} from '@angular/core';
import { Subscription } from 'rxjs';
import { AuthService } from '../services/auth.service';

interface RecordedDecision {
  schema_version: number;
  state: string;
  source: string;
  actor_id: number | null;
  proposal_sha256: string;
  approval_sha256: string;
  proposal_actor_id: number;
  approving_actor_id: number;
  elapsed_since_submission_ms: number;
  findings: string[];
  model_sha256?: string | null;
  selected_max_depth?: number | null;
  intervention_sha256?: string;
  attempt: number;
  runtime_reserved_seconds: number;
  result_sha256: string | null;
  reason_code: string;
  transition_reason_code?: string;
}

interface JobReceipt {
  id: string;
  project_id: string;
  specification?: { mission_authority?: { grant_id: string } };
  events: {
    revision: number;
    created_at: string;
    detail?: { decision?: RecordedDecision; decision_sha256?: string };
  }[];
}

@Component({
  selector: 'app-mission-job-evidence',
  standalone: true,
  imports: [DatePipe],
  templateUrl: './mission-job-evidence.component.html',
  styleUrl: './mission-authority.component.css',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class MissionJobEvidenceComponent implements OnChanges, OnDestroy {
  @Input({ required: true }) jobId!: string;
  @Input({ required: true }) projectId!: string;
  @Input({ required: true }) grantId!: string;
  @Input({ required: true }) revision!: number;
  evidence?: {
    revision: number;
    created_at: string;
    fingerprint?: string;
    decision: RecordedDecision;
  }[];
  error = '';
  private request?: Subscription;
  private readonly http = inject(HttpClient);
  private readonly auth = inject(AuthService);
  private readonly cd = inject(ChangeDetectorRef);

  ngOnChanges(): void {
    this.load();
  }

  ngOnDestroy(): void {
    this.request?.unsubscribe();
  }

  load(): void {
    this.request?.unsubscribe();
    this.error = '';
    this.evidence = undefined;
    this.request = this.http
      .get<JobReceipt>(this.auth.apiRoot + 'jobs/' + encodeURIComponent(this.jobId) + '/', {
        params: { project_id: this.projectId },
        transferCache: false,
      })
      .subscribe({
        next: (receipt) => {
          if (
            receipt.id !== this.jobId ||
            receipt.project_id !== this.projectId ||
            receipt.specification?.mission_authority?.grant_id !== this.grantId ||
            !Array.isArray(receipt.events)
          ) {
            this.error = 'The job receipt does not match this project and grant.';
          } else {
            this.evidence = receipt.events.flatMap((event) => {
              const decision = event.detail?.decision;
              return decision?.schema_version === 1
                ? [
                    {
                      revision: event.revision,
                      created_at: event.created_at,
                      fingerprint: event.detail?.decision_sha256,
                      decision,
                    },
                  ]
                : [];
            });
          }
          this.cd.markForCheck();
        },
        error: () => {
          this.error = 'The job evidence could not be loaded. Check project access or retry.';
          this.cd.markForCheck();
        },
      });
  }
}
