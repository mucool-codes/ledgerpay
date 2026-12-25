// Create and capture payments at a fixed arrival rate.
//
// "Fixed arrival rate" (an open model) means k6 starts RATE new payments every second whether or
// not earlier ones have finished, as real customers do. A closed loop would slow down together
// with the server and hide its slowness. If k6 cannot keep the rate up it counts
// dropped_iterations, and the run is judged as failed.
//
// Started by load/run.py, which writes /work/merchants.json and reads /work/summary.json.
import http from 'k6/http';
import { check } from 'k6';
import { Counter } from 'k6/metrics';
import exec from 'k6/execution';

const API = __ENV.API;
const RATE = Number(__ENV.RATE);
const RUN = __ENV.RUN;
const merchants = JSON.parse(open('/work/merchants.json'));
const unexpected = new Counter('unexpected_responses');

export const options = {
  scenarios: {
    warmup: {
      executor: 'constant-arrival-rate', rate: RATE, timeUnit: '1s', duration: __ENV.WARMUP,
      preAllocatedVUs: Math.max(20, RATE * 2), maxVUs: 2000, env: { PHASE: 'warmup' },
    },
    measured: {
      executor: 'constant-arrival-rate', rate: RATE, timeUnit: '1s', duration: __ENV.DURATION,
      startTime: __ENV.WARMUP, preAllocatedVUs: Math.max(20, RATE * 2), maxVUs: 2000,
      env: { PHASE: 'measured' },
    },
  },
  // Thresholds that are always true: naming a tagged metric here is how k6 is told to report it.
  thresholds: {
    'http_req_duration{scenario:measured,op:create}': ['max>=0'],
    'http_req_duration{scenario:measured,op:capture}': ['max>=0'],
    'http_reqs{scenario:measured}': ['count>=0'],
    'http_req_failed{scenario:measured}': ['rate>=0'],
    'unexpected_responses{scenario:measured}': ['count>=0'],
    'dropped_iterations{scenario:measured}': ['count>=0'],
  },
  summaryTrendStats: ['count', 'avg', 'med', 'p(95)', 'p(99)', 'max'],
  discardResponseBodies: false,
};

function post(path, body, key, merchant, op) {
  return http.post(`${API}${path}`, JSON.stringify(body), {
    headers: {
      Authorization: `Bearer ${merchant.key}`,
      'Content-Type': 'application/json',
      'Idempotency-Key': key,
    },
    tags: { op, name: op },
    timeout: '30s',
  });
}

export default function () {
  const n = exec.scenario.iterationInTest;
  const merchant = merchants[n % merchants.length];
  const id = `${RUN}-${__ENV.PHASE}-${n}`;
  const amount = 100 + (n * 7919) % 99900; // varied, so fee rounding is exercised too

  const created = post('/v1/payments', { amount }, `${id}-create`, merchant, 'create');
  const ok = check(created, { 'created and authorized': (r) => r.status === 201 && r.json('status') === 'authorized' });
  if (!ok) { unexpected.add(1); return; }
  const captured = post(`/v1/payments/${created.json('id')}/capture`, {}, `${id}-capture`, merchant, 'capture');
  if (!check(captured, { captured: (r) => r.status === 200 && r.json('status') === 'captured' })) unexpected.add(1);
}

export function handleSummary(data) {
  return { '/work/summary.json': JSON.stringify(data) };
}
