// Gateway overhead benchmark (k6, https://k6.io).
//
// Sends the same chat completion directly to the mock upstream and through the edge
// guard, so the difference is what the guard adds end to end (network hop
// included). Also records the guard's self-reported X-Gateway-Overhead-Ms.
//
//   docker compose -f docker-compose.yml -f bench/docker-compose.bench.yml up -d --build
//   k6 run bench/k6-gateway-overhead.js
//   k6 run -e RATE=200 -e DURATION=5m bench/k6-gateway-overhead.js
//
// Thresholds encode the SLO: guard overhead p50 <= 5 ms and p99 <= 25 ms.
import http from 'k6/http';
import { check } from 'k6';
import { Trend } from 'k6/metrics';

const EDGE_URL = __ENV.EDGE_URL || 'http://localhost:8081';
const MOCK_URL = __ENV.MOCK_URL || 'http://localhost:8099';
const KEY = __ENV.VIRTUAL_KEY || 'vk-bench-key';
const RATE = Number(__ENV.RATE || 100);
const DURATION = __ENV.DURATION || '2m';

const guardOverhead = new Trend('guard_overhead_ms', true);
const viaEdge = new Trend('via_edge_ms', true);
const direct = new Trend('direct_ms', true);

export const options = {
  scenarios: {
    direct: { executor: 'constant-arrival-rate', rate: RATE, timeUnit: '1s', duration: DURATION, preAllocatedVUs: 50, exec: 'directCall' },
    edge: { executor: 'constant-arrival-rate', rate: RATE, timeUnit: '1s', duration: DURATION, preAllocatedVUs: 50, exec: 'edgeCall' },
  },
  thresholds: {
    'guard_overhead_ms': ['p(50)<=5', 'p(99)<=25'],
    'checks': ['rate>0.999'],
  },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'],
};

const body = JSON.stringify({
  model: 'claude-sonnet-5-5',
  messages: [{ role: 'system', content: 'You are a support assistant.'.repeat(40) }, { role: 'user', content: 'hi' }],
});

export function directCall() {
  const res = http.post(`${MOCK_URL}/v1/chat/completions`, body, { headers: { 'Content-Type': 'application/json' } });
  check(res, { 'direct 200': (r) => r.status === 200 });
  direct.add(res.timings.duration);
}

export function edgeCall() {
  const res = http.post(`${EDGE_URL}/v1/chat/completions`, body, {
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${KEY}`, 'x-llm-use-case': 'uc-bench' },
  });
  check(res, { 'edge 200': (r) => r.status === 200 });
  viaEdge.add(res.timings.duration);
  const overhead = Number(res.headers['X-Gateway-Overhead-Ms']);
  if (!Number.isNaN(overhead)) guardOverhead.add(overhead);
}

export function handleSummary(data) {
  const v = (name, stat) => (data.metrics[name] ? data.metrics[name].values[stat] : NaN);
  const added = { p50: v('via_edge_ms', 'p(50)') - v('direct_ms', 'p(50)'), p99: v('via_edge_ms', 'p(99)') - v('direct_ms', 'p(99)') };
  const result = {
    rate_per_second: RATE,
    duration: DURATION,
    guard_overhead_ms: { p50: v('guard_overhead_ms', 'p(50)'), p95: v('guard_overhead_ms', 'p(95)'), p99: v('guard_overhead_ms', 'p(99)') },
    added_latency_ms: added,
  };
  return { stdout: JSON.stringify(result, null, 2) + '\n', 'build/bench/k6-result.json': JSON.stringify(result, null, 2) };
}
