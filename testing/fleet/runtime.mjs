// Invoked by the isolated launcher inside one private Pi runtime.
import { readFileSync } from 'node:fs';
import { setTimeout as delay } from 'node:timers/promises';

const secret = readFileSync(process.env.SCHEMII_PI_PASSWORD_FILE, 'utf8').trim();
const previous = process.argv[2];
const until = Date.now() + 8000;
for (;;) {
  const response = await fetch('http://127.0.0.1:4097/runtime', {
    headers: { Authorization: `Bearer ${secret}` },
    signal: AbortSignal.timeout(1500),
    redirect: 'error',
  });
  const runtime = await response.json();
  if (!response.ok || runtime.protocol !== Number(process.env.FLEET_EXPECTED_PROTOCOL) || runtime.routeId !== process.env.SCHEMII_PI_ROUTE_ID ||
      !/^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(runtime.bootId)) {
    throw Error('Pi registration mismatch');
  }
  if (previous === undefined) {
    if (runtime.draining !== false) throw Error('Pi is not accepting new work');
    console.log(runtime.bootId);
    break;
  }
  if (runtime.bootId !== previous) throw Error('Pi changed during drain');
  if (runtime.draining === true && runtime.quiescent === true) break;
  if (Date.now() > until) throw Error('Pi drain did not complete');
  await delay(150);
}
