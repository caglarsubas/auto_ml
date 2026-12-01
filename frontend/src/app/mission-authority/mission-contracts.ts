export type Layer = 'mandatory' | 'installation' | 'project' | 'mission';
export type Limit = 'max_actions' | 'max_runtime_seconds' | 'max_parallel_jobs';

export interface ActionRule {
  stage: string;
  action: string;
  mode: string;
  tool: string;
  partitions: string[];
  oversight_roles: string[];
  required_checks: string[];
  response_deadline_seconds: number;
  independent_oversight: boolean;
  on_unavailable: string;
  escalate_to: string;
  origins: Record<string, Layer>;
}

export interface AuthorityVersion {
  version_id: string | null;
  document: {
    dataset_id?: number;
    dataset_sha256?: string;
    prediction_contract_sha256?: string;
    training_sha256?: string;
  };
  receipt_sha256?: string;
  data_binding?: { training_options?: Record<string, unknown>; runtime_sha256?: string };
  resolution_sha256: string;
  sha256: string;
  effective_rules: ActionRule[];
  limits: Record<Limit, number>;
  limit_origins: Record<Limit, Layer>;
  policy_versions: Record<string, string>;
}

interface MissionSummary {
  version_id: string;
  recorded_at: string;
  dataset_id: number;
}

export interface MissionDirectory {
  installation_policy: AuthorityVersion;
  project_policy: AuthorityVersion;
  policy_conflict?: string;
  mission_specs: MissionSummary[];
}
