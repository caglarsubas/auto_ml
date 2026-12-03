import { test, expect, Page } from '@playwright/test';
import { API_BASE_URL, requireTestCredentials } from './fixtures/credentials';
import { readFile } from 'node:fs/promises';

async function signIn(page: Page, suffix = '-training') {
  const credentials = requireTestCredentials();
  await page.goto('/login');
  await page.getByLabel('Username', { exact: true }).fill(credentials.username + suffix);
  await page.getByLabel('Password', { exact: true }).fill(credentials.password);
  await page.getByRole('button', { name: 'Sign In', exact: true }).click();
  await expect(page).toHaveURL(/\/home$/);
}
async function open(page: Page, name: string) {
  const trigger = page.getByRole('button', { name: 'Training jobs for ' + name, exact: true });
  await trigger.press('Enter');
  const panel = page.getByRole('region', { name: 'Dataset training jobs', exact: true });
  await expect(panel).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(page.getByRole('button', { name: 'Close training panel' })).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(trigger).toBeFocused();
  await trigger.press('Enter');
  await expect(page.getByRole('heading', { name: 'Development training · ' + name })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Refresh jobs', exact: true })).toBeEnabled();
  await expect(page).toHaveURL(/dataset_id=\d+.*view=training/);
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Development training · ' + name })).toBeVisible();
  await expect(panel).not.toBeFocused();
}
async function fill(page: Page, regression = false) {
  await page
    .getByLabel('Task', { exact: true })
    .selectOption(regression ? 'regression' : 'classification');
  await page.getByLabel('Target column', { exact: true }).fill('outcome');
  if (!regression) await page.getByLabel('Positive class label', { exact: true }).fill('bad');
  await page
    .getByLabel('Business objective', { exact: true })
    .fill('Estimate synthetic development outcomes');
  await page
    .getByLabel('Development population', { exact: true })
    .fill('Synthetic development applicants');
  await page.getByLabel('Prediction horizon', { exact: true }).fill('12 months');
  await page
    .getByLabel('Outcome definition', { exact: true })
    .fill('Synthetic recorded event or value');
  await page
    .getByLabel('Label maturity and follow-up', { exact: true })
    .fill('Complete synthetic follow-up');
  await page
    .getByLabel('Primary metric', { exact: true })
    .selectOption(regression ? 'rmse' : 'roc_auc');
  await page.getByLabel('Numeric predictor columns', { exact: true }).fill('x\nz');
  await page
    .getByLabel('Validation strategy', { exact: true })
    .selectOption(regression ? 'group' : 'random');
  if (regression) await page.getByLabel('Group column', { exact: true }).fill('entity');
  await page.getByLabel('I confirm all rows belong', { exact: false }).check();
  await page.getByLabel('I confirm every selected predictor', { exact: false }).check();
}
async function preview(page: Page) {
  await expect(
    page.getByRole('button', { name: 'Prepare training preview', exact: true }),
  ).toBeEnabled();
  await page.getByRole('button', { name: 'Prepare training preview', exact: true }).focus();
  await expect(
    page.getByRole('button', { name: 'Prepare training preview', exact: true }),
  ).toBeFocused();
  const prepared = page.waitForResponse(
    (r) => r.url().includes('/training-input/') && r.request().method() === 'POST',
  );
  await page.keyboard.press('Enter');
  const response = await prepared;
  expect(response.status()).toBe(200);
  await expect(
    page.getByRole('heading', { name: '2. Review the exact plan', exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Queue reviewed training search', exact: true }),
  ).toBeDisabled();
  return { receipt: await response.json(), options: response.request().postDataJSON() };
}
async function finish(page: Page, job: any, testInfo: any) {
  await expect
    .poll(
      async () => (await (await page.request.get(API_BASE_URL + `jobs/${job.id}/`)).json()).state,
      { timeout: 30000 },
    )
    .toBe('succeeded');
  await page.getByRole('button', { name: 'Refresh jobs', exact: true }).click();
  await expect(page.locator('app-package-jobs')).toContainText('Job state: succeeded');
  await expect(page.locator('app-package-jobs')).toContainText('Development search:');
  const paired = page.getByText('Paired development comparison', { exact: true });
  await paired.click();
  await expect(page.getByRole('table', { name: 'Paired development fold scores' })).toBeVisible();
  const sensitivity = page.getByText('Fold sensitivity:');
  await expect(sensitivity).toBeVisible();
  await expect(sensitivity).toContainText('Sampling uncertainty is unavailable.');
  await expect(
    page.getByRole('button', { name: 'Use receipt for review action', exact: true }),
  ).toHaveCount(0);
  const downloaded = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download job receipt', exact: true }).focus();
  await page.keyboard.press('Enter');
  const download = await downloaded;
  expect(download.suggestedFilename()).toBe(`job-${job.id}.json`);
  const receipt = JSON.parse(await readFile((await download.path())!, 'utf8'));
  expect(receipt.result.candidates).toHaveLength(2);
  expect(receipt.result.paired_diagnostics).toMatchObject({
    status: 'completed',
    reference_max_depth: 1,
    candidate_max_depth: 2,
    sampling_uncertainty: { status: 'unavailable', reason_code: 'dependent_development_folds' },
  });
  expect(receipt.result.model_format).toBe('xgboost_json');
  expect(JSON.parse(receipt.result.model_json).learner).toBeDefined();
  expect(receipt.result.final_holdout_accessed).toBe(false);
  expect(receipt.result.model_adopted).toBe(false);
  expect(receipt.result.review_approved).toBe(false);
  expect(receipt.result.production_use_approved).toBe(false);
  await testInfo.attach('training-job-receipt', {
    body: JSON.stringify(receipt, null, 2),
    contentType: 'application/json',
  });
  return receipt;
}

test('developer reviews and queues binary search by keyboard and downloads native evidence', async ({
  page,
}, testInfo) => {
  const errors: string[] = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await signIn(page);
  await open(page, 'Training binary.csv');
  await fill(page);
  await page.getByText('Feature availability overrides', { exact: true }).click();
  await page.getByLabel('Explicitly available columns', { exact: true }).fill('x');
  const { receipt, options } = await preview(page);
  expect(receipt.prediction_contract.positive_class).toBe('bad');
  const reviewed = page.locator('app-training-launch .preview');
  await expect(reviewed).toContainText('Synthetic development applicants');
  await expect(reviewed).toContainText('12 months');
  await expect(reviewed).toContainText('Complete synthetic follow-up');
  await expect(
    reviewed.getByRole('list', { name: 'Accepted feature availability overrides' }),
  ).toContainText(/x\s*·\s*Available at prediction time/);
  await page.getByText('Exact declaration, row membership and runtime', { exact: true }).click();
  await expect(page.locator('app-training-launch pre')).toContainText(receipt.training_sha256);
  await page.getByText('Exact declaration, row membership and runtime', { exact: true }).click();
  await page.getByLabel('I reviewed this exact declaration', { exact: false }).check();
  await page.locator('app-training-launch .preview').screenshot({
    path: testInfo.outputPath('training-reviewed-preview.png'),
    animations: 'disabled',
  });
  const queued = page.waitForResponse(
    (r) => /\/jobs\/datasets\/\d+\/\?/.test(r.url()) && r.request().method() === 'POST',
  );
  await expect(
    page.getByRole('button', { name: 'Queue reviewed training search', exact: true }),
  ).toBeEnabled();
  await page.getByRole('button', { name: 'Queue reviewed training search', exact: true }).focus();
  await expect(
    page.getByRole('button', { name: 'Queue reviewed training search', exact: true }),
  ).toBeFocused();
  await page.keyboard.press('Enter');
  const response = await queued;
  expect(response.status()).toBe(202);
  const submitted = response.request().postDataJSON();
  expect(submitted).toEqual({
    ...options,
    request_id: expect.any(String),
    kind: receipt.kind,
    input_sha256: receipt.input_sha256,
    training_sha256: receipt.training_sha256,
  });
  const result = await finish(page, await response.json(), testInfo);
  expect(result.result.metric.primary_metric).toBe('roc_auc');
  expect(result.result.prediction_contract.positive_class).toBe('bad');
  expect(result.result.prediction_contract.feature_availability).toEqual({
    default: 'available_at_prediction',
    overrides: { x: 'available_at_prediction' },
  });
  await page.getByRole('button', { name: 'Close training panel', exact: true }).click();
  await open(page, 'Training binary.csv');
  await page.getByRole('button', { name: 'Open job ' + result.id, exact: true }).click();
  await expect(page.locator('app-package-jobs')).toContainText('Job state: succeeded');
  expect(errors).toEqual([]);
});

test('regression edit invalidates approval and uncertain admission retries the identical request', async ({
  page,
}, testInfo) => {
  await signIn(page);
  await open(page, 'Training regression.csv');
  await fill(page, true);
  await page.getByText('Feature availability overrides', { exact: true }).click();
  await page.getByLabel('Excluded columns', { exact: true }).fill('entity');
  await preview(page);
  await page.getByLabel('I reviewed this exact declaration', { exact: false }).check();
  await page
    .getByLabel('Business objective', { exact: true })
    .fill('Changed explicit development regression objective');
  await expect(page.getByRole('heading', { name: '2. Review the exact plan' })).toHaveCount(0);
  const { receipt } = await preview(page);
  expect(receipt.prediction_contract.task).toBe('regression');
  await page.getByLabel('I reviewed this exact declaration', { exact: false }).check();
  let firstBody: any;
  let firstId = '';
  await page.route(
    '**/api/jobs/datasets/*/?*',
    async (route) => {
      if (route.request().method() !== 'POST') return route.continue();
      firstBody = route.request().postDataJSON();
      const actual = await route.fetch();
      expect(actual.status()).toBe(202);
      firstId = (await actual.json()).id;
      await route.abort('failed'); // Real admitted request; only its response is lost.
    },
    { times: 1 },
  );
  await page.getByRole('button', { name: 'Queue reviewed training search', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('unconfirmed');
  await expect(page.getByLabel('Numeric predictor columns', { exact: true })).toBeDisabled();
  const retried = page.waitForResponse(
    (r) => /\/jobs\/datasets\/\d+\/\?/.test(r.url()) && r.request().method() === 'POST',
  );
  await page.getByRole('button', { name: 'Retry exact training request', exact: true }).click();
  const response = await retried;
  expect(response.status()).toBe(200);
  expect(response.request().postDataJSON()).toEqual(firstBody);
  const job = await response.json();
  expect(job.id).toBe(firstId);
  expect(job.replayed).toBe(true);
  const result = await finish(page, job, testInfo);
  expect(result.result.prediction_contract.task).toBe('regression');
  expect(result.result.prediction_contract.feature_availability.overrides).toEqual({
    entity: 'excluded',
  });
  expect(result.result.metric.primary_metric).toBe('rmse');
  expect(result.result.candidates[0].folds).toHaveLength(2);
  await page.screenshot({
    path: testInfo.outputPath('training-durable-result.png'),
    animations: 'disabled',
  });
});

test('reviewer can inspect history while launch and forged preview remain denied', async ({
  page,
}) => {
  await signIn(page, '-training-reviewer');
  await open(page, 'Training binary.csv');
  await expect(page.locator('app-training-launch form')).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Prepare training preview', exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByRole('heading', { name: 'Durable job history', exact: true }),
  ).toBeVisible();
  const datasets = await (await page.request.get(API_BASE_URL + 'declaration/')).json();
  const dataset = datasets.find((d: any) => d.original_name === 'Training binary.csv');
  const csrf = (await (await page.request.get(API_BASE_URL + 'auth/session/')).json()).csrf_token;
  const denied = await page.request.post(
    API_BASE_URL +
      `jobs/datasets/${dataset.id}/training-input/?project_id=${await page.getByLabel('Current project').inputValue()}`,
    {
      data: { data_role: 'development_only' },
      headers: { 'X-CSRFToken': csrf },
    },
  );
  expect(denied.status()).toBe(403);
  await page.route('**/api/projects/', (route) =>
    route.fulfill({ status: 503, contentType: 'application/json', body: '{}' }),
  );
  await page.getByRole('button', { name: 'Refresh access', exact: true }).click();
  await expect(page.locator('app-training-launch')).toHaveCount(0);
  await expect(page.getByLabel('Project datasets')).toHaveCount(0);
});

test('a developer records a one-action mission before training and a reviewer can inspect its authority', async ({
  page,
  browser,
  baseURL,
}) => {
  await signIn(page);
  const admissions: string[] = [];
  page.on('request', (r) => {
    if (r.method() === 'POST' && /\/jobs\/datasets\/\d+\/(\?|$)/.test(r.url()))
      admissions.push(r.url());
  });
  await open(page, 'Training binary.csv');
  await fill(page);
  await page
    .getByLabel('Business objective', { exact: true })
    .fill('Inspect a one-action synthetic training mission');
  const { receipt: training } = await preview(page);
  const panel = page.getByRole('region', { name: 'Training mission contract' });
  await panel.getByRole('button', { name: 'Prepare mission contract' }).click();
  await panel.getByLabel('Mission runtime limit (seconds)').fill('20');
  const recorded = page.waitForResponse(
    (r) => r.request().method() === 'POST' && r.url().endsWith('/mission-contracts/'),
  );
  await panel.getByRole('button', { name: 'Save training mission contract' }).press('Enter');
  const response = await recorded;
  expect(response.status()).toBe(201);
  const mission = await response.json();
  expect(mission.document).toMatchObject({
    dataset_id: response.request().postDataJSON().dataset_id,
    dataset_sha256: training.input_sha256,
    training_sha256: training.training_sha256,
    prediction_contract_sha256: training.prediction_contract.sha256,
    limits: { max_actions: 1, max_parallel_jobs: 1, max_runtime_seconds: 20 },
    actions: [{ stage: 'modeling', action: 'train', mode: 'hitl' }],
  });
  expect(mission.execution_authorized).toBe(false);
  await expect(panel.getByRole('status')).toContainText(mission.version_id);
  expect(admissions).toEqual([]);

  const reviewerContext = await browser.newContext({ baseURL });
  try {
    const reviewer = await reviewerContext.newPage();
    await signIn(reviewer, '-training-reviewer');
    await reviewer.getByRole('button', { name: 'Inspect mission authority' }).press('Enter');
    const inspector = reviewer.getByRole('region', { name: 'Mission authority' });
    await inspector.getByLabel('Policy or saved mission').selectOption(mission.version_id);
    const rule = inspector.getByRole('table', { name: 'modeling · train' });
    await expect(
      rule.getByRole('row', { name: 'Oversight Human approval required mission', exact: true }),
    ).toBeVisible();
    await expect(
      rule.getByRole('row', { name: /Required checks.*prediction contract.*mandatory/ }),
    ).toBeVisible();
    await expect(inspector.getByRole('table', { name: 'Aggregate limits' })).toContainText('20');
    await inspector.getByText('Policy version fingerprints', { exact: true }).click();
    await expect(inspector).toContainText(training.prediction_contract.sha256);
    await expect(inspector).toContainText(training.input_sha256);
    await expect(inspector).toContainText(training.training_sha256);
    await expect(inspector).toContainText(mission.receipt_sha256);
    await inspector.getByLabel('Policy or saved mission').selectOption('installation');
    await expect(inspector.getByText(training.input_sha256)).toHaveCount(0);
  } finally {
    await reviewerContext.close();
  }
});

type MissionGrantType = 'exact' | 'bounded' | 'standing';

async function recordMission(page: Page, type: MissionGrantType, objective: string) {
  await signIn(page);
  await open(page, 'Training binary.csv');
  await fill(page);
  await page.getByLabel('Business objective', { exact: true }).fill(objective);
  const { receipt: previewReceipt, options } = await preview(page);
  const form = page.getByRole('region', { name: 'Training mission contract' });
  await form.getByRole('button', { name: 'Prepare mission contract' }).click();
  if (type === 'standing') await form.getByLabel('Training oversight').selectOption('hotl');
  if (type !== 'exact') await form.getByLabel('Maximum training actions').fill('2');
  const recorded = page.waitForResponse(
    (r) => r.request().method() === 'POST' && r.url().endsWith('/mission-contracts/'),
  );
  await form.getByRole('button', { name: 'Save training mission contract' }).click();
  const missionResponse = await recorded;
  expect(missionResponse.status()).toBe(201);
  const mission = await missionResponse.json();
  expect(mission.document.training_sha256).toBe(previewReceipt.training_sha256);
  expect(mission.data_binding.training_options).toEqual(options);
  await expect(page.getByRole('button', { name: 'Queue reviewed training search' })).toBeDisabled();
  await form.getByRole('button', { name: 'Open this mission’s authority' }).click();
  await expect(page.getByRole('button', { name: 'Close mission authority' })).toBeFocused();
  return { mission, options, savedRequest: missionResponse.request().postDataJSON() };
}
async function inspect(as: Page, missionId: string) {
  await as.getByRole('button', { name: 'Inspect mission authority' }).click();
  await as.getByLabel('Policy or saved mission').selectOption(missionId);
  return as.getByRole('region', { name: 'Training execution authority' });
}
const nextDecision = (as: Page, operation: string) =>
  as.waitForResponse(
    (r) =>
      r.request().method() === 'POST' &&
      r.url().endsWith('/grants/') &&
      r.request().postDataJSON().operation === operation,
  );

async function proposeGrant(page: Page, type: MissionGrantType, rationale: string) {
  const maker = page.getByRole('region', { name: 'Training execution authority' });
  if (!(await maker.getByLabel('Why is this training needed?').isVisible())) {
    await maker.getByText('Propose training authority', { exact: true }).click();
  }
  if (type === 'bounded') await maker.getByLabel('Authority requested').selectOption('bounded');
  if (type !== 'exact') await maker.getByLabel('Maximum uses').fill('2');

  await maker.getByLabel('Why is this training needed?').fill(rationale);
  await maker
    .getByLabel('What do you expect this run to produce?')
    .fill('Produce a reproducible synthetic development fit.');
  await maker
    .getByLabel('Alternatives you considered')
    .fill('Keep the current model and defer this fit.');
  const requested = nextDecision(page, 'propose');
  await maker.getByRole('button', { name: 'Request independent approval' }).press('Enter');
  const proposalResponse = await requested;
  expect(proposalResponse.ok()).toBe(true);
  const proposal = await proposalResponse.json();
  expect(proposal).toMatchObject({
    grant_type: type,
    status: 'pending',
    can_approve: false,
    proposal_context: {
      source: 'developer',
      rationale,
      expected_effect: 'Produce a reproducible synthetic development fit.',
      alternatives: ['Keep the current model and defer this fit.'],
    },
  });
  await expect(maker.getByRole('heading', { name: /Awaiting independent approval/ })).toBeVisible();
  await expect(maker.getByRole('button', { name: /Queue training under/ })).toHaveCount(0);

  return { maker, proposal };
}
for (const type of ['exact', 'bounded', 'standing'] as const) {
  test(`mission ${type} authority requires independent review before training`, async ({
    page,
    browser,
    baseURL,
  }) => {
    const rationale = 'Compare the saved synthetic ' + type + ' plan on development folds.';
    const { mission, options } = await recordMission(
      page,
      type,
      'Review synthetic training under a ' + type + ' mission grant',
    );
    const { maker, proposal } = await proposeGrant(page, type, rationale);
    const context = await browser.newContext({ baseURL });
    try {
      const reviewer = await context.newPage();
      await signIn(reviewer, '-training-reviewer');
      const oversight = await inspect(reviewer, mission.version_id);
      await oversight.getByLabel('Proposal or grant').selectOption(proposal.grant_id);
      await expect(oversight.getByText(rationale, { exact: true })).toBeVisible();
      await expect(
        oversight.getByText('Keep the current model and defer this fit.', { exact: true }),
      ).toBeVisible();
      await oversight.getByText('Grant evidence and bindings').click();
      await expect(oversight).toContainText(mission.receipt_sha256);
      await expect(oversight).toContainText(proposal.receipt_sha256);
      const approve = oversight.getByRole('button', {
        name:
          type === 'standing' ? 'Issue supervised standing grant' : 'Approve training authority',
      });
      await expect(approve).toBeDisabled();
      await oversight
        .getByLabel('Decision reason', { exact: true })
        .fill('The pinned development scope and budget are suitable for this exercise.');
      await oversight.getByLabel('I have reviewed this mission').check();
      await expect(approve).toBeEnabled();
      const approval = nextDecision(reviewer, 'approve');
      await approve.press('Enter');
      const approvalResponse = await approval;
      expect(approvalResponse.status(), (await approvalResponse.json()).error_code).toBe(201);
      expect(approvalResponse.request().postDataJSON().expected_receipt_sha256).toBe(
        proposal.receipt_sha256,
      );
      const grant = await approvalResponse.json();
      expect(grant.approved_by_actor_id).not.toEqual(grant.issued_to_actor_id);
      expect(grant.grant_sha256).toBe(grant.receipt_sha256);
      expect(grant.decision_rationale).toBe(
        'The pinned development scope and budget are suitable for this exercise.',
      );
      await expect(oversight.getByRole('button', { name: /Queue training under/ })).toHaveCount(0);
      if (type === 'standing') {
        await expect(
          oversight.getByRole('button', { name: 'Record supervisor check-in' }),
        ).toBeEnabled();
        const renewed = nextDecision(reviewer, 'check_in');
        await oversight.getByRole('button', { name: 'Record supervisor check-in' }).press('Enter');
        const checkInResponse = await renewed;
        expect(checkInResponse.ok()).toBe(true);
        const checkIn = await checkInResponse.json();
        expect(checkIn.receipt_sha256).not.toBe(grant.receipt_sha256);
        expect(checkIn.grant_sha256).toBe(grant.grant_sha256);
      }
      async function refreshMaker() {
        await page.bringToFront();
        const [current] = await Promise.all([
          page.waitForResponse(
            (r) => r.request().method() === 'GET' && r.url().endsWith('/grants/'),
          ),
          maker.getByRole('button', { name: 'Refresh grant status' }).click(),
        ]);
        expect(current.ok()).toBe(true);
        await expect(maker.getByRole('button', { name: 'Refresh grant status' })).toBeEnabled();
      }
      await refreshMaker();
      async function queueAndVerify() {
        const launch = maker.getByRole('button', { name: 'Queue training under this grant' });
        await expect(launch).toBeEnabled();
        const queued = page.waitForResponse(
          (r) => r.request().method() === 'POST' && /\/jobs\/datasets\/\d+\/\?/.test(r.url()),
        );
        await launch.click();
        const admitted = await queued;
        const job = await admitted.json();
        expect(admitted.status(), job.error_code).toBe(202);
        expect(admitted.request().postDataJSON()).toMatchObject({
          ...options,
          request_id: type === 'exact' ? grant.exact_job_id : job.id,
          mission_authority: { grant_id: grant.grant_id, grant_sha256: grant.grant_sha256 },
        });
        await expect
          .poll(
            async () => {
              const receipt = await (
                await page.request.get(API_BASE_URL + `jobs/${job.id}/`)
              ).json();
              return [receipt.state, receipt.reason_code].filter(Boolean).join(' ');
            },
            { timeout: 30000 },
          )
          .toBe('succeeded');
        await refreshMaker();
        const history = maker.getByRole('table', { name: 'Training jobs under this grant' });
        await expect(history.getByRole('row', { name: new RegExp(job.id) })).toContainText(
          'succeeded',
        );
        if (type === 'exact') {
          const readback = page.waitForResponse(
            (r) =>
              r.request().method() === 'GET' &&
              new URL(r.url()).pathname.endsWith('/jobs/' + job.id + '/'),
          );
          await history
            .getByRole('row', { name: new RegExp(job.id) })
            .getByRole('button', { name: 'View evidence' })
            .click();
          const evidence = maker.getByRole('region', {
            name: 'Decision evidence for job ' + job.id,
          });
          const receipt = await (await readback).json();
          const terminal = receipt.events.find(
            (event: { detail: { decision?: { state: string } } }) =>
              event.detail.decision?.state === 'succeeded',
          );
          expect(terminal.detail.decision).toMatchObject({
            proposal_sha256: proposal.receipt_sha256,
            approval_sha256: grant.grant_sha256,
            proposal_actor_id: proposal.issued_to_actor_id,
            approving_actor_id: grant.approved_by_actor_id,
            result_sha256: receipt.result_sha256,
          });
          await evidence
            .getByText('Evidence for revision ' + terminal.revision, { exact: true })
            .click();
          await expect(evidence.getByText(receipt.result_sha256, { exact: true })).toBeVisible();
          await expect(
            evidence.getByText('Development candidate published', { exact: true }),
          ).toBeVisible();
        }
        return job.id;
      }
      const firstJob = await queueAndVerify();
      if (type === 'bounded') {
        const execution = page.getByRole('region', { name: 'Mission execution', exact: true });
        await page.getByRole('button', { name: 'Inspect mission execution' }).press('Enter');
        const budget = execution.getByRole('table', { name: 'Shared mission budget' });
        const actionsUsed = budget
          .getByRole('row', { name: /Training actions/ })
          .getByRole('cell')
          .first();
        await expect(actionsUsed).toHaveText('1');
        const completedJob = execution.getByRole('listitem').filter({ hasText: firstJob });
        await expect(completedJob).toContainText('published');
        const control = async (op: 'pause' | 'resume' | 'cancel') => {
          const label = op[0].toUpperCase() + op.slice(1) + ' mission';
          await execution.getByRole('button', { name: label, exact: true }).press('Enter');
          await expect(execution.getByRole('heading', { name: label, exact: true })).toBeFocused();
          const received = page.waitForResponse(
            (r) => r.request().method() === 'POST' && r.url().endsWith('/execution/'),
          );
          await execution.getByRole('button', { name: 'Confirm ' + op }).press('Enter');
          const response = await received;
          expect(response.status()).toBe(201);
          const json = await response.json();
          expect(json.receipt.operation).toBe(op);
          await expect(execution).toContainText('Mission state ' + json.state);
          return json.receipt;
        };
        await control('pause');
        await expect(
          maker.getByText('The mission is paused. Resume it before launching training.'),
        ).toBeVisible();
        await expect(
          maker.getByRole('button', { name: 'Queue training under this grant' }),
        ).toHaveCount(0);
        await reviewer.getByRole('button', { name: 'Inspect mission execution' }).press('Enter');
        const oversightPanel = reviewer.getByRole('region', {
          name: 'Mission execution',
          exact: true,
        });
        await expect(oversightPanel).toContainText('Mission state paused');
        await expect(
          oversightPanel.getByRole('button', { name: /(?:Resume|Cancel) mission/ }),
        ).toHaveCount(0);
        await control('resume');
        await refreshMaker();
        await maker.getByText('Delegate from a parent job', { exact: true }).click();
        await expect(maker.locator('#mission-parent-jobs option')).toHaveAttribute(
          'value',
          firstJob,
        );
        await maker.getByLabel('Parent training job').fill(firstJob);
        const child = await queueAndVerify();
        expect(child).not.toBe(firstJob);
        await execution.getByRole('button', { name: 'Refresh execution status' }).press('Enter');
        await expect(actionsUsed).toHaveText('2');
        const childEvidence = execution.getByRole('listitem').filter({ hasText: child });
        await expect(childEvidence).toContainText(firstJob);
        await expect(childEvidence).toContainText('published');
        const final = await control('cancel');
        await reviewer.reload();
        await inspect(reviewer, mission.version_id);
        await reviewer.getByRole('button', { name: 'Inspect mission execution' }).press('Enter');
        await expect(oversightPanel).toContainText('Mission state cancelled');
        await oversightPanel
          .getByText('Last intervention · Cancel mission', { exact: true })
          .click();
        await expect(oversightPanel).toContainText(final.receipt_sha256);
        await expect(
          oversightPanel.getByRole('row', { name: /^Published/ }).getByRole('cell'),
        ).toHaveText(['2', '2']);
      }
      if (type === 'standing') {
        await expect(
          maker.getByRole('button', { name: 'Queue training under this grant' }),
        ).toBeEnabled();
        await expect(
          oversight.getByRole('button', { name: 'Revoke training authority' }),
        ).toBeEnabled();
        await reviewer.bringToFront();
        const revoked = nextDecision(reviewer, 'revoke');
        await oversight.getByRole('button', { name: 'Revoke training authority' }).press('Enter');
        expect((await revoked).ok()).toBe(true);
        await refreshMaker();
        await expect(maker.getByRole('heading', { name: /Revoked/ })).toBeVisible();
      }
      await expect(
        maker.getByRole('button', { name: 'Queue training under this grant' }),
      ).toHaveCount(0);
    } finally {
      await context.close();
    }
  });
}

test('a reviewer rejects a training proposal and the developer withdraws a separate proposal without dispatch', async ({
  page,
  browser,
  baseURL,
}) => {
  const { mission } = await recordMission(
    page,
    'exact',
    'Verify independent negative decisions without execution.',
  );
  const { maker, proposal } = await proposeGrant(
    page,
    'exact',
    'Review an unexecuted synthetic fit.',
  );
  const context = await browser.newContext({ baseURL });
  try {
    const reviewer = await context.newPage();
    await signIn(reviewer, '-training-reviewer');
    const oversight = await inspect(reviewer, mission.version_id);
    await oversight.getByLabel('Proposal or grant').selectOption(proposal.grant_id);
    const reject = oversight.getByRole('button', { name: 'Reject proposal' });
    await expect(reject).toBeDisabled();
    const declineReason = 'The proposed fit needs a narrower development scope.';
    await oversight.getByLabel('Decision reason', { exact: true }).fill(declineReason);
    const rejected = nextDecision(reviewer, 'reject');
    await reject.click();
    const refusal = await (await rejected).json();
    expect(refusal).toMatchObject({
      status: 'rejected',
      decision_rationale: declineReason,
      jobs: [],
    });
    await expect(oversight.getByRole('heading', { name: /Rejected/ })).toBeVisible();
    await page.bringToFront();
    await maker.getByRole('button', { name: 'Refresh grant status' }).click();
    await expect(maker.getByRole('heading', { name: /Rejected/ })).toBeVisible();
    await expect(maker).toContainText(declineReason);
    const { proposal: other } = await proposeGrant(
      page,
      'exact',
      'Request review of the separately scoped follow-up.',
    );
    expect(other.grant_id).not.toBe(proposal.grant_id);
    expect(other.can_abandon).toBe(true);
    const withdraw = maker.getByRole('button', { name: 'Withdraw proposal' });
    await expect(withdraw).toBeDisabled();
    const withdrawalReason = 'Defer training until the scope is revised.';
    await maker.getByLabel('Decision reason', { exact: true }).fill(withdrawalReason);
    const abandoned = nextDecision(page, 'abandon');
    await withdraw.click();
    const disposition = await (await abandoned).json();
    expect(disposition).toMatchObject({
      status: 'abandoned',
      decision_rationale: withdrawalReason,
      jobs: [],
    });
    await expect(maker.getByRole('heading', { name: /Withdrawn by proposer/ })).toBeVisible();
    await expect(maker).toContainText(withdrawalReason);
    await expect(
      maker.getByRole('button', { name: 'Queue training under this grant' }),
    ).toHaveCount(0);
  } finally {
    await context.close();
  }
});

test('an independent reviewer appends a correction and recovers the redacted history from its replay link', async ({
  page,
  browser,
  baseURL,
}) => {
  const { savedRequest } = await recordMission(
    page,
    'exact',
    'Inspect the append-only synthetic record.',
  );
  // The standard training form creates a one-action mission. Seed a second, valid mission
  // through the authenticated API to exercise navigation from a non-training rule.
  const project = savedRequest.document.project_id;
  const csrf = (await (await page.request.get(API_BASE_URL + 'auth/session/')).json()).csrf_token;
  const saved = await page.request.post(
    API_BASE_URL + 'projects/' + project + '/mission-contracts/',
    {
      data: {
        ...savedRequest,
        request_id: crypto.randomUUID(),
        document: {
          ...savedRequest.document,
          actions: [
            { stage: 'business_understanding', action: 'accept_requirements' },
            ...savedRequest.document.actions,
          ],
        },
      },
      headers: { 'X-CSRFToken': csrf },
    },
  );
  expect(saved.status()).toBe(201);
  const mission = await saved.json();
  await page.goto('/home');
  await inspect(page, mission.version_id);
  await page.getByLabel('Stage and action').selectOption({ label: 'modeling · train' });
  const privateNote = 'Synthetic proposal context visible in the grant workspace.';
  const { proposal } = await proposeGrant(page, 'exact', privateNote);
  await proposeGrant(page, 'exact', 'Read another proposal for the same synthetic mission.');
  const reviewerContext = await browser.newContext({ baseURL });
  try {
    const reviewer = await reviewerContext.newPage();
    await signIn(reviewer, '-training-reviewer');
    await inspect(reviewer, mission.version_id);
    await reviewer.getByRole('button', { name: 'Open decision history' }).press('Enter');
    const history = reviewer.getByRole('region', { name: 'Mission decision history' });
    const source = history
      .getByRole('listitem', { name: 'Training proposed', exact: true })
      .filter({ hasText: proposal.grant_id });
    await source.getByText('Evidence for Training proposed', { exact: true }).click();
    await expect(source).toContainText(proposal.receipt_sha256);
    await expect(history).not.toContainText(privateNote);
    await expect(
      reviewer.getByRole('region', { name: 'Training execution authority' }),
    ).toHaveCount(0);
    await source.getByRole('button', { name: 'Inspect original proposal' }).press('Enter');
    const original = reviewer.getByLabel('Proposal or grant');
    await expect(original).toBeFocused();
    await expect(original).toHaveValue(proposal.grant_id);
    await expect(reviewer.getByText(privateNote, { exact: true })).toBeVisible();
    await source.getByRole('button', { name: 'Correct this record' }).press('Enter');
    const form = history.getByRole('form', { name: 'Append a correction' });
    await form.getByLabel('Correction to record').selectOption('exploratory_only');
    const written = reviewer.waitForResponse(
      (r) => r.request().method() === 'POST' && new URL(r.url()).pathname.endsWith('/history/'),
    );
    await form.getByRole('button', { name: 'Append correction' }).press('Enter');
    const response = await written;
    expect(response.status()).toBe(201);
    const { event } = await response.json();
    expect(event).toMatchObject({
      kind: 'correction',
      details: {
        aspect: 'interpretation',
        replacement: 'exploratory_only',
        target_event_id: response.request().postDataJSON().target_event_id,
      },
    });
    const replayLink = await history
      .getByRole('link', { name: 'Replay this mission from the beginning' })
      .getAttribute('href');
    expect(replayLink).toContain('mission_history=' + mission.version_id);
    await reviewer.close();
    const returned = await reviewerContext.newPage();
    await returned.goto(replayLink!);
    const replay = returned.getByRole('region', { name: 'Mission decision history' });
    await expect(
      replay
        .getByRole('listitem', { name: 'Training proposed', exact: true })
        .filter({ hasText: proposal.grant_id }),
    ).toBeVisible();
    const correction = replay.getByRole('listitem', { name: 'Correction recorded', exact: true });
    await correction.getByText('Evidence for Correction recorded', { exact: true }).click();
    await expect(correction).toContainText(event.details.target_sha256);
    await expect(correction).toContainText('Exploratory only');
    await expect(replay).not.toContainText(privateNote);
    await page.bringToFront();
    await page.getByRole('button', { name: 'Open decision history' }).press('Enter');
    const developerHistory = page.getByRole('region', { name: 'Mission decision history' });
    await expect(
      developerHistory.getByRole('listitem', { name: 'Correction recorded', exact: true }),
    ).toBeVisible();
    await expect(developerHistory.getByRole('button', { name: 'Correct this record' })).toHaveCount(
      0,
    );
  } finally {
    await reviewerContext.close();
  }
});
