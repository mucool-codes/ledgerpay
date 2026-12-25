// The retry storm: COPIES clients all send the same payment at the same moment, for PAYMENTS
// different payments. Each client keeps retrying with the same Idempotency-Key until it gets a
// final answer, then all of them capture the payment in the same way.
//
// Default: 1,000 payments x 10 copies = 10,000 clients, one k6 virtual user each, all released
// at the same instant. load/run.py then counts what the ledger and the bank really recorded.
import http from 'k6/http';
import { sleep } from 'k6';
import { Counter } from 'k6/metrics';

const API = __ENV.API;
const RUN = __ENV.RUN;
const PAYMENTS = Number(__ENV.PAYMENTS);
const COPIES = Number(__ENV.COPIES);
const merchants = JSON.parse(open('/work/merchants.json'));

const answers = new Counter('answers');       // every response, by status
const finished = new Counter('finished');     // clients that got a final answer, by step
const gaveUp = new Counter('gave_up');

const STATUSES = ['0', '200', '201', '409', '429', '500', '502', '503'];
const thresholds = { 'finished{step:create}': ['count>=0'], 'finished{step:capture}': ['count>=0'] };
for (const s of STATUSES) {
  for (const step of ['create', 'capture']) thresholds[`answers{step:${step},status:${s}}`] = ['count>=0'];
}

export const options = {
  scenarios: {
    storm: { executor: 'per-vu-iterations', vus: PAYMENTS * COPIES, iterations: 1, maxDuration: '15m' },
  },
  thresholds,
  setupTimeout: '60s',
  summaryTrendStats: ['count', 'avg', 'med', 'p(95)', 'p(99)', 'max'],
};

// All virtual users exist before any of them starts, then wait for the same moment.
export function setup() { return { go: Date.now() + Number(__ENV.LEAD_MS) }; }

function until(step, path, body, key, merchant) {
  for (let attempt = 1; attempt <= 200; attempt += 1) {
    const r = http.post(`${API}${path}`, JSON.stringify(body), {
      headers: {
        Authorization: `Bearer ${merchant.key}`,
        'Content-Type': 'application/json',
        'Idempotency-Key': key,
      },
      tags: { name: step },
      timeout: '60s',
    });
    answers.add(1, { step, status: String(r.status) });
    if (r.status === 200 || r.status === 201) { finished.add(1, { step }); return r; }
    // 409 in progress, 429 too fast, 5xx or no answer: a careful client waits and retries.
    const wait = Number(r.headers['Retry-After'] || 0);
    sleep(Math.max(wait, Math.min(5, 0.2 * attempt)) * (0.5 + Math.random()));
  }
  gaveUp.add(1, { step });
  return null;
}

export default function (data) {
  const n = (__VU - 1) % PAYMENTS;
  const merchant = merchants[n % merchants.length];
  sleep(Math.max(0, data.go - Date.now()) / 1000);
  const created = until('create', '/v1/payments', { amount: 10000 + n }, `${RUN}-${n}-create`, merchant);
  if (created === null) return;
  until('capture', `/v1/payments/${created.json('id')}/capture`, {}, `${RUN}-${n}-capture`, merchant);
}

export function handleSummary(data) {
  return { '/work/summary.json': JSON.stringify(data) };
}
