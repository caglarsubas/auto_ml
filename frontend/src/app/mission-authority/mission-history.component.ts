import { DatePipe } from '@angular/common';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import {
  ChangeDetectionStrategy,
  ChangeDetectorRef,
  Component,
  ElementRef,
  ViewChild,
  HostListener,
  inject,
  Input,
  OnChanges,
  OnDestroy,
  output,
} from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Subscription } from 'rxjs';
import { AuthService } from '../services/auth.service';

export interface HistoryEvent {
  event_id: string;
  event_sha256: string;
  mission_version_id: string;
  project_id: string;
  kind: 'mission' | 'grant' | 'refusal' | 'job' | 'correction' | 'control';
  operation: string;
  outcome: string;
  recorded_at: string;
  stage: string;
  executor: string;
  actor_id: number | null;
  verifier_id: number | null;
  evidence: Record<string, string | null>;
  details: Record<string, string | boolean | number | string[] | null>;
  provenance: string;
  source_sha256: string;
}

interface HistoryPage {
  mission_version_id: string;
  events: HistoryEvent[];
  has_more: boolean;
  next_cursor: string | null;
  can_correct: boolean;
}
interface Correction {
  request_id: string;
  target_event_id: string;
  target_sha256: string;
  aspect: 'interpretation' | 'evidence_reference';
  replacement: string;
  evidence_event_id: string | null;
  evidence_sha256: string | null;
}

const operations: Record<string, string> = {
  publish: 'Mission recorded',
  propose: 'Training proposed',
  approve: 'Training approved',
  reject: 'Proposal rejected',
  abandon: 'Proposal withdrawn',
  check_in: 'Supervisor checked in',
  revoke: 'Authority revoked',
  refuse_admission: 'Admission refused',
  submitted: 'Job submitted',
  mission_reserved: 'Mission budget reserved',
  started: 'Job started',
  requeued: 'Job requeued',
  cancel_requested: 'Cancellation requested',
  cancelled: 'Job cancelled',
  failed: 'Job failed',
  blocked: 'Job blocked',
  succeeded: 'Job succeeded',
  pause: 'Mission paused',
  resume: 'Mission resumed',
  cancel: 'Mission cancelled',
  fitting: 'Training fit started',
  result_prepared: 'Training result prepared',
  append_correction: 'Correction recorded',
};
const dispositions: Record<string, string> = {
  requires_independent_review: 'Requires independent review',
  exploratory_only: 'Exploratory only',
  provenance_unverified: 'Provenance unverified',
  reference_corrected: 'Corrected evidence reference',
};
const evidenceNames: Record<string, string> = {
  mission_receipt_sha256: 'Mission receipt',
  dataset_sha256: 'Dataset',
  prediction_contract_sha256: 'Prediction contract',
  plan_sha256: 'Training plan',
  runtime_sha256: 'Code and runtime',
  installation_policy_sha256: 'Installation policy',
  project_policy_sha256: 'Project policy',
  resolution_sha256: 'Resolved policy',
  proposal_sha256: 'Proposal',
  approval_sha256: 'Approval',
  supervision_event_sha256: 'Supervision',
  result_sha256: 'Result',
  model_sha256: 'Model',
  intervention_sha256: 'Intervention',
  previous_receipt_sha256: 'Previous receipt',
  expected_snapshot_sha256: 'Execution snapshot at decision',
  previous_control_sha256: 'Previous mission control',
  mission_control_sha256: 'Mission cancellation',
  worker_scope_sha256: 'Assigned worker scope',
  prepared_result_sha256: 'Prepared training result',
};
const detailNames: Record<string, string> = {
  job_id: 'Job ID',
  parent_job_id: 'Parent job',
  worker_id: 'Assigned worker',
  previous_state: 'Previous mission state',
  changed_jobs: 'Jobs changed by this decision',
  started_unpublished: 'Jobs started without a published result',
  published: 'Jobs with published results',
  grant_id: 'Grant ID',
  grant_type: 'Grant type',
  mode: 'Oversight mode',
  actor_role: 'Actor role',
  attempt: 'Attempt',
  revision: 'Revision',
  reason_code: 'Reason',
  runtime_reserved_seconds: 'Reserved runtime (seconds)',
  elapsed_since_submission_ms: 'Elapsed since submission (ms)',
  selected_max_depth: 'Selected tree depth',
  findings: 'Recorded findings',
  alternatives_count: 'Alternatives recorded',
  rationale_recorded: 'Rationale recorded',
  expected_effect_recorded: 'Expected effect recorded',
  target_event_id: 'Original record',
  target_sha256: 'Original record fingerprint',
  evidence_event_id: 'Supporting record',
  evidence_sha256: 'Supporting record fingerprint',
  aspect: 'Corrected aspect',
  replacement: 'Recorded correction',
};
type Direction = 'first' | 'previous' | 'next' | 'current';

@Component({
  selector: 'app-mission-history',
  standalone: true,
  imports: [FormsModule, DatePipe],
  templateUrl: './mission-history.component.html',
  styleUrl: './mission-authority.component.css',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class MissionHistoryComponent implements OnChanges, OnDestroy {
  @Input({ required: true }) projectId = '';
  @Input({ required: true }) missionId = '';
  @Input() startOpen = false;
  readonly inspectGrant = output<string>();
  open = false;
  busy = false;
  error = '';
  notice = '';
  page?: HistoryPage;
  limit = 10;
  previous: string[] = [];
  cursor = '';
  target?: HistoryEvent;
  supporting?: HistoryEvent;
  replacement = '';
  pending?: Correction;
  readonly dispositions = Object.entries(dispositions);
  @ViewChild('dispositionInput') set dispositionInput(
    element: ElementRef<HTMLSelectElement> | undefined,
  ) {
    if (element) element.nativeElement.focus();
  }
  private request?: Subscription;
  private readonly http = inject(HttpClient);
  private readonly auth = inject(AuthService);
  private readonly cd = inject(ChangeDetectorRef);

  get url(): string {
    return (
      this.auth.apiRoot +
      'projects/' +
      encodeURIComponent(this.projectId) +
      '/mission-contracts/' +
      encodeURIComponent(this.missionId) +
      '/history/'
    );
  }
  get replayLink(): string {
    return (
      '/home?project_id=' +
      encodeURIComponent(this.projectId) +
      '&mission_history=' +
      encodeURIComponent(this.missionId)
    );
  }
  grantId(event: HistoryEvent): string {
    const id = event.details['grant_id'];
    return event.kind === 'grant' && typeof id === 'string' ? id : '';
  }
  ngOnChanges(): void {
    this.close();
    if (this.startOpen) this.show();
  }
  ngOnDestroy(): void {
    this.request?.unsubscribe();
  }
  close(): void {
    this.request?.unsubscribe();
    this.open = this.busy = false;
    this.reset();
  }
  show(): void {
    this.open = true;
    this.read('first');
  }

  private reset(): void {
    this.page = undefined;
    this.cursor = this.error = this.notice = '';
    this.previous = [];
    this.discardCorrection();
  }
  discardCorrection(): void {
    this.target = this.supporting = undefined;
    this.replacement = '';
    this.pending = undefined;
  }
  title(event: HistoryEvent): string {
    return operations[event.operation] ?? this.words(event.operation);
  }
  words(value: string): string {
    return value.replaceAll('_', ' ');
  }
  fields(event: HistoryEvent): { label: string; value: string }[] {
    const fields: { label: string; value: string }[] = [];
    for (const [key, name] of Object.entries(detailNames)) {
      const value = event.details[key];
      if (value === null || value === undefined) continue;
      const text = Array.isArray(value)
        ? value.map((v) => this.words(v)).join(', ')
        : typeof value === 'boolean'
          ? value
            ? 'Yes'
            : 'No'
          : String(value);
      if (text)
        fields.push({
          label: name,
          value: (key === 'replacement' ? dispositions[text] : undefined) ?? text,
        });
    }
    for (const [key, label] of Object.entries(evidenceNames)) {
      const value = event.evidence[key];
      if (value && /^[a-f\d]{64}$/.test(value)) fields.push({ label, value });
    }
    return fields;
  }

  @HostListener('window:pagehide', ['$event'])
  suspend(event: PageTransitionEvent): void {
    if (!event.persisted || !this.open) return;
    this.request?.unsubscribe();
    this.busy = false;
    this.reset();
    this.cd.detectChanges();
  }

  @HostListener('window:pageshow', ['$event'])
  restore(event: PageTransitionEvent): void {
    if (!event.persisted || !this.open) return;
    this.read('first');
    this.notice =
      'Checking current access. Review the history for the outcome of any interrupted correction.';
  }

  @HostListener('window:online')
  reconnect(): void {
    if (this.open && !this.busy && !this.pending)
      this.read(this.page?.next_cursor && !this.page.has_more ? 'next' : 'current');
  }

  read(direction: Direction): void {
    if (!this.open || this.busy || this.pending) return;
    if (direction === 'previous' && !this.previous.length) return;
    const cursor =
      direction === 'first'
        ? ''
        : direction === 'previous'
          ? this.previous[this.previous.length - 1]
          : direction === 'next'
            ? (this.page?.next_cursor ?? '')
            : this.cursor;
    if (direction === 'next' && !cursor) return;
    this.busy = true;
    this.error = '';
    this.notice = '';
    const params: Record<string, string> = { limit: String(this.limit) };
    if (cursor) params['cursor'] = cursor;
    this.request = this.http
      .get<HistoryPage>(this.url, { params, transferCache: false })
      .subscribe({
        next: (result) => {
          this.busy = false;
          if (
            result.mission_version_id !== this.missionId ||
            !Array.isArray(result.events) ||
            result.events.some(
              (r) =>
                !r ||
                r.mission_version_id !== this.missionId ||
                r.project_id !== this.projectId ||
                !r.event_id ||
                !/^[a-f\d]{64}$/.test(r.event_sha256),
            ) ||
            (result.has_more && (!result.next_cursor || result.next_cursor === cursor))
          ) {
            this.reset();
            this.error =
              'The history response could not be verified. Replay the mission from the beginning.';
          } else {
            if (!result.can_correct) this.discardCorrection();
            if (direction === 'next' && !result.events.length && this.page) {
              this.page = {
                ...this.page,
                can_correct: result.can_correct,
                has_more: result.has_more,
                next_cursor: result.next_cursor,
              };
              this.notice = 'History is up to date.';
            } else {
              if (direction === 'next') this.previous.push(this.cursor);
              if (direction === 'previous') this.previous.pop();
              if (direction === 'first') this.previous = [];
              this.page = result;
              this.cursor = cursor;
            }
          }
          this.cd.markForCheck();
        },
        error: (err: HttpErrorResponse) => {
          this.busy = false;
          this.reset();
          this.error =
            err.status === 403 || err.status === 401 || err.status === 404
              ? 'Mission history is unavailable with your current access.'
              : err.status === 409 || err.status === 400
                ? 'The saved position could not be verified. Replay the mission from the beginning.'
                : 'History could not be loaded. Reconnect and replay the mission from the beginning.';
          this.cd.markForCheck();
        },
      });
  }

  chooseTarget(event: HistoryEvent): void {
    if (!this.page?.can_correct || this.busy || this.pending) return;
    this.discardCorrection();
    this.notice = this.error = '';
    this.target = event;
  }
  submitCorrection(): void {
    if (
      !this.target ||
      !this.page?.can_correct ||
      this.busy ||
      this.pending ||
      !Object.hasOwn(dispositions, this.replacement)
    )
      return;
    const reference = this.replacement === 'reference_corrected';
    if (reference && !this.supporting) return;
    this.pending = {
      request_id: crypto.randomUUID(),
      target_event_id: this.target.event_id,
      target_sha256: this.target.event_sha256,
      aspect: reference ? 'evidence_reference' : 'interpretation',
      replacement: this.replacement,
      evidence_event_id: this.supporting?.event_id ?? null,
      evidence_sha256: this.supporting?.event_sha256 ?? null,
    };
    this.send();
  }
  send(): void {
    const payload = this.pending;
    if (!payload || this.busy || !this.page?.can_correct) return;
    this.busy = true;
    this.notice = this.error = '';
    this.request = this.http
      .post<{ event: HistoryEvent; replayed: boolean }>(this.url, payload)
      .subscribe({
        next: ({ event }) => {
          this.busy = false;
          if (
            event?.kind !== 'correction' ||
            event.project_id !== this.projectId ||
            event.mission_version_id !== this.missionId ||
            !/^[a-f\d]{64}$/.test(event.event_sha256) ||
            event.details?.['target_event_id'] !== payload.target_event_id ||
            event.details?.['target_sha256'] !== payload.target_sha256 ||
            event.details?.['replacement'] !== payload.replacement ||
            event.details?.['aspect'] !== payload.aspect ||
            event.details?.['evidence_event_id'] !== payload.evidence_event_id ||
            event.details?.['evidence_sha256'] !== payload.evidence_sha256
          ) {
            this.error =
              'The correction receipt could not be verified. Retry the same request to recover its outcome.';
          } else {
            this.discardCorrection();
            this.read('current');
            this.notice =
              'Correction recorded. Use the history pages to see it alongside the original record.';
          }
          this.cd.markForCheck();
        },
        error: (err: HttpErrorResponse) => {
          this.busy = false;
          if (err.status === 0 || err.status >= 500) {
            this.error =
              'The correction response was interrupted. Retry the same correction to recover its outcome.';
          } else {
            this.reset();
            this.error =
              'The correction could not be recorded. Replay the mission and check your access.';
          }
          this.cd.markForCheck();
        },
      });
  }
}
