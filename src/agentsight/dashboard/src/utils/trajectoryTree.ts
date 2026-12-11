// Subagent trajectory tree: flatten an ATIF document into a navigable node
// tree, lay it out for the horizontal graph view, and round-trip the selected
// node through the URL.
//
// All functions here are pure — no React, no fetching. The whole tree arrives
// in a single API response (the server injects each subagent's stored ATIF
// document, which itself carries its own embedded subagents), so selecting a
// node never needs a network round trip.

import type { AtifDocument, AtifStep, SubagentTrajectoryRef } from '../types';

/** One trajectory in the tree. `doc` is null for external (non-embedded) refs. */
export interface TrajNode {
  /** Trajectory-id chain from the root's children down to this node. Root is `[]`. */
  path: string[];
  /** Stable key for React / lookups: the encoded path. */
  key: string;
  label: string;
  /** Tooltip detail — the document's notes, or the external session id. */
  detail?: string;
  depth: number;
  doc: AtifDocument | null;
  stepCount: number;
  promptTokens: number;
  /** Set when the subagent is referenced by session id but not embedded. */
  externalSessionId?: string;
  /** Non-embedded trajectory ids that resolved to this external session node. */
  externalTrajectoryIds?: string[];
  children: TrajNode[];
}

const AGENT_NAME_PREFIX = 'agentsight-opt:';

function stepsOf(doc: AtifDocument): AtifStep[] {
  return Array.isArray(doc.steps) ? doc.steps : [];
}

function subagentsOf(doc: AtifDocument): AtifDocument[] {
  return Array.isArray(doc.subagent_trajectories) ? doc.subagent_trajectories : [];
}

function observationResultsOf(step: AtifStep) {
  return Array.isArray(step.observation?.results) ? step.observation.results : [];
}

function subagentRefsOf(result: { subagent_trajectory_ref?: SubagentTrajectoryRef[] }) {
  return Array.isArray(result.subagent_trajectory_ref) ? result.subagent_trajectory_ref : [];
}

function displayLabel(doc: AtifDocument): string {
  const name = doc.agent?.name ?? 'subagent';
  return name.startsWith(AGENT_NAME_PREFIX) ? name.slice(AGENT_NAME_PREFIX.length) : name;
}

/**
 * Identity of an embedded subagent, preferring the id that refs point at.
 *
 * An empty id counts as absent, the way `findNodeByRef` already reads it:
 * `??` keeps "" and hands the node the root's own key (`encodeNodePath([])`),
 * which collapses the centre map and leaves its edge on the root's row.
 */
function subagentKey(doc: AtifDocument, index: number): string {
  return doc.trajectory_id || doc.session_id || `#${index}`;
}

/**
 * Reserve a unique path segment among siblings under the same parent.
 *
 * Embedded subagents from the same run can share a `session_id` (or collide
 * with `#<index>` fallbacks), and external refs can fall back to the same
 * `trajectory_id`. Duplicate segments produce identical `node.key` values,
 * which collapse `layoutTree`'s centre map and make later siblings unreachable
 * via `findNodeByPath`.
 */
function allocateSegment(preferred: string, usedSegments: Set<string>): string {
  if (!usedSegments.has(preferred)) {
    usedSegments.add(preferred);
    return preferred;
  }
  let suffix = 2;
  while (usedSegments.has(`${preferred}#${suffix}`)) {
    suffix += 1;
  }
  const unique = `${preferred}#${suffix}`;
  usedSegments.add(unique);
  return unique;
}

function sumPromptTokens(doc: AtifDocument): number {
  const total = doc.final_metrics?.total_prompt_tokens;
  if (total != null) return total;
  return stepsOf(doc).reduce((acc, s) => acc + (s.metrics?.prompt_tokens ?? 0), 0);
}

/** Every subagent ref appearing in a document's steps, in step order. */
function collectRefs(doc: AtifDocument): SubagentTrajectoryRef[] {
  const refs: SubagentTrajectoryRef[] = [];
  for (const step of stepsOf(doc)) {
    for (const result of observationResultsOf(step)) {
      for (const ref of subagentRefsOf(result)) refs.push(ref);
    }
  }
  return refs;
}

function buildNode(doc: AtifDocument, path: string[], depth: number): TrajNode {
  const embedded = subagentsOf(doc);
  const usedSegments = new Set<string>();
  const children: TrajNode[] = embedded.map((sub, i) => {
    const key = allocateSegment(subagentKey(sub, i), usedSegments);
    return buildNode(sub, [...path, key], depth + 1);
  });

  // Refs that name a session but have no embedded document become external
  // nodes: reachable, but explicitly marked as living outside this page.
  const embeddedIds = new Set<string>();
  embedded.forEach((sub, i) => {
    embeddedIds.add(subagentKey(sub, i));
    if (sub.trajectory_id) embeddedIds.add(sub.trajectory_id);
    if (sub.session_id) embeddedIds.add(sub.session_id);
  });
  const externalBySession = new Map<string, TrajNode>();
  for (const ref of collectRefs(doc)) {
    // Match `subagentKey` and `findNodeByRef`: an empty trajectory_id counts as absent.
    const refId = ref.trajectory_id || ref.session_id;
    if (!refId || embeddedIds.has(refId)) continue;
    if (!ref.session_id) continue;
    const existing = externalBySession.get(ref.session_id);
    if (existing) {
      if (ref.trajectory_id) {
        existing.externalTrajectoryIds ??= [];
        if (!existing.externalTrajectoryIds.includes(ref.trajectory_id)) {
          existing.externalTrajectoryIds.push(ref.trajectory_id);
        }
      }
      continue;
    }
    const preferred = usedSegments.has(ref.session_id) ? refId : ref.session_id;
    const segment = allocateSegment(preferred, usedSegments);
    const nodePath = [...path, segment];
    const extNode: TrajNode = {
      path: nodePath,
      key: encodeNodePath(nodePath),
      label: shortLabel(ref.session_id),
      // Data only — the display layer localizes external-node tooltips
      // via `externalSessionId`.
      detail: ref.session_id,
      depth: depth + 1,
      doc: null,
      stepCount: 0,
      promptTokens: 0,
      externalSessionId: ref.session_id,
      ...(ref.trajectory_id ? { externalTrajectoryIds: [ref.trajectory_id] } : {}),
      children: [],
    };
    externalBySession.set(ref.session_id, extNode);
    children.push(extNode);
  }

  return {
    path,
    key: encodeNodePath(path),
    label: displayLabel(doc),
    detail: doc.notes,
    depth,
    doc,
    stepCount: stepsOf(doc).length,
    promptTokens: sumPromptTokens(doc),
    children,
  };
}

function shortLabel(id: string): string {
  return id.length > 18 ? id.slice(0, 18) + '…' : id;
}

/** Build the tree rooted at `doc`. Returns null when there are no subagents. */
export function buildTrajectoryTree(doc: AtifDocument | null): TrajNode | null {
  if (!doc) return null;
  const root = buildNode(doc, [], 0);
  return root.children.length > 0 ? root : null;
}

// ─── URL round-trip ──────────────────────────────────────────────────────────
// Segments are percent-encoded individually so ids containing '/' survive.

export function encodeNodePath(path: string[]): string {
  return path.map(encodeURIComponent).join('/');
}

export function decodeNodePath(encoded: string | null): string[] {
  if (!encoded) return [];
  return encoded
    .split('/')
    .filter(Boolean)
    .map(seg => {
      try {
        return decodeURIComponent(seg);
      } catch {
        return seg;
      }
    });
}

/** Walk `path` from the root. Unresolvable paths fall back to the root node. */
export function findNodeByPath(root: TrajNode, path: string[]): TrajNode {
  let node = root;
  for (const segment of path) {
    const next = node.children.find(c => c.path[c.path.length - 1] === segment);
    if (!next) return node;
    node = next;
  }
  return node;
}

/**
 * Resolve a step's reference from the node that owns the step.
 * ATIF trajectory IDs are scoped to the parent's immediate children.
 */
export function findNodeByRef(parent: TrajNode, ref: SubagentTrajectoryRef): TrajNode | null {
  const trajectoryId = ref.trajectory_id;
  if (trajectoryId) {
    const embedded = parent.children.find(child => child.doc?.trajectory_id === trajectoryId);
    if (embedded) return embedded;

    const matches = parent.children.filter(child =>
      child.externalTrajectoryIds?.includes(trajectoryId) &&
      (!ref.session_id || child.externalSessionId === ref.session_id),
    );
    return matches.length === 1 ? matches[0] : null;
  }

  const sessionId = ref.session_id;
  if (!sessionId) return null;

  const stack: TrajNode[] = [parent];
  while (stack.length > 0) {
    const node = stack.pop()!;
    const last = node.path[node.path.length - 1];
    if (last === sessionId || node.doc?.session_id === sessionId || node.externalSessionId === sessionId) return node;
    stack.push(...node.children);
  }
  return null;
}

// ─── Layout ──────────────────────────────────────────────────────────────────
// Simplified Reingold–Tilford: depth picks the column, a post-order walk hands
// each leaf the next row, and every parent centers on its children.

export const NODE_W = 170;
export const NODE_H = 48;
const COL_GAP = 58;
const ROW_GAP = 12;
const PAD_X = 12;
const PAD_Y = 12;

export interface PositionedNode {
  node: TrajNode;
  x: number;
  y: number;
}

export interface LayoutEdge {
  fromKey: string;
  toKey: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

export interface GraphLayout {
  nodes: PositionedNode[];
  edges: LayoutEdge[];
  width: number;
  height: number;
}

export function layoutTree(root: TrajNode): GraphLayout {
  const nodes: PositionedNode[] = [];
  const centerByKey = new Map<string, number>();
  let nextRow = 0;

  const place = (node: TrajNode): number => {
    const x = PAD_X + node.depth * (NODE_W + COL_GAP);
    let centerY: number;
    if (node.children.length === 0) {
      centerY = PAD_Y + nextRow * (NODE_H + ROW_GAP) + NODE_H / 2;
      nextRow += 1;
    } else {
      const childCenters = node.children.map(place);
      centerY = (childCenters[0] + childCenters[childCenters.length - 1]) / 2;
    }
    nodes.push({ node, x, y: centerY - NODE_H / 2 });
    centerByKey.set(node.key, centerY);
    return centerY;
  };
  place(root);

  const edges: LayoutEdge[] = [];
  const walk = (node: TrajNode) => {
    const x1 = PAD_X + node.depth * (NODE_W + COL_GAP) + NODE_W;
    const y1 = centerByKey.get(node.key) ?? 0;
    for (const child of node.children) {
      edges.push({
        fromKey: node.key,
        toKey: child.key,
        x1,
        y1,
        x2: PAD_X + child.depth * (NODE_W + COL_GAP),
        y2: centerByKey.get(child.key) ?? 0,
      });
      walk(child);
    }
  };
  walk(root);

  const maxDepth = nodes.reduce((m, n) => Math.max(m, n.node.depth), 0);
  return {
    nodes,
    edges,
    width: PAD_X * 2 + (maxDepth + 1) * NODE_W + maxDepth * COL_GAP,
    height: PAD_Y * 2 + nextRow * (NODE_H + ROW_GAP) - (nextRow > 0 ? ROW_GAP : 0),
  };
}

/** Keys of the nodes on the root→selected path, for highlighting. */
export function pathKeys(path: string[]): Set<string> {
  const keys = new Set<string>([encodeNodePath([])]);
  for (let i = 1; i <= path.length; i++) keys.add(encodeNodePath(path.slice(0, i)));
  return keys;
}
