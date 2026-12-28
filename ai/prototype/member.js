import { randomUUID } from 'node:crypto';

const protocol = 1;
const uncharged = () => {};
const route = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;

export class PiMember {
  #draining = false;
  #working = 0;

  constructor(routeId, capacity = 4) {
    if (typeof routeId !== 'string' || !route.test(routeId) || !/[1-9a-f]/.test(routeId)
      || !Number.isInteger(capacity) || capacity < 1 || capacity > 1000) {
      throw new Error('Invalid Pi membership');
    }
    this.routeId = routeId;
    this.capacity = capacity;
    this.bootId = randomUUID();
  }

  static fromEnv(env) {
    const { SCHEMII_PI_ROUTE_ID: id, SCHEMII_PI_CAPACITY: slots } = env;
    if (id === undefined && slots === undefined) return undefined;
    if (slots !== undefined && !/^[1-9][0-9]*$/.test(slots)) throw new Error('Invalid Pi capacity');
    return new PiMember(id, slots === undefined ? undefined : Number(slots));
  }

  drain() { this.#draining = true; }
  get identity() { return [protocol, this.routeId, this.bootId].join('/'); }

  offer(login, models, refreshProviders) {
    return {
      protocol, routeId: this.routeId, bootId: this.bootId, draining: this.#draining,
      quiescent: this.#draining && !this.#working && !login.active,
      capacity: { work: this.capacity, login: login.limit },
      available: { work: this.capacity - this.#working, login: login.limit - login.active },
      models, refreshProviders,
    };
  }

  // A probe is advisory. Check and charge synchronously after request decoding.
  admit(path, login) {
    if (path === '/models' && this.#draining) return;
    if (path === '/logins' && (this.#draining || login.active >= login.limit)) return;
    if (path !== '/turns' && path !== '/models/refresh') return uncharged;
    if (this.#draining || this.#working >= this.capacity) return;
    this.#working++;
    return () => { this.#working--; };
  }
}
