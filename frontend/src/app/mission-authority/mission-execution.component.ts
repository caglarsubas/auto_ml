import { DatePipe } from '@angular/common';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import {
  ChangeDetectionStrategy,
  ChangeDetectorRef,
  Component,
  ElementRef,
  HostListener,
  inject,
  Input,
  OnChanges,
  OnDestroy,
  output,
  ViewChild,
} from '@angular/core';
import { Subscription } from 'rxjs';
import { AuthService } from '../services/auth.service';

type Operation = 'pause' | 'resume' | 'cancel';
type State = 'active' | 'paused' | 'cancelled';
type Effects = Record<
  | 'queued'
  | 'running'
  | 'cancellation_requested'
  | 'cancelled'
  | 'published'
  | 'blocked'
  | 'failed'
  | 'started_unpublished',
  number
>;
interface Intervention {
  operation: Operation;
  request_id: string;
  version_id: string;
  expected_snapshot_sha256: string;
  sequence: number;
  state: State;
  previous_state: State;
  recorded_at: string;
  effects_before: Effects;
  effects_after: Effects;
  receipt_sha256: string;
}
export interface Execution {
  mission_version_id: string;
  mission_receipt_sha256: string;
  state: State;
  revision: number;
  snapshot_sha256: string;
  allowed_operations: Operation[];
  budget: {
    actions_used: number;
    max_actions: number;
    active_jobs: number;
    max_parallel_jobs: number;
    reserved_seconds: number;
    max_runtime_seconds: number;
  };
  effects: Effects;
  jobs: {
    job_id: string;
    parent_job_id: string | null;
    role: string;
    worker_id: string | null;
    state: string;
    attempts: number;
    reserved_seconds: number;
    checkpoint: string;
  }[];
  last_control: Intervention | null;
}
const operations = {
  pause: {
    label: 'Pause mission',
    effect: 'Hold new admissions and dispatch. Work already running can finish.',
  },
  resume: {
    label: 'Resume mission',
    effect: 'Allow dispatch to resume within the remaining authority and budget.',
  },
  cancel: {
    label: 'Cancel mission',
    effect:
      'Stop new admissions, cancel queued work and stop active jobs from publishing. Published results stay available. A cancelled mission cannot resume.',
  },
} as const;
const effectLabels: Record<keyof Effects, string> = {
  queued: 'Queued',
  running: 'Running',
  cancellation_requested: 'Cancellation requested',
  cancelled: 'Cancelled',
  published: 'Published',
  blocked: 'Blocked',
  failed: 'Failed',
  started_unpublished: 'Started without a published result',
};
type RequestBody = Readonly<{
  operation: Operation;
  request_id: string;
  expected_snapshot_sha256: string;
}>;

@Component({
  selector: 'app-mission-execution',
  standalone: true,
  imports: [DatePipe],
  templateUrl: './mission-execution.component.html',
  styleUrl: './mission-authority.component.css',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class MissionExecutionComponent implements OnChanges, OnDestroy {
  @Input({ required: true }) projectId = '';
  @Input({ required: true }) missionId = '';
  @Input({ required: true }) missionReceipt = '';
  readonly intervened = output<void>();
  @ViewChild('reviewHeading') set reviewHeading(element: ElementRef<HTMLElement> | undefined) {
    element?.nativeElement.focus();
  }
  @ViewChild('summary') private summary?: ElementRef<HTMLElement>;
  open = false;
  busy = false;
  uncertain = false;
  error = '';
  notice = '';
  snapshot?: Execution;
  draft?: RequestBody;
  readonly operations = operations;
  readonly effects = Object.entries(effectLabels) as [keyof Effects, string][];
  private request?: Subscription;
  private readonly http = inject(HttpClient);
  private readonly auth = inject(AuthService);
  private readonly cd = inject(ChangeDetectorRef);

  private get url(): string {
    return (
      this.auth.apiRoot +
      'projects/' +
      encodeURIComponent(this.projectId) +
      '/mission-contracts/' +
      encodeURIComponent(this.missionId) +
      '/execution/'
    );
  }
  private clear(): void {
    this.request?.unsubscribe();
    this.snapshot = this.draft = undefined;
    this.busy = this.uncertain = false;
    this.error = this.notice = '';
  }
  ngOnChanges(): void {
    this.clear();
    this.open = false;
  }
  ngOnDestroy(): void {
    this.request?.unsubscribe();
  }
  toggle(): void {
    this.open = !this.open;
    this.clear();
    if (this.open) this.refresh();
  }

  @HostListener('window:pagehide', ['$event'])
  suspend(event: PageTransitionEvent): void {
    if (event.persisted && this.open) {
      this.clear();
      this.cd.detectChanges();
    }
  }
  @HostListener('window:pageshow', ['$event'])
  restore(event: PageTransitionEvent): void {
    if (event.persisted) this.reconnect();
  }
  @HostListener('window:online')
  reconnect(): void {
    if (this.open && !this.busy && !this.draft) this.refresh();
  }

  private matches(data: Execution | null): data is Execution {
    return (
      !!data &&
      data.mission_version_id === this.missionId &&
      data.mission_receipt_sha256 === this.missionReceipt &&
      /^[a-f0-9]{64}$/.test(data.snapshot_sha256) &&
      ['active', 'paused', 'cancelled'].includes(data.state) &&
      !!data.budget &&
      !!data.effects &&
      Array.isArray(data.jobs) &&
      Array.isArray(data.allowed_operations) &&
      data.allowed_operations.every((operation) => Object.hasOwn(operations, operation)) &&
      (!data.last_control || Object.hasOwn(operations, data.last_control.operation))
    );
  }
  refresh(): void {
    if (this.busy || this.draft) return;
    this.busy = true;
    this.error = '';
    this.request = this.http.get<Execution>(this.url, { transferCache: false }).subscribe({
      next: (data) => {
        this.busy = false;
        if (this.matches(data)) this.snapshot = data;
        else {
          this.snapshot = undefined;
          this.error =
            'The execution record did not match this saved mission. Refresh to check again.';
        }
        this.cd.markForCheck();
      },
      error: (err: HttpErrorResponse) => {
        this.busy = false;
        this.snapshot = undefined;
        this.error =
          this.accessError(err) || 'Execution status could not be loaded. Refresh to check again.';
        this.cd.markForCheck();
      },
    });
  }
  private accessError(err: HttpErrorResponse): string {
    return [401, 403, 404].includes(err.status)
      ? 'This mission is unavailable to your current account. Refresh after checking your access.'
      : '';
  }
  review(operation: Operation): void {
    if (!this.snapshot?.allowed_operations.includes(operation) || this.busy || this.draft) return;
    this.notice = this.error = '';
    this.draft = Object.freeze({
      operation,
      request_id: crypto.randomUUID(),
      expected_snapshot_sha256: this.snapshot.snapshot_sha256,
    });
  }
  discard(): void {
    if (this.busy || this.uncertain) return;
    this.draft = undefined;
    this.summary?.nativeElement.focus();
  }
  confirm(): void {
    const body = this.draft;
    if (!body || this.busy) return;
    this.busy = true;
    this.error = '';
    this.request = this.http
      .post<Execution & { receipt: Intervention; replayed: boolean }>(this.url, body)
      .subscribe({
        next: (result) => {
          this.busy = false;
          if (
            !this.matches(result) ||
            result.receipt?.operation !== body.operation ||
            result.receipt.version_id !== body.request_id ||
            result.receipt.request_id !== body.request_id ||
            result.receipt.expected_snapshot_sha256 !== body.expected_snapshot_sha256 ||
            !/^[a-f0-9]{64}$/.test(result.receipt.receipt_sha256)
          ) {
            this.markUncertain();
          } else {
            this.snapshot = result;
            this.uncertain = false;
            this.draft = undefined;
            this.notice =
              'Recorded “' +
              operations[body.operation].label +
              '” at revision ' +
              result.receipt.sequence +
              '.';
            this.intervened.emit();
            this.summary?.nativeElement.focus();
          }
          this.cd.markForCheck();
        },
        error: (err: HttpErrorResponse) => {
          this.busy = false;
          if (err.status === 0 || err.status >= 500) this.markUncertain();
          else {
            this.uncertain = false;
            this.draft = this.snapshot = undefined;
            this.notice = '';
            if (err.status === 409) {
              this.notice =
                'The mission changed. Review its current work and budget before choosing another intervention.';
              this.refresh();
            } else
              this.error =
                this.accessError(err) ||
                'The intervention was refused. Refresh the execution record to review the available actions.';
          }
          this.cd.markForCheck();
        },
      });
  }
  private markUncertain(): void {
    this.uncertain = true;
    this.error =
      'The intervention outcome could not be confirmed. Retry the same request to recover its receipt.';
  }
}
