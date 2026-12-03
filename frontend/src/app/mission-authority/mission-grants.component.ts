import { DatePipe, JsonPipe } from '@angular/common';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import {
  ChangeDetectionStrategy,
  ChangeDetectorRef,
  Component,
  ElementRef,
  ViewChild,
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
import { MissionJobEvidenceComponent } from './mission-job-evidence.component';

type GrantType = 'exact' | 'bounded' | 'standing';
type Decision = 'approve' | 'revoke' | 'check_in' | 'reject' | 'abandon';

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
  can_reject?: boolean;
  can_abandon?: boolean;
  operation?: string;
  publication_authority?: { actor_id: number };
  proposal_context?: {
    source: 'developer' | 'mission_declaration';
    rationale: string;
    expected_effect: string;
    alternatives: string[];
  };
  proposal_evidence?: {
    dataset_sha256: string;
    prediction_contract_sha256: string;
    training_sha256: string;
    installation_policy_sha256: string;
    project_policy_sha256: string;
    resolution_sha256: string;
    mode_origin: string;
  };
  decision_rationale?: string | null;
  can_check_in: boolean;
  can_revoke: boolean;
  can_execute: boolean;
  jobs: { id: string; revision: number; state: string; reason_code: string }[];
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
  imports: [FormsModule, DatePipe, JsonPipe, MissionJobEvidenceComponent],
  templateUrl: './mission-grants.component.html',
  styleUrl: './mission-authority.component.css',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class MissionGrantsComponent implements OnChanges, OnDestroy {
  @Input({ required: true }) projectId!: string;
  @Input({ required: true }) mission!: AuthorityVersion;
  @Input({ required: true }) rule!: ActionRule;

  @ViewChild('grantSelect') private grantSelect?: ElementRef<HTMLSelectElement>;
  @ViewChild('olderPage') private olderPage?: ElementRef<HTMLButtonElement>;
  @ViewChild('sourceHeading') private sourceHeading?: ElementRef<HTMLHeadingElement>;

  directory?: GrantDirectory;
  sourceId = '';
  private focusSource = false;
  grant?: Grant;
  type: GrantType = 'exact';
  uses: number | null = 1;
  minutes: number | null = 15;
  rationale = '';
  expectedEffect = '';
  alternativesText = '';
  decisionReason = '';
  expandedJob = '';
  parentJob = '';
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
    this.sourceId = '';
    this.focusSource = false;
    this.rationale = this.expectedEffect = this.alternativesText = '';
    this.decisionReason = this.expandedJob = this.parentJob = '';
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

  get alternatives(): string[] {
    return this.alternativesText
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
  }

  get alternativesTooLong(): boolean {
    return this.alternatives.some((line) => line.length > 500);
  }

  decisionLabel(operation?: string): string {
    const labels: Record<string, string> = {
      approve: 'approval',
      reject: 'rejection',
      abandon: 'withdrawal',
      check_in: 'supervisor check-in',
      revoke: 'revocation',
    };
    return labels[operation || ''] || 'this decision';
  }

  get validProposal(): boolean {
    return (
      !!this.directory?.can_propose &&
      !!this.mission.receipt_sha256 &&
      !!this.rationale.trim() &&
      !!this.expectedEffect.trim() &&
      this.rationale.trim().length <= 500 &&
      this.expectedEffect.trim().length <= 500 &&
      this.alternatives.length <= 5 &&
      !this.alternativesTooLong &&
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
      rejected: 'Rejected',
      abandoned: 'Withdrawn by proposer',
      expired: 'Expired',
      stale: 'Authority changed',
      response_overdue: 'Approval deadline passed',
      supervision_lapsed: 'Supervisor check-in overdue',
    };
    return messages[status] || status.replaceAll('_', ' ');
  }

  inspectSource(id: string): void {
    if (this.pending) {
      this.notice =
        'Finish or recover the pending grant operation, then inspect the original proposal.';
      this.cd.detectChanges();
      this.sourceHeading?.nativeElement.focus();
      return;
    }
    this.sourceId = this.selectedId = id;
    this.focusSource = true;
    this.decisionReason = this.expandedJob = this.parentJob = '';
    this.confirmed = false;
    this.grant = this.directory?.grants.find((item) => item.grant_id === id);
    if (!this.grant && this.cursor) this.changePage('');
    else if (this.directory) this.focusHistorySource();
    else if (!this.reading) this.refresh();
  }

  private focusHistorySource(): void {
    if (!this.focusSource) return;
    this.focusSource = false;
    const found = !!this.grant && this.grant.grant_id === this.sourceId;
    if (found) this.sourceId = '';
    this.cd.detectChanges();
    const destination = found ? this.grantSelect : this.olderPage;
    (destination ?? this.sourceHeading)?.nativeElement.focus();
  }

  select(id: string): void {
    this.sourceId = '';
    this.focusSource = false;
    this.decisionReason = this.expandedJob = this.parentJob = '';
    this.selectedId = id;
    this.grant = this.directory?.grants.find((item) => item.grant_id === id);
    this.confirmed = false;
  }

  changePage(cursor: string): void {
    if (this.busy || this.pending) return;
    this.request?.unsubscribe();
    this.reading = false;
    this.decisionReason = this.expandedJob = this.parentJob = '';
    this.cursor = cursor;
    this.selectedId = this.sourceId || undefined;
    this.focusSource = !!this.sourceId;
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
          ) {
            this.confirmed = false;
            this.decisionReason = '';
          }
          this.directory = directory;
          this.grant = grant;
          this.selectedId = grant?.grant_id ?? this.selectedId;
          this.focusHistorySource();
          this.cd.markForCheck();
        },
        error: () => {
          this.reading = this.busy = this.confirmed = false;
          this.directory = this.grant = undefined;
          this.error =
            'Current grant authority could not be verified. Refresh grant status or check project access.';
          this.focusHistorySource();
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
      proposal_context: {
        rationale: this.rationale.trim(),
        expected_effect: this.expectedEffect.trim(),
        alternatives: this.alternatives,
      },
      max_uses: this.type === 'exact' ? 1 : this.uses,
      expires_at: new Date(Date.now() + this.minutes! * 60000).toISOString(),
    });
  }

  decide(operation: Decision): void {
    const g = this.grant;
    if (!g || this.busy || this.pending) return;
    const reason = this.decisionReason.trim();
    if (reason.length > 500) return;
    if (operation === 'reject' && (!g.can_reject || !reason)) return;
    if (operation === 'abandon' && (!g.can_abandon || !reason)) return;
    if (operation === 'approve' && (!this.confirmed || !g.can_approve)) return;
    if (operation === 'check_in' && !g.can_check_in) return;
    if (operation === 'revoke' && !g.can_revoke) return;
    this.submit(operation, this.url, {
      operation,
      request_id: crypto.randomUUID(),
      grant_id: g.grant_id,
      expected_receipt_sha256: g.receipt_sha256,
      ...(reason ? { decision_rationale: reason } : {}),
    });
  }

  get eligibleParentJobs(): Grant['jobs'] {
    return (
      this.grant?.jobs.filter((job) => job.state === 'running' || job.state === 'succeeded') ?? []
    );
  }

  get validParent(): boolean {
    return !this.parentJob || /^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(this.parentJob);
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
      !this.validParent ||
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
        mission_authority: {
          grant_id: g.grant_id,
          grant_sha256: g.grant_sha256,
          ...(this.parentJob ? { parent_job_id: this.parentJob } : {}),
        },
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
          this.decisionReason = '';
          if (action.operation === 'propose') {
            this.cursor = this.rationale = this.expectedEffect = this.alternativesText = '';
            this.expandedJob = '';
          }
          if (action.operation === 'execute') this.parentJob = '';
          if (receipt.grant_id) this.selectedId = receipt.grant_id;
          const messages = {
            propose: 'Proposal recorded. Independent approval is required.',
            approve: 'Approval recorded.',
            revoke: 'Revocation recorded.',
            reject: 'Rejection recorded.',
            abandon: 'Proposal withdrawal recorded.',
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
