import { KeyValuePipe } from '@angular/common';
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
import { FormsModule } from '@angular/forms';
import { Subscription } from 'rxjs';
import { AuthService } from '../services/auth.service';

import { ActionRule, AuthorityVersion, Layer, Limit, MissionDirectory } from './mission-contracts';

@Component({
  selector: 'app-mission-authority',
  standalone: true,
  imports: [FormsModule, KeyValuePipe],
  templateUrl: './mission-authority.component.html',
  styleUrl: './mission-authority.component.css',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class MissionAuthorityComponent implements OnChanges, OnDestroy {
  @Input({ required: true }) projectId = '';
  @Input({ required: true }) membershipRevision = '';

  open = false;
  loading = false;
  error = '';
  directory?: MissionDirectory;
  selected = 'project';
  version?: AuthorityVersion;
  rule?: ActionRule;
  details: { label: string; value: string; origin: Layer }[] = [];
  readonly limitFields: { key: Limit; label: string }[] = [
    { key: 'max_actions', label: 'Actions' },
    { key: 'max_runtime_seconds', label: 'Runtime (seconds)' },
    { key: 'max_parallel_jobs', label: 'Concurrent jobs' },
  ];

  private request?: Subscription;
  private readonly http = inject(HttpClient);
  private readonly auth = inject(AuthService);
  private readonly changeDetector = inject(ChangeDetectorRef);

  get ruleIndex(): number {
    return this.rule ? (this.version?.effective_rules.indexOf(this.rule) ?? -1) : -1;
  }

  ngOnChanges(): void {
    this.reset();
  }

  ngOnDestroy(): void {
    this.request?.unsubscribe();
  }

  toggle(): void {
    if (this.open) {
      this.reset();
      return;
    }
    this.open = true;
    this.loadDirectory();
  }

  loadDirectory(): void {
    this.request?.unsubscribe();
    this.directory = undefined;
    this.version = undefined;
    this.rule = undefined;
    this.selected = 'project';
    this.loading = true;
    this.error = '';
    this.request = this.http.get<MissionDirectory>(this.url, { transferCache: false }).subscribe({
      next: (directory) => {
        this.directory = directory;
        this.loading = false;
        this.show(directory.project_policy);
      },
      error: () =>
        this.fail(
          'Project policies could not be loaded. Refresh your project access and try again.',
        ),
    });
  }

  selectVersion(selected: string): void {
    this.request?.unsubscribe();
    this.selected = selected;
    this.rule = undefined;
    this.version = undefined;
    this.error = '';
    this.loading = false;
    if (!this.directory) return;
    if (selected === 'project' || selected === 'installation') {
      this.show(
        selected === 'project' ? this.directory.project_policy : this.directory.installation_policy,
      );
      return;
    }
    if (!this.directory.mission_specs.some((mission) => mission.version_id === selected)) return;
    this.loading = true;
    this.request = this.http
      .get<AuthorityVersion>(this.url + encodeURIComponent(selected) + '/', {
        transferCache: false,
      })
      .subscribe({
        next: (version) => {
          this.loading = false;
          this.show(version);
        },
        error: () =>
          this.fail(
            'This mission version could not be loaded. Check your access and reload the policy list.',
          ),
      });
  }

  selectRule(index: number): void {
    const rule = this.version?.effective_rules[index];
    this.rule = rule;
    this.details = rule
      ? [
          { label: 'Oversight', value: this.mode(rule.mode), origin: rule.origins['mode'] },
          { label: 'Tool', value: this.words(rule.tool), origin: rule.origins['tool'] },
          {
            label: 'Data partitions',
            value: this.labels(rule.partitions),
            origin: rule.origins['partitions'],
          },
          {
            label: 'Oversight roles',
            value: this.labels(rule.oversight_roles),
            origin: rule.origins['oversight_roles'],
          },
          {
            label: 'Required checks',
            value: this.labels(rule.required_checks),
            origin: rule.origins['required_checks'],
          },
          {
            label: 'Independent oversight',
            value: rule.independent_oversight ? 'Required' : 'Optional',
            origin: rule.origins['independent_oversight'],
          },
          {
            label: 'Response deadline',
            value: String(rule.response_deadline_seconds) + ' seconds',
            origin: rule.origins['response_deadline_seconds'],
          },
          {
            label: 'When oversight is unavailable',
            value: this.words(rule.on_unavailable),
            origin: rule.origins['on_unavailable'],
          },
          {
            label: 'Escalate to',
            value: this.words(rule.escalate_to),
            origin: rule.origins['escalate_to'],
          },
        ]
      : [];
  }

  words(value: string): string {
    return value.replaceAll('_', ' ');
  }

  labels(values: string[]): string {
    return values.length ? values.map((value) => this.words(value)).join(', ') : 'None';
  }

  mode(value: string): string {
    if (value === 'hitl') return 'Human approval required';
    if (value === 'hotl') return 'Standing grant and supervision required';
    return 'Blocked';
  }

  private get url(): string {
    return (
      this.auth.apiRoot + 'projects/' + encodeURIComponent(this.projectId) + '/mission-contracts/'
    );
  }

  private show(version: AuthorityVersion): void {
    this.version = version;
    this.selectRule(0);
    this.changeDetector.markForCheck();
  }

  private fail(message: string): void {
    this.error = message;
    this.loading = false;
    this.changeDetector.markForCheck();
  }

  private reset(): void {
    this.request?.unsubscribe();
    this.open = false;
    this.details = [];
    this.loading = false;
    this.directory = undefined;
    this.version = undefined;
    this.rule = undefined;
    this.error = '';
  }
}
