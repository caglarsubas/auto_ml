import { DatePipe, JsonPipe } from '@angular/common';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import {
  ChangeDetectionStrategy,
  ChangeDetectorRef,
  Component,
  inject,
  Input,
  OnChanges,
  OnDestroy,
  SimpleChanges,
} from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Subscription } from 'rxjs';
import { AuthService } from '../services/auth.service';
import { ActionRule, AuthorityVersion } from './mission-contracts';

type GrantType = 'exact' | 'bounded' | 'standing';
type Decision = 'approve' | 'revoke' | 'check_in';

interface Grant {
  grant_id: string;
  grant_type: GrantType;
  status: string;
  reason: string;
  issued_to_actor_id: number;
  approved_by_actor_id: number | null;
  mission_receipt_sha256: string;
  proposal_sha256: string;
  receipt_sha256: string;
  grant_sha256: string | null;
  exact_job_id: string | null;
  max_uses: number;
  used: number;
  remaining_uses: number;
  runtime_seconds: number;
  respond_by: string;
  expires_at: string;
  supervision_until: string | null;
  can_approve: boolean;
  can_check_in: boolean;
  can_revoke: boolean;
  can_execute: boolean;
  jobs: { id: string; state: string; reason_code: string }[];
}

interface GrantDirectory {
  mission_version_id: string;
  can_propose: boolean;
  reason: string;
  grants: Grant[];
  next_cursor?: string | null;
}

interface PendingOperation {
  operation: 'propose' | 'execute' | Decision;
  url: string;
  body: Record<string, unknown>;
}

@Component({
  selector: 'app-mission-grants',
  standalone: true,
  imports: [FormsModule, DatePipe, JsonPipe],
  templateUrl: './mission-grants.component.html',
  styleUrl: './mission-authority.component.css',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class MissionGrantsComponent implements OnChanges, OnDestroy {
  @Input({ required: true }) projectId!: string;
  @Input({ required: true }) mission!: AuthorityVersion;
  @Input({ required: true }) rule!: ActionRule;

  directory?: GrantDirectory;
  grant?: Grant;
  type: GrantType = 'exact';
  uses: number | null = 1;
  minutes: number | null = 15;
  confirmed = false;
  busy = false;
  error = '';
  notice = '';
  pending?: PendingOperation;
  private request?: Subscription;
  private timer?: ReturnType<typeof setInterval>;
  cursor = '';
  reading = false;
  private selectedId: string | undefined;
  private readonly http = inject(HttpClient);
  private readonly auth = inject(AuthService);
  private readonly cd = inject(ChangeDetectorRef);

  ngOnChanges(changes: SimpleChanges): void {
    if (!changes['mission'] && !changes['projectId'] && !changes['rule']) return;
    this.stop();
    this.directory = this.grant = this.pending = undefined;
    this.error = this.notice = this.cursor = '';
    this.selectedId = undefined;
    this.confirmed = this.busy = false;
    this.type = this.rule.mode === 'hotl' ? 'standing' : 'exact';
    this.uses = 1;
    this.minutes = 15;
    this.refresh();
    // Readback only. A supervisor must deliberately renew the lease.
    this.timer = setInterval(() => this.refresh(true), 10000);
  }

  ngOnDestroy(): void {
    this.stop();
  }

  private stop(): void {
    this.request?.unsubscribe();
    this.reading = false;
    clearInterval(this.timer);
  }

  get options(): Record<string, unknown> | undefined {
    return this.mission.data_binding?.training_options;
  }

  get validProposal(): boolean {
    return (
      !!this.directory?.can_propose &&
      !!this.mission.receipt_sha256 &&
      this.minutes !== null &&
      Number.isInteger(this.minutes) &&
      this.minutes > 0 &&
      this.minutes <= 1440 &&
      (this.type === 'exact' ||
        (this.uses !== null &&
          Number.isInteger(this.uses) &&
          this.uses > 0 &&
          this.uses <= this.mission.limits.max_actions))
    );
  }

  private get url(): string {
    return (
      this.auth.apiRoot +
      'projects/' +
      encodeURIComponent(this.projectId) +
      '/mission-contracts/' +
      encodeURIComponent(this.mission.version_id!) +
      '/grants/'
    );
  }

  grantName(type: GrantType): string {
    return {
      exact: 'Exact action',
      bounded: 'Bounded plan',
      standing: 'Supervised standing grant',
    }[type];
  }

  describe(status: string): string {
    const messages: Record<string, string> = {
      pending: 'Awaiting independent approval',
      approved: 'Approved',
      revoked: 'Revoked',
      expired: 'Expired',
      stale: 'Authority changed',
      response_overdue: 'Approval deadline passed',
      supervision_lapsed: 'Supervisor check-in overdue',
    };
    return messages[status] || status.replaceAll('_', ' ');
  }

  select(id: string): void {
    this.selectedId = id;
    this.grant = this.directory?.grants.find((item) => item.grant_id === id);
    this.confirmed = false;
  }

  changePage(cursor: string): void {
    if (this.busy || this.pending) return;
    this.request?.unsubscribe();
    this.reading = false;
    this.cursor = cursor;
    this.selectedId = undefined;
    this.directory = this.grant = undefined;
    this.confirmed = false;
    this.refresh();
  }

  refresh(quiet = false): void {
    if (this.busy || this.pending || this.reading) return;
    this.request?.unsubscribe();
    this.reading = true;
    // Keep current controls usable while rechecking. A mutation supersedes this
    // read and the server validates its receipt and current authority atomically.
    if (!quiet) this.busy = !this.directory;
    this.request = this.http
      .get<GrantDirectory>(this.url, {
        params: this.cursor ? { before: this.cursor } : {},
        transferCache: false,
      })
      .subscribe({
        next: (directory) => {
          this.reading = this.busy = false;
          this.error = '';
          const grant =
            directory.grants.find((item) => item.grant_id === this.selectedId) ??
            (this.selectedId === undefined ? directory.grants[0] : undefined);
          if (
            grant?.receipt_sha256 !== this.grant?.receipt_sha256 ||
            grant?.status !== this.grant?.status
          )
            this.confirmed = false;
          this.directory = directory;
          this.grant = grant;
          this.selectedId = grant?.grant_id ?? this.selectedId;
          this.cd.markForCheck();
        },
        error: () => {
          this.reading = this.busy = this.confirmed = false;
          this.directory = this.grant = undefined;
          this.error =
            'Current grant authority could not be verified. Refresh grant status or check project access.';
          this.cd.markForCheck();
        },
      });
  }

  propose(): void {
    if (this.busy || this.pending || !this.validProposal) return;
    this.submit('propose', this.url, {
      operation: 'propose',
      request_id: crypto.randomUUID(),
      mission_receipt_sha256: this.mission.receipt_sha256,
      grant_type: this.type,
      max_uses: this.type === 'exact' ? 1 : this.uses,
      expires_at: new Date(Date.now() + this.minutes! * 60000).toISOString(),
    });
  }

  decide(operation: Decision): void {
    const g = this.grant;
    if (!g || this.busy || this.pending) return;
    if (operation === 'approve' && (!this.confirmed || !g.can_approve)) return;
    if (operation === 'check_in' && !g.can_check_in) return;
    if (operation === 'revoke' && !g.can_revoke) return;
    this.submit(operation, this.url, {
      operation,
      request_id: crypto.randomUUID(),
      grant_id: g.grant_id,
      expected_receipt_sha256: g.receipt_sha256,
    });
  }

  execute(): void {
    const g = this.grant,
      options = this.options,
      d = this.mission.document;
    if (
      this.busy ||
      this.pending ||
      !options ||
      !g?.can_execute ||
      !g.grant_sha256 ||
      !d.dataset_id ||
      !d.dataset_sha256 ||
      !d.training_sha256 ||
      (g.grant_type === 'exact' && !g.exact_job_id)
    )
      return;
    this.submit(
      'execute',
      this.auth.apiRoot +
        'jobs/datasets/' +
        d.dataset_id +
        '/?project_id=' +
        encodeURIComponent(this.projectId),
      {
        ...options,
        kind: 'native_numeric_training_search_v1',
        request_id: g.grant_type === 'exact' ? g.exact_job_id : crypto.randomUUID(),
        input_sha256: d.dataset_sha256,
        training_sha256: d.training_sha256,
        mission_authority: { grant_id: g.grant_id, grant_sha256: g.grant_sha256 },
      },
    );
  }

  private submit(
    operation: PendingOperation['operation'],
    url: string,
    body: Record<string, unknown>,
  ): void {
    this.pending = { operation, url, body };
    this.retry();
  }

  retry(): void {
    const action = this.pending;
    if (this.busy || !action) return;
    this.request?.unsubscribe();
    this.reading = false;
    this.busy = true;
    this.error = this.notice = '';
    this.request = this.http
      .post<{ grant_id?: string; id?: string }>(action.url, action.body)
      .subscribe({
        next: (receipt) => {
          this.busy = this.confirmed = false;
          this.pending = undefined;
          if (action.operation === 'propose') this.cursor = '';
          if (receipt.grant_id) this.selectedId = receipt.grant_id;
          const messages = {
            propose: 'Proposal recorded. Independent approval is required.',
            approve: 'Approval recorded.',
            revoke: 'Revocation recorded.',
            check_in: 'Supervisor check-in recorded.',
            execute: 'Training job recorded. Job ID ' + receipt.id + '.',
          };
          this.notice = messages[action.operation];
          // A successful mutation consumed or changed the authority on screen.
          this.directory = this.grant = undefined;
          this.refresh();
          this.cd.markForCheck();
        },
        error: (error: HttpErrorResponse) => {
          this.busy = this.confirmed = false;
          if (error.status === 0 || error.status >= 500) {
            this.error =
              'The response could not be confirmed. Retry the same request to recover its outcome.';
          } else {
            this.pending = undefined;
            this.directory = this.grant = undefined;
            const message = typeof error.error?.error === 'string' ? error.error.error : '';
            const code = typeof error.error?.error_code === 'string' ? error.error.error_code : '';
            this.error = [
              message || 'The server refused this request.',
              code && '(' + code + ')',
              'Refresh grant status and review current authority.',
            ]
              .filter(Boolean)
              .join(' ');
          }
          this.cd.markForCheck();
        },
      });
  }
}
