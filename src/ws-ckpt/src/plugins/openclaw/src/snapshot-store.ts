/**
 * In-memory snapshot cache for the ws-ckpt plugin.
 *
 * Maintains a lightweight list of known snapshots so that the plugin
 * can quickly look up the most recent checkpoint without issuing a
 * CLI call on every hook invocation.
 */

import type { SnapshotInfo } from "./types.js";

/**
 * In-memory snapshot store.
 *
 * This is **not** a persistent database — it mirrors the snapshot list
 * obtained from `ws-ckpt list` and is updated whenever the plugin
 * creates, deletes, or lists snapshots.
 */
export interface RefreshToken {
  readonly id: number;
  readonly startRevision: number;
  readonly listSeq: number;
}

export class SnapshotStore {
  private snapshots: SnapshotInfo[] = [];
  private cacheRevision = 0;
  private nextListSeq = 0;
  private lastCommittedListSeq = 0;
  private nextRefreshId = 0;
  private activeRefreshes = new Map<number, RefreshToken>();
  private mutations = new Map<string, { revision: number; snapshot?: SnapshotInfo }>();

  /** A pending list may replace the cache only while this revision is unchanged. */
  public get revision(): number {
    return this.cacheRevision;
  }

  /** Allocate a monotonic list sequence number before starting an async `list` call. */
  public nextListSequence(): number {
    return ++this.nextListSeq;
  }

  /**
   * Begin tracking an in-flight refresh (`cleanup` / `rollback`) so concurrent
   * mutations are recorded only while needed and stale refreshes cannot
   * overwrite a newer completed list.
   */
  public beginRefresh(): RefreshToken {
    const token: RefreshToken = {
      id: ++this.nextRefreshId,
      startRevision: this.cacheRevision,
      listSeq: ++this.nextListSeq,
    };
    this.activeRefreshes.set(token.id, token);
    return token;
  }

  /** Release an in-flight refresh token and prune mutation history no longer needed. */
  public endRefresh(token: RefreshToken): void {
    this.activeRefreshes.delete(token.id);
    this.pruneMutations();
  }

  /**
   * Commit a completed refresh if no newer full-list update or reset has
   * already landed since `token` started. Replays any post-start add/remove
   * mutations when the revision advanced without a newer full list.
   */
  public commitRefresh(token: RefreshToken, snapshots: SnapshotInfo[]): boolean {
    if (token.listSeq < this.lastCommittedListSeq) {
      return false;
    }
    if (token.startRevision === this.cacheRevision) {
      this.snapshots = [...snapshots];
      ++this.cacheRevision;
      this.lastCommittedListSeq = token.listSeq;
      this.pruneMutations();
      return true;
    }
    const merged = new Map<string, SnapshotInfo>(
      snapshots.map((snapshot) => [snapshot.snapshot, snapshot]),
    );
    for (const [id, mutation] of this.mutations) {
      if (mutation.revision <= token.startRevision) continue;
      if (mutation.snapshot) {
        merged.set(id, mutation.snapshot);
      } else {
        merged.delete(id);
      }
    }
    this.snapshots = [...merged.values()];
    ++this.cacheRevision;
    this.lastCommittedListSeq = token.listSeq;
    this.pruneMutations();
    return true;
  }

  /**
   * Replace the entire snapshot list (e.g. after a `list` command).
   *
   * @param snapshots - The full snapshot list from the CLI.
   * @param listSeq - Optional monotonic list sequence captured before the CLI call.
   */
  public setAll(snapshots: SnapshotInfo[], listSeq?: number): void {
    if (listSeq !== undefined && listSeq < this.lastCommittedListSeq) {
      return;
    }
    this.snapshots = [...snapshots];
    ++this.cacheRevision;
    this.lastCommittedListSeq = listSeq ?? ++this.nextListSeq;
    this.pruneMutations();
  }

  /**
   * Clear the cache and revision-scoped mutation log (e.g. on workspace switch).
   */
  public reset(): void {
    this.snapshots = [];
    this.mutations.clear();
    this.activeRefreshes.clear();
    ++this.cacheRevision;
    this.lastCommittedListSeq = ++this.nextListSeq;
  }

  private pruneMutations(): void {
    if (this.activeRefreshes.size === 0) {
      this.mutations.clear();
      return;
    }
    let minStartRevision = Infinity;
    for (const refresh of this.activeRefreshes.values()) {
      if (refresh.startRevision < minStartRevision) {
        minStartRevision = refresh.startRevision;
      }
    }
    for (const [id, mutation] of this.mutations) {
      if (mutation.revision <= minStartRevision) {
        this.mutations.delete(id);
      }
    }
  }

  /**
   * Return all cached snapshots, sorted newest-first by createdAt.
   */
  public getAll(): SnapshotInfo[] {
    return [...this.snapshots].sort(
      (a, b) => new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime(),
    );
  }

  /**
   * Add a snapshot to the cache.
   *
   * @param snapshot - The snapshot info to add.
   */
  public add(snapshot: SnapshotInfo): void {
    // Avoid duplicates
    const idx = this.snapshots.findIndex((s) => s.snapshot === snapshot.snapshot);
    if (idx >= 0) {
      this.snapshots[idx] = snapshot;
    } else {
      this.snapshots.push(snapshot);
    }
    ++this.cacheRevision;
    if (this.activeRefreshes.size > 0) {
      this.mutations.set(snapshot.snapshot, { revision: this.cacheRevision, snapshot });
    }
  }

  /**
   * Remove a snapshot from the cache by its identifier.
   *
   * @param snapshotId - The snapshot hash ID.
   * @returns `true` if found and removed, `false` otherwise.
   */
  public remove(snapshotId: string): boolean {
    // A confirmed deletion also invalidates a pending list when the ID
    // has not reached the local cache yet.
    ++this.cacheRevision;
    if (this.activeRefreshes.size > 0) {
      this.mutations.set(snapshotId, { revision: this.cacheRevision });
    }
    const idx = this.snapshots.findIndex((s) => s.snapshot === snapshotId);
    if (idx >= 0) {
      this.snapshots.splice(idx, 1);
      return true;
    }
    return false;
  }

  /**
   * Return the number of cached snapshots.
   */
  public get count(): number {
    return this.snapshots.length;
  }
}
