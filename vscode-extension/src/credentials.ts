// Caches the CLI's token and its profile's endpoint, always as a pair: until 60 s before its expiry, and at most 4 minutes so a renewal or sign-in is
// picked up soon. Concurrent requests share one CLI call.
import type { CliAccess } from "./cli";

export const MAX_CACHE_SECONDS = 240;
export const MINIMUM_VALIDITY_SECONDS = 60;

export class AccessCache {
  private cached: { access: CliAccess; until: number } | undefined;
  private pending: Promise<CliAccess> | undefined;

  constructor(private readonly fetch: () => Promise<CliAccess>, private readonly now: () => number = () => Date.now() / 1000) {}

  async get(): Promise<CliAccess> {
    if (this.cached && this.now() < this.cached.until) return this.cached.access;
    this.pending ??= this.fetch().finally(() => (this.pending = undefined));
    const access = await this.pending;
    const fetched = this.now();
    const expiry = access.expires_at === null ? Infinity : access.expires_at - MINIMUM_VALIDITY_SECONDS;
    this.cached = { access, until: Math.min(fetched + MAX_CACHE_SECONDS, expiry) };
    return access;
  }

  /** Forget the token and its endpoint, e.g. after the gateway answered 401. */
  invalidate(): void {
    this.cached = undefined;
  }
}
