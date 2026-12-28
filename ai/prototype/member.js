import { randomUUID } from 'node:crypto';

const protocol = 2;
const paths = { turn: '/turns', refresh: '/models/refresh', login: '/logins' };
const route = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;

export class PiMember {
  #draining = false;
  #claims = new Map();
  #working = 0;
  #logins = 0;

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
  get draining() { return this.#draining; }
  get identity() { return [protocol, this.routeId, this.bootId].join('/'); }

  offer(login, models, refreshProviders) {
    return {
      protocol, routeId: this.routeId, bootId: this.bootId, draining: this.#draining,
      quiescent: this.#draining && !this.#claims.size && !login.active,
      capacity: { work: this.capacity, login: login.limit },
      available: { work: this.capacity - this.#working, login: login.limit - login.active - this.#logins },
      models, refreshProviders,
    };
  }

  // A short-lived slot is not provider dispatch. The app persists this
  // server-generated ID before it submits any credentials. Never accept a
  // second submission, even after cancellation or long network delays.
  claim({ operation, owner }, login) {
    if (this.#draining || typeof operation !== 'string' || !Object.hasOwn(paths, operation)
        || typeof owner !== 'string' || !owner || owner.length > 128) return;
    if (operation === 'login') {
      if (this.#logins + login.active >= login.limit) return;
      this.#logins++;
    } else {
      if (this.#working >= this.capacity) return;
      this.#working++;
    }
    const id = randomUUID();
    const release = () => {
      if (!this.#claims.delete(id)) return;
      clearTimeout(timer);
      if (operation === 'login') this.#logins--;
      else this.#working--;
    };
    const timer = setTimeout(release, 15000).unref();
    this.#claims.set(id, { owner, operation, release, timer, until: performance.now() + 15000 });
    return { id };
  }

  start(path, { operationId, owner }) {
    const claim = this.#claims.get(operationId);
    if (!claim || claim.controller || claim.owner !== owner || paths[claim.operation] !== path) return;
    if (performance.now() >= claim.until) { claim.release(); return; }
    clearTimeout(claim.timer);
    claim.controller = new AbortController();
    return claim;
  }

  stop({ id, owner, operation }, login) {
    if (typeof id !== 'string' || !route.test(id) || typeof owner !== 'string'
        || typeof operation !== 'string' || !Object.hasOwn(paths, operation)) return;
    const claim = this.#claims.get(id);
    if (claim) {
      if (claim.owner !== owner || claim.operation !== operation) return;
      if (claim.controller) {
        claim.controller.abort();
        return { status: 'requested' };
      }
      claim.release();
    } else if (operation === 'login') {
      // A started login outlives its admission call and is held by the service.
      try { login.cancel({ owner, id }); }
      catch (error) { if (error.code !== 'not_found') throw error; }
    }
    return { status: 'joined' };
  }
}
