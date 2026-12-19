import React, { useState, useEffect, useCallback, useRef } from 'react';
import { roundMatchesText } from '../utils/trajectoryTextFilter';
import { truncateText } from '../utils/text';
import { useSearchParams } from 'react-router-dom';
import type {
  AtifDocument, AtifStep, AtifToolCall, AtifObservation, AtifStepMetrics,
  SubagentTrajectoryRef,
} from '../types';
import {
  ApiRequestError, fetchAtifBySession, fetchAtifByConversation, fetchTrajectoryAtif, fetchSessionSavings,
} from '../utils/apiClient';
import type { SessionSavingsDetail, OptimizationItem } from '../utils/apiClient';
import { SubagentGraph } from '../components/SubagentGraph';
import { CausalAttributionPanel } from '../components/CausalAttributionPanel';
import type { TrajNode } from '../utils/trajectoryTree';
import {
  buildTrajectoryTree, findNodeByPath, findNodeByRef, encodeNodePath, decodeNodePath,
} from '../utils/trajectoryTree';
import { useI18n, useLocaleTag } from '../i18n';
import type { MessageKey } from '../i18n';
import type { Round } from '../utils/roundModel';
import { groupIntoRounds, initialRound, roundStats } from '../utils/roundModel';
import { formatStepMessage, type Translate } from '../utils/roundModel';
import { compoundedSavingsRate } from '../utils/savings';
import { OPTIMIZATION_STRATEGIES } from '../utils/optimizationStrategies';
import { downloadBlob } from '../utils/download';
import { canUnlockWorkspaceSnapshots, fetchWorkspaceSnapshots, snapshotsMatchDocument } from '../utils/wsCkpt';
import type { SnapshotBatch, WorkspaceSnapshot } from '../utils/wsCkpt';
import { WorkspaceSnapshotDialog } from '../components/WorkspaceSnapshotDialog';
import type { RestoreAttention, SnapshotSelection } from '../components/WorkspaceSnapshotDialog';

// ─── Helpers ──────────────────────────────────────────────────────────────────

function fmtTokens(n: number): string {
  return n.toLocaleString();
}

function fmtTimestamp(iso: string | undefined, locale: string): string {
  if (!iso) return '';
  try {
    return new Date(iso).toLocaleString(locale, {
      month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit',
    });
  } catch {
    return iso;
  }
}

function shortId(id: string, len = 20): string {
  return id.length > len ? id.slice(0, len) + '\u2026' : id;
}

/** Observation content is any JSON per the ATIF schema; render it as text. */
function asText(content: unknown): string {
  if (content == null) return '';
  if (typeof content === 'string') return content;
  try {
    return JSON.stringify(content, null, 2);
  } catch {
    return String(content);
  }
}

function stepsOf(doc: AtifDocument | null | undefined): AtifStep[] {
  return Array.isArray(doc?.steps) ? doc.steps : [];
}

function toolCallsOf(step: AtifStep): AtifToolCall[] {
  return Array.isArray(step.tool_calls) ? step.tool_calls : [];
}

function observationResultsOf(step: AtifStep) {
  return Array.isArray(step.observation?.results) ? step.observation.results : [];
}

function subagentRefsOf(result: { subagent_trajectory_ref?: SubagentTrajectoryRef[] }) {
  return Array.isArray(result.subagent_trajectory_ref) ? result.subagent_trajectory_ref : [];
}

function highlightedSections(doc: AtifDocument, callId: string | null): Set<string> {
  const sections = new Set<string>();
  if (!callId) return sections;

  for (const step of stepsOf(doc)) {
    if (toolCallsOf(step).some((toolCall) => toolCall.tool_call_id === callId)) {
      sections.add(`${step.step_id}-toolcalls`);
    }
    if (observationResultsOf(step).some((result) => result.source_call_id === callId)) {
      sections.add(`${step.step_id}-observation`);
    }
  }
  return sections;
}

// Step IDs belong to the selected trajectory, both on load and on history navigation.
function linkedRound(doc: AtifDocument, callId: string | null, t: Translate) {
  const sections = highlightedSections(doc, callId);
  const round = initialRound(groupIntoRounds(stepsOf(doc), t), sections);
  return { sections, round };
}

// ─── Round grouping ───────────────────────────────────────────────────────────
// The round model (grouping, initial highlighted/default selection and
// per-round statistics) lives in ../utils/roundModel; the viewer keeps
// fetching, importing, navigation and rendering.

// ─── Source styling ───────────────────────────────────────────────────────────

const SOURCE_STYLES: Record<string, { dot: string; badge: string; border: string }> = {
  system: {
    dot: 'bg-purple-500',
    badge: 'bg-purple-100 text-purple-700',
    border: 'border-l-purple-400',
  },
  user: {
    dot: 'bg-blue-500',
    badge: 'bg-blue-100 text-blue-700',
    border: 'border-l-blue-400',
  },
  agent: {
    dot: 'bg-green-500',
    badge: 'bg-green-100 text-green-700',
    border: 'border-l-green-400',
  },
};

const SOURCE_LABEL_KEYS: Record<string, MessageKey> = {
  system: 'atif.system',
  user: 'atif.user',
  agent: 'atif.agentLabel',
};

function getSourceStyle(source: string) {
  return SOURCE_STYLES[source] ?? {
    dot: 'bg-gray-400',
    badge: 'bg-gray-100 text-gray-600',
    border: 'border-l-gray-300',
  };
}

// ─── Collapsible Section ──────────────────────────────────────────────────────

interface CollapsibleProps {
  icon: string;
  title: string;
  count?: number;
  isOpen: boolean;
  onToggle: () => void;
  children: React.ReactNode;
}

const Collapsible: React.FC<CollapsibleProps> = ({ icon, title, count, isOpen, onToggle, children }) => (
  <div className="mt-3">
    <button
      onClick={onToggle}
      className="w-full flex items-center justify-between px-4 py-2 bg-gray-50 hover:bg-gray-100 rounded-lg text-left text-sm transition-colors"
    >
      <span className="flex items-center gap-2">
        <span>{icon}</span>
        <span className="font-medium text-gray-700">{title}</span>
        {count !== undefined && (
          <span className="px-1.5 py-0.5 bg-gray-200 text-gray-600 rounded text-xs">{count}</span>
        )}
      </span>
      <span className="text-gray-400 text-xs">{isOpen ? '\u25b2' : '\u25bc'}</span>
    </button>
    {isOpen && <div className="mt-2 px-1">{children}</div>}
  </div>
);

// ─── ExpandableText ───────────────────────────────────────────────────────────

const TEXT_THRESHOLD = 300;

const ExpandableText: React.FC<{ text: string; className?: string }> = ({ text, className = '' }) => {
  const { t } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const isLong = text.length > TEXT_THRESHOLD;
  const display = isLong && !expanded ? truncateText(text, TEXT_THRESHOLD) : text;

  return (
    <div>
      <pre className={`text-sm whitespace-pre-wrap break-words rounded-lg p-3 max-h-80 overflow-y-auto ${className}`}>
        {display}
      </pre>
      {isLong && (
        <button
          onClick={() => setExpanded(!expanded)}
          className="mt-1 text-xs text-blue-600 hover:text-blue-800"
        >
          {expanded ? t('common.collapseAll') : t('common.expandAll')}
        </button>
      )}
    </div>
  );
};

// ─── StepCard ─────────────────────────────────────────────────────────────────

interface StepCardProps {
  step: AtifStep;
  expandedSections: Set<string>;
  onToggleSection: (key: string) => void;
  savingsMap?: Map<string, OptimizationItem>;
  onNavigateSubagent?: (ref: SubagentTrajectoryRef) => void;
  snapshotBatch?: SnapshotBatch | null;
  onOpenSnapshot?: (snapshot: WorkspaceSnapshot) => void;
}

const StepCard: React.FC<StepCardProps> = ({ step, expandedSections, onToggleSection, savingsMap, onNavigateSubagent, snapshotBatch, onOpenSnapshot }) => {
  const { t } = useI18n();
  const locale = useLocaleTag();
  const style = getSourceStyle(step.source);
  const sourceLabel = SOURCE_LABEL_KEYS[step.source] ? t(SOURCE_LABEL_KEYS[step.source]) : step.source;
  const sectionKey = (name: string) => `${step.step_id}-${name}`;
  const isOpen = (name: string) => expandedSections.has(sectionKey(name));
  const toggle = (name: string) => onToggleSection(sectionKey(name));

  const hasReasoning = !!step.reasoning_content;
  const toolCalls = toolCallsOf(step);
  const observationResults = observationResultsOf(step);
  const hasToolCalls = toolCalls.length > 0;
  const hasObservation = observationResults.length > 0;
  const snapshots = snapshotBatch?.step_snapshots[String(step.step_id)] ?? [];
  const hasMetrics = !!step.metrics && (
    step.metrics.prompt_tokens != null ||
    step.metrics.completion_tokens != null ||
    (step.metrics.cached_tokens != null && step.metrics.cached_tokens > 0)
  );

  return (
    <div className="relative pl-8 mb-4">
      {/* Timeline dot */}
      <div className={`absolute left-0 top-4 w-3 h-3 rounded-full ring-2 ring-white ${style.dot}`} />

      {/* Card */}
      <div className={`bg-white rounded-xl shadow-sm border border-gray-200 border-l-4 ${style.border} overflow-hidden`}>
        {/* Header */}
        <div className="px-5 py-3 flex items-center gap-3 flex-wrap">
          <span className={`px-2 py-0.5 rounded-full text-xs font-medium ${style.badge}`}>
            {sourceLabel}
          </span>
          <span className="text-sm font-medium text-gray-900">{t('atif.stepLabel', { n: step.step_id })}</span>
          {step.timestamp && (
            <span className="text-xs text-gray-400">{fmtTimestamp(step.timestamp, locale)}</span>
          )}
          {step.model_name && (
            <span className="px-2 py-0.5 bg-indigo-100 text-indigo-700 rounded-full text-xs">
              {step.model_name}
            </span>
          )}
        </div>

        {/* Body */}
        <div className="px-5 pb-4">
          {/* Message */}
          {(() => {
            const messageText = formatStepMessage(step.message);
            return messageText ? (
              <ExpandableText text={messageText} className="text-gray-700 bg-gray-50" />
            ) : (
              <span className="text-xs text-gray-400 italic">{t('atif.noMessageContent')}</span>
            );
          })()}

          {/* Agent-only sections */}
          {step.source === 'agent' && (
            <>
              {/* Reasoning */}
              {hasReasoning && (
                <Collapsible
                  icon="💭"
                  title={t('atif.reasoning')}
                  isOpen={isOpen('reasoning')}
                  onToggle={() => toggle('reasoning')}
                >
                  <pre className="text-xs text-purple-700 whitespace-pre-wrap break-words bg-purple-50 rounded-lg p-3 border border-purple-100 max-h-64 overflow-y-auto">
                    {step.reasoning_content}
                  </pre>
                </Collapsible>
              )}

              {/* Tool Calls */}
              {hasToolCalls && (
                <Collapsible
                  icon="🔧"
                  title={t('atif.toolCall')}
                  count={toolCalls.length}
                  isOpen={isOpen('toolcalls')}
                  onToggle={() => toggle('toolcalls')}
                >
                  <div className="space-y-2">
                    {toolCalls.map((tc, i) => (
                      <ToolCallItem key={tc.tool_call_id || i} tc={tc} savingsMap={savingsMap} />
                    ))}
                  </div>
                </Collapsible>
              )}

            </>
          )}

          {/* Observation */}
          {hasObservation && (
            <Collapsible
              icon="📋"
              title={t('atif.observation')}
              count={observationResults.length}
              isOpen={isOpen('observation')}
              onToggle={() => toggle('observation')}
            >
              <div className="space-y-2">
                {observationResults.map((r, i) => {
                  const content = asText(r.content);
                  const subagentRefs = subagentRefsOf(r);
                  const hasSubagentRef = subagentRefs.length > 0;
                  return (
                    <div key={i} className="border border-teal-100 rounded-lg overflow-hidden">
                      {r.source_call_id && (
                        <div className="px-3 py-1 bg-teal-50 border-b border-teal-100">
                          <span className="text-xs text-gray-400 font-mono">{t('atif.callLabel', { id: shortId(r.source_call_id, 16) })}</span>
                        </div>
                      )}
                      {hasSubagentRef && (
                        <div className="px-3 py-2 bg-indigo-50 border-b border-indigo-100 flex flex-wrap gap-2">
                          {subagentRefs.map((ref, ri) => (
                            <button
                              key={ri}
                              onClick={() => onNavigateSubagent?.(ref)}
                              className="inline-flex items-center gap-1.5 px-2.5 py-1 bg-indigo-100 hover:bg-indigo-200 text-indigo-700 rounded-lg text-xs font-medium transition-colors"
                              title={t('atif.selectSubagentInGraph')}
                            >
                              {t('atif.subagentTrajectory')}
                              {ref.trajectory_id && (
                                <span className="font-mono text-indigo-400">{shortId(ref.trajectory_id, 12)}</span>
                              )}
                            </button>
                          ))}
                        </div>
                      )}
                      {content ? (
                        <div className="p-2">
                          <ExpandableText text={content} className="text-xs text-gray-700 bg-teal-50 font-mono" />
                        </div>
                      ) : !hasSubagentRef ? (
                        <div className="px-3 py-2 text-xs text-gray-400 italic">{t('atif.noOutputContent')}</div>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            </Collapsible>
          )}

          {step.source === 'agent' && snapshots.length > 0 && (
            <div className="mt-3 space-y-2">
              {snapshots.slice(0, isOpen('snapshots') ? undefined : 3).map(snapshot => (
                <div key={snapshot.id} className="flex flex-wrap items-center gap-2 rounded-lg border border-green-100 bg-green-50 px-3 py-2 text-xs">
                  <span className="min-w-0 flex-1 truncate font-medium text-green-700" title={snapshot.meta.message || snapshot.id}>
                    {t('snapshot.name', { name: snapshot.meta.message || snapshot.id })}
                  </span>
                  <span className="text-gray-500">{fmtTimestamp(snapshot.meta.created_at, locale)}</span>
                  <button type="button" onClick={() => onOpenSnapshot?.(snapshot)} className="rounded-md border border-green-200 bg-white px-2 py-1 text-green-700 hover:bg-green-100">
                    {t('snapshot.view')}
                  </button>
                </div>
              ))}
              {snapshots.length > 3 && <button type="button" aria-expanded={isOpen('snapshots')} onClick={() => toggle('snapshots')} className="text-xs text-green-700">
                {t(isOpen('snapshots') ? 'snapshot.collapse' : 'snapshot.showAll', { n: snapshots.length })}
              </button>}
            </div>
          )}

          {/* Metrics */}
          {step.source === 'agent' && hasMetrics && (
            <div className="flex flex-wrap gap-2 mt-3 pt-3 border-t border-gray-100">
              {step.metrics!.prompt_tokens != null && (
                <span className="px-2 py-1 bg-blue-50 text-blue-700 rounded text-xs">
                  {t('atif.inputLabel', { n: fmtTokens(step.metrics!.prompt_tokens!) })}
                </span>
              )}
              {step.metrics!.completion_tokens != null && (
                <span className="px-2 py-1 bg-green-50 text-green-700 rounded text-xs">
                  {t('atif.outputLabel', { n: fmtTokens(step.metrics!.completion_tokens!) })}
                </span>
              )}
              {step.metrics!.cached_tokens != null && step.metrics!.cached_tokens! > 0 && (
                <span className="px-2 py-1 bg-yellow-50 text-yellow-700 rounded text-xs">
                  {t('atif.cacheLabel', { n: fmtTokens(step.metrics!.cached_tokens!) })}
                </span>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};

// ─── ToolCallItem ─────────────────────────────────────────────────────────────

const ToolCallItem: React.FC<{ tc: AtifToolCall; savingsMap?: Map<string, OptimizationItem> }> = ({ tc, savingsMap }) => {
  const { t } = useI18n();
  const [showArgs, setShowArgs] = useState(false);
  const argsStr = typeof tc.arguments === 'string'
    ? tc.arguments
    : JSON.stringify(tc.arguments, null, 2) ?? '';
  const isLongArgs = argsStr.length > 200;
  const savings = savingsMap?.get(tc.tool_call_id);
  const stratStyle = savings ? (OPTIMIZATION_STRATEGIES[savings.strategy] ?? { color: 'text-gray-700', bg: 'bg-gray-100' }) : null;
  const stratLabelKey = savings ? OPTIMIZATION_STRATEGIES[savings.strategy]?.labelKey : undefined;

  return (
    <div className="border border-orange-100 rounded-lg overflow-hidden">
      <div className="px-3 py-2 bg-orange-50 flex items-center gap-2 flex-wrap">
        <span className="px-2 py-0.5 bg-orange-100 text-orange-700 rounded text-xs font-mono font-medium">
          {tc.function_name}
        </span>
        <span className="text-xs text-gray-400 font-mono">{shortId(tc.tool_call_id, 16)}</span>
        {savings && stratStyle && (
          <span className={`px-2 py-0.5 rounded text-xs font-medium ${stratStyle.bg} ${stratStyle.color}`}>
            {t('atif.optimizedTokens', {
              n: fmtTokens(savings.compounded_saved),
              strategy: stratLabelKey ? t(stratLabelKey) : savings.strategy_label,
            })}
          </span>
        )}
        {isLongArgs && (
          <button
            onClick={() => setShowArgs(!showArgs)}
            className="ml-auto text-xs text-blue-600 hover:text-blue-800"
          >
            {showArgs ? t('atif.collapseArgs') : t('atif.expandArgs')}
          </button>
        )}
      </div>
      {(!isLongArgs || showArgs) && (
        <pre className="text-xs text-gray-700 whitespace-pre-wrap break-words bg-white p-3 max-h-48 overflow-y-auto font-mono">
          {argsStr}
        </pre>
      )}
    </div>
  );
};

// ─── Round list item (left column) ──────────────────────────────────────────

interface RoundListItemProps {
  round: Round;
  isActive: boolean;
  onSelect: () => void;
}

const RoundListItem: React.FC<RoundListItemProps> = ({ round, isActive, onSelect }) => {
  const { t } = useI18n();
  const locale = useLocaleTag();
  const stats = roundStats(round);

  return (
    <button
      onClick={onSelect}
      aria-current={isActive || undefined}
      data-round-key={round.key}
      className={`w-full text-left px-4 py-3 rounded-xl border transition-colors ${
        isActive
          ? 'bg-blue-50 border-blue-300 shadow-sm'
          : 'bg-white border-gray-200 hover:bg-gray-50'
      }`}
    >
      <div className="flex items-center gap-2 mb-1">
        <span className={`flex-shrink-0 px-2 py-0.5 rounded-full text-xs font-medium ${
          round.userStep ? 'bg-blue-100 text-blue-700' : 'bg-purple-100 text-purple-700'
        }`}>
          {round.label}
        </span>
        {stats.firstTs && <span className="text-xs text-gray-400">{fmtTimestamp(stats.firstTs, locale)}</span>}
      </div>
      <p
        className="text-sm text-gray-800"
        style={{ display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }}
      >
        {stats.preview || <span className="text-gray-400 italic">{t('atif.noMessageContent')}</span>}
      </p>
      <div className="flex items-center gap-1.5 mt-1.5 text-xs flex-wrap">
        <span className="px-1.5 py-0.5 bg-gray-100 text-gray-500 rounded">{t('common.steps', { n: round.steps.length })}</span>
        {stats.toolCallCount > 0 && (
          <span className="px-1.5 py-0.5 bg-orange-50 text-orange-600 rounded">{'\ud83d\udd27'} {stats.toolCallCount}</span>
        )}
        {(stats.promptSum > 0 || stats.completionSum > 0) && (
          <span className="px-1.5 py-0.5 bg-blue-50 text-blue-600 rounded">
            {t('common.inOut', { in: fmtTokens(stats.promptSum), out: fmtTokens(stats.completionSum) })}
          </span>
        )}
      </div>
    </button>
  );
};

// ─── Round detail (right column) ─────────────────────────────────────────────

interface RoundDetailProps {
  round: Round;
  expandedSections: Set<string>;
  onToggleSection: (key: string) => void;
  savingsMap?: Map<string, OptimizationItem>;
  onNavigateSubagent?: (ref: SubagentTrajectoryRef) => void;
  snapshotBatch?: SnapshotBatch | null;
  onOpenSnapshot?: (snapshot: WorkspaceSnapshot) => void;
}

const RoundDetail: React.FC<RoundDetailProps> = ({
  round, expandedSections, onToggleSection, savingsMap, onNavigateSubagent, snapshotBatch, onOpenSnapshot,
}) => {
  const { t } = useI18n();
  const locale = useLocaleTag();
  const stats = roundStats(round);
  const snapshots = round.steps.flatMap(step => snapshotBatch?.step_snapshots[String(step.step_id)] ?? []);
  const [hoveredRound, setHoveredRound] = useState<Round['key'] | null>(null);
  const snapshotListKey = `round-snapshots-${round.key}`;
  const snapshotListPinned = snapshots.length > 1 && expandedSections.has(snapshotListKey);
  const snapshotListOpen = snapshotListPinned || hoveredRound === round.key;

  const viewSnapshot = (snapshot: WorkspaceSnapshot) => {
    setHoveredRound(null);
    if (snapshotListPinned) onToggleSection(snapshotListKey);
    onOpenSnapshot?.(snapshot);
  };

  return (
    <div className="bg-white rounded-xl shadow-sm border border-gray-200 p-5">
      {/* Detail header */}
      <div className="flex items-center gap-3 flex-wrap pb-4 border-b border-gray-100">
        <h3 className="text-sm font-semibold text-gray-900">{round.label} · {t('atif.conversationDetails')}</h3>
        <span className="px-1.5 py-0.5 bg-gray-100 text-gray-500 rounded text-xs">{t('common.steps', { n: round.steps.length })}</span>
        {stats.toolCallCount > 0 && (
          <span className="px-1.5 py-0.5 bg-orange-50 text-orange-600 rounded text-xs">{t('atif.toolCalls', { n: stats.toolCallCount })}</span>
        )}
        {snapshots.length > 0 && (
          <div className="relative"
            onPointerEnter={event => { if (event.pointerType === 'mouse') setHoveredRound(round.key); }}
            onPointerLeave={() => setHoveredRound(null)}
            onKeyDown={event => {
              if (event.key !== 'Escape' || !snapshotListOpen) return;
              setHoveredRound(null);
              if (snapshotListPinned) onToggleSection(snapshotListKey);
              event.currentTarget.querySelector('button')?.focus();
            }}>
            <button type="button" aria-expanded={snapshotListOpen}
              onClick={() => {
                if (snapshots.length === 1) viewSnapshot(snapshots[0]);
                else {
                  setHoveredRound(null);
                  onToggleSection(snapshotListKey);
                }
              }}
              className="rounded bg-green-50 px-1.5 py-0.5 text-xs text-green-700 hover:bg-green-100">
              {snapshots.length === 1 ? t('snapshot.one') : t('snapshot.count', { n: snapshots.length })}
            </button>
            {snapshotListOpen && (
              <div className="absolute left-0 top-full z-20 w-80 max-w-[calc(100vw-3rem)] pt-1">
                <ul className="max-h-64 divide-y divide-green-100 overflow-y-auto rounded-lg border border-green-100 bg-white shadow-lg">
                  {snapshots.map(snapshot => (
                    <li key={snapshot.id}>
                      <button type="button" onClick={() => viewSnapshot(snapshot)}
                        className="flex w-full items-center gap-2 px-3 py-2 text-left text-xs hover:bg-green-50">
                        <span className="min-w-0 flex-1 truncate font-medium text-green-700" title={snapshot.meta.message || snapshot.id}>{t('snapshot.name', { name: snapshot.meta.message || snapshot.id })}</span>
                        <span className="shrink-0 whitespace-nowrap tabular-nums text-gray-500">{fmtTimestamp(snapshot.meta.created_at, locale)}</span>
                      </button>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}
        {(stats.promptSum > 0 || stats.completionSum > 0) && (
          <span className="px-1.5 py-0.5 bg-blue-50 text-blue-600 rounded text-xs">
            {t('common.inOut', { in: fmtTokens(stats.promptSum), out: fmtTokens(stats.completionSum) })}
          </span>
        )}
      </div>

      {/* Step timeline within the round */}
      <div className="relative pl-4 pt-4">
        <div className="absolute left-[5px] top-8 bottom-4 w-0.5 bg-gray-200" />
        {round.steps.map(step => (
          <StepCard
            key={step.step_id}
            step={step}
            expandedSections={expandedSections}
            onToggleSection={onToggleSection}
            savingsMap={savingsMap}
            onNavigateSubagent={onNavigateSubagent}
            snapshotBatch={snapshotBatch}
            onOpenSnapshot={onOpenSnapshot}
          />
        ))}
      </div>
    </div>
  );
};

// ─── AgentInfoCard ────────────────────────────────────────────────────────────

const AgentInfoCard: React.FC<{ doc: AtifDocument }> = ({ doc }) => {
  const { t } = useI18n();
  const agent = doc.agent ?? { name: 'unknown', version: '—', model_name: undefined, tool_definitions: [] };
  const toolCount = Array.isArray(agent.tool_definitions) ? agent.tool_definitions.length : 0;

  return (
    <div className="bg-white rounded-xl shadow-sm border border-gray-200 p-5 lg:col-span-2">
      <h3 className="text-sm font-semibold text-gray-900 mb-3">{t('atif.agentInfo')}</h3>
      <div className="space-y-2 text-sm">
        {[
          { label: t('atif.name'), value: agent.name },
          { label: t('atif.version'), value: agent.version },
          { label: t('atif.model'), value: agent.model_name ?? '—' },
          { label: t('atif.toolDefinitions'), value: `${toolCount}` },
        ].map(({ label, value }) => (
          <div key={label} className="flex items-center justify-between">
            <span className="text-gray-500">{label}</span>
            <span className="text-gray-900 font-medium font-mono">{value}</span>
          </div>
        ))}
      </div>
    </div>
  );
};

// ─── MetricCard ───────────────────────────────────────────────────────────────

const MetricCard: React.FC<{ label: string; value: string; color: string; sub?: string }> = ({ label, value, color, sub }) => (
  <div className="bg-white rounded-xl shadow-sm border border-gray-200 p-5 flex flex-col justify-center">
    <span className="text-sm text-gray-500 mb-1">{label}</span>
    <span className={`text-2xl font-bold ${color}`}>{value}</span>
    {sub && <span className="text-xs text-gray-400 mt-1">{sub}</span>}
  </div>
);
// ─── Session loading (two stores) ─────────────────────────────────────────────
// A session lives in either store: eBPF-captured genai events (genai_events.db)
// or a collector-ingested log trajectory (trajectories.db). Both now serve the
// same ATIF schema, so only the lookup differs — try the export first, since it
// carries token metrics, then fall back when captured data is missing or unavailable.

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function optionalStrings(record: Record<string, unknown>, keys: string[]): boolean {
  return keys.every(key => record[key] == null || typeof record[key] === 'string');
}

function optionalNumbers(record: Record<string, unknown>, keys: string[]): boolean {
  return keys.every(key => record[key] == null || (
    typeof record[key] === 'number' && Number.isFinite(record[key]) && record[key] >= 0
  ));
}

function optionalArray(value: unknown, accepts: (item: unknown) => boolean): boolean {
  return value == null || (Array.isArray(value) && value.every(accepts));
}

function isAtifContentPart(value: unknown): boolean {
  return isRecord(value) && typeof value.type === 'string';
}

function isAtifStep(value: unknown): boolean {
  if (!isRecord(value) || !Number.isSafeInteger(value.step_id) || (value.step_id as number) < 0
    || typeof value.source !== 'string'
    || !(value.message == null || typeof value.message === 'string'
      || (Array.isArray(value.message) && value.message.every(isAtifContentPart)))
    || !optionalStrings(value, ['timestamp', 'model_name', 'reasoning_content'])) return false;
  if (!optionalArray(value.tool_calls, call => isRecord(call)
    && typeof call.tool_call_id === 'string' && typeof call.function_name === 'string')) return false;
  if (value.metrics != null && (!isRecord(value.metrics)
    || !optionalNumbers(value.metrics, ['prompt_tokens', 'completion_tokens', 'cached_tokens']))) return false;
  if (value.observation != null && (!isRecord(value.observation)
    || !optionalArray(value.observation.results, result => isRecord(result)
      && optionalStrings(result, ['source_call_id'])
      && optionalArray(result.subagent_trajectory_ref, ref => isRecord(ref)
        && optionalStrings(ref, ['trajectory_id', 'trajectory_path', 'session_id']))))) return false;
  return true;
}

/** Check viewer-consumed fields without rewriting IDs or arbitrary JSON payloads. */
function isAtifDocument(value: unknown): value is AtifDocument {
  const pending = [value];
  while (pending.length > 0) {
    const doc = pending.pop();
    if (!isRecord(doc) || typeof doc.schema_version !== 'string' || !doc.schema_version.startsWith('ATIF')
      || !optionalStrings(doc, ['session_id', 'trajectory_id', 'notes'])
      || !optionalArray(doc.steps, isAtifStep)) return false;
    if (doc.agent != null && (!isRecord(doc.agent) || typeof doc.agent.name !== 'string'
      || !optionalStrings(doc.agent, ['version', 'model_name'])
      || !optionalArray(doc.agent.tool_definitions, () => true))) return false;
    if (doc.final_metrics != null && (!isRecord(doc.final_metrics)
      || !optionalNumbers(doc.final_metrics, ['total_prompt_tokens', 'total_completion_tokens', 'total_cached_tokens', 'total_steps']))) return false;
    if (doc.subagent_trajectories != null) {
      if (!Array.isArray(doc.subagent_trajectories)) return false;
      pending.push(...doc.subagent_trajectories);
    }
  }
  return true;
}

async function loadSessionDoc(
  sessionId: string,
  t: (key: MessageKey, params?: Record<string, string | number>) => string,
): Promise<AtifDocument> {
  let exportError: unknown;
  try {
    const exported = await fetchAtifBySession(sessionId);
    if (isAtifDocument(exported)) return exported;
  } catch (e: any) {
    if (e?.status !== 404) {
      if (typeof e?.status !== 'number' || e.status < 500 || e.status >= 600) throw e;
      exportError = e;
    }
  }

  try {
    const collected = await fetchTrajectoryAtif(sessionId);
    if (isAtifDocument(collected)) return collected;
    throw new Error(t('atif.malformedCollected', { id: sessionId }));
  } catch (fallbackErr: any) {
    if (exportError) throw exportError;
    if (fallbackErr?.status === 404) {
      throw new Error(t('atif.sessionNotFound', { id: sessionId }));
    }
    throw fallbackErr;
  }
}

// ─── Main Page ────────────────────────────────────────────────────────────────

export const AtifViewerPage: React.FC = () => {
  const { t } = useI18n();
  const [searchParams, setSearchParams] = useSearchParams();
  const searchParamsRef = useRef(searchParams);

  // Input state
  const [queryType, setQueryType] = useState<'session' | 'conversation'>(
    (searchParams.get('type') as 'session' | 'conversation') || 'session'
  );
  const [queryId, setQueryId] = useState(searchParams.get('id') || '');
  // Query that produced the document on screen, as opposed to the live form
  // fields: editing the input without pressing Load must not retarget the
  // causal panel (or store its history under an id that was never loaded).
  const [loadedQuery, setLoadedQuery] = useState<{
    type: 'session' | 'conversation';
    id: string;
    inheritedRootCallId?: string | null;
  } | null>(null);

  // Data state
  const [doc, setDoc] = useState<AtifDocument | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [savingsDetail, setSavingsDetail] = useState<SessionSavingsDetail | null>(null);

  // Build tool_call_id → OptimizationItem map for StepCard badges
  const savingsMap = React.useMemo(() => {
    if (!savingsDetail?.items?.length) return new Map<string, OptimizationItem>();
    return new Map(savingsDetail.items.map(item => [item.id, item]));
  }, [savingsDetail]);

  // UI state
  const [expandedSections, setExpandedSections] = useState<Set<string>>(new Set());
  const [selectedRound, setSelectedRound] = useState<number | null>(null);
  const [roundFilter, setRoundFilter] = useState('');
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Subagent navigation: a trajectory-id path from the root, mirrored in the URL
  // so refreshing or sharing the link lands on the same node.
  const [nodePath, setNodePath] = useState<string[]>([]);
  const graphRef = useRef<HTMLDivElement>(null);

  const tree = React.useMemo(() => buildTrajectoryTree(doc), [doc]);
  const selectedNode = tree ? findNodeByPath(tree, nodePath) : null;
  const activeDoc = selectedNode?.doc ?? doc;

  useEffect(() => {
    setRoundFilter('');
  }, [activeDoc]);

  const selectNode = useCallback((node: TrajNode) => {
    // Subagents referenced by session id only (never embedded) still live on
    // their own page — the sole remaining case where a new tab is warranted.
    if (node.externalSessionId) {
      window.open(`#/atif?type=session&id=${encodeURIComponent(node.externalSessionId)}`, '_blank');
      return;
    }
    setNodePath(node.path);
    setExpandedSections(new Set());
    setSelectedRound(initialRound(groupIntoRounds(stepsOf(node.doc), t), new Set()));
    const next = new URLSearchParams(searchParamsRef.current);
    // Manual selection starts at the default round. Call IDs can repeat across nodes.
    next.delete('highlight_call_id');
    if (node.path.length > 0) next.set('node', encodeNodePath(node.path));
    else next.delete('node');
    setSearchParams(next);
  }, [setSearchParams, t]);

  /** Step-level "🤖 Subagent trajectory" button: select the node in the graph above. */
  const navigateToSubagent = useCallback((ref: SubagentTrajectoryRef) => {
    const target = tree ? findNodeByRef(tree, ref) : null;
    if (target) {
      selectNode(target);
      graphRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      return;
    }
    if (ref.session_id) {
      window.open(`#/atif?type=session&id=${encodeURIComponent(ref.session_id)}`, '_blank');
    } else if (ref.trajectory_path) {
      setError(t('atif.externalNotSupported', { path: ref.trajectory_path }));
    } else {
      setError(t('atif.cannotResolveSub'));
    }
  }, [tree, selectNode, t]);

  const toggleSection = useCallback((key: string) => {
    setExpandedSections(prev => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  // A newer load must invalidate an older in-flight one: an auto-load on
  // mount can race an explicit load, and the late response would otherwise
  // replace the document (and attach the wrong savings card).
  const loadRequestIdRef = useRef(0);
  const requestedTargetRef = useRef<string | null>(null);
  const snapshotRequestRef = useRef<AbortController | null>(null);
  useEffect(() => () => {
    ++loadRequestIdRef.current;
    requestedTargetRef.current = null;
    snapshotRequestRef.current?.abort();
    snapshotRequestRef.current = null;
  }, []);
  const [snapshotBatch, setSnapshotBatch] = useState<SnapshotBatch | null>(null);
  type SnapshotDialogSelection = SnapshotSelection & { key: number };
  const [snapshotSelection, setSnapshotSelection] = useState<SnapshotDialogSelection | null>(null);
  const [restoreAttention, setRestoreAttention] = useState<{
    selection: SnapshotDialogSelection;
    status: RestoreAttention;
  } | null>(null);
  const pendingRestore = restoreAttention?.selection ?? null;
  const nextSnapshotKey = useRef(0);
  const activeSnapshots = activeDoc === doc ? snapshotBatch : null;
  const hasSnapshots = activeSnapshots?.scope && Object.values(activeSnapshots.step_snapshots).some(rows => rows.length > 0);
  const openSnapshot = (snapshot: WorkspaceSnapshot) => {
    const scope = activeSnapshots?.scope;
    if (!scope) return;
    if (pendingRestore?.snapshot.id === snapshot.id
      && pendingRestore.scope.ws_id === scope.ws_id && pendingRestore.scope.path === scope.path) {
      setSnapshotSelection(pendingRestore);
      return;
    }
    setSnapshotSelection({ snapshot, scope, restoreEnabled: !!activeSnapshots.restore_enabled,
      key: ++nextSnapshotKey.current });
  };
  // Keep the pending dialog mounted so closing it retains the original confirmation token.
  const snapshotDialogs = [
    pendingRestore?.key !== snapshotSelection?.key ? pendingRestore : null,
    snapshotSelection,
  ];
  const pendingRestoreTitle = pendingRestore && t(restoreAttention?.status === 'failed'
    ? 'snapshot.failedRestore' : 'snapshot.pendingRestore', {
    name: pendingRestore.snapshot.meta.message || pendingRestore.snapshot.id,
  });

  // Load data
  const handleLoad = useCallback(async (type?: 'session' | 'conversation', id?: string) => {
    const qt = type ?? queryType;
    const i = id ?? queryId;
    if (!i.trim()) return;
    const requestId = ++loadRequestIdRef.current;
    requestedTargetRef.current = JSON.stringify([qt, i.trim()]);
    snapshotRequestRef.current?.abort();
    snapshotRequestRef.current = null;

    const nextParams: Record<string, string> = { type: qt, id: i.trim() };
    const currentSearchParams = searchParamsRef.current;
    // Node selection and highlights only carry over when the target is unchanged
    // (an explicit reload of a different id starts at the root trajectory).
    let initialPath: string[] = [];
    if (currentSearchParams.get('id') === i.trim() && currentSearchParams.get('type') === qt) {
      const highlightCallId = currentSearchParams.get('highlight_call_id');
      const interruptionId = currentSearchParams.get('interruption_id');
      const node = currentSearchParams.get('node');
      if (highlightCallId) nextParams.highlight_call_id = highlightCallId;
      if (interruptionId) nextParams.interruption_id = interruptionId;
      if (node) {
        nextParams.node = node;
        initialPath = decodeNodePath(node);
      }
    }
    setSearchParams(nextParams, { replace: true });
    setLoading(true);
    setError(null);
    setDoc(null);
    setNodePath(initialPath);
    setExpandedSections(new Set());
    setSelectedRound(null);
    // The savings card renders from `savingsDetail` alone and is only
    // re-requested for a document that names a session: a trajectory without
    // one would otherwise keep showing the previous trajectory's numbers.
    setSavingsDetail(null);
    setSnapshotBatch(null);

    try {
      let data: AtifDocument;
      if (qt === 'conversation') {
        data = await fetchAtifByConversation(i.trim());
        if (!isAtifDocument(data)) throw new Error(t('atif.malformedDocument'));
      } else {
        data = await loadSessionDoc(i.trim(), t);
      }
      if (requestId !== loadRequestIdRef.current) return;
      setDoc(data);
      setLoadedQuery({ type: qt, id: i.trim() });
      // This optional extension must not replace the trajectory or break older servers.
      const snapshots = new AbortController();
      snapshotRequestRef.current = snapshots;
      fetchWorkspaceSnapshots(qt, i.trim(), snapshots.signal).then(batch => {
        if (requestId === loadRequestIdRef.current && snapshotsMatchDocument(batch, data)) setSnapshotBatch(batch);
      }).catch(async error => {
        if (requestId !== loadRequestIdRef.current || !(error instanceof ApiRequestError) || error.status !== 401) return;
        if (await canUnlockWorkspaceSnapshots(qt, i.trim(), snapshots.signal) && requestId === loadRequestIdRef.current) {
          const loginParams = new URLSearchParams({ atif: new URLSearchParams(nextParams).toString() });
          window.location.replace(`#/login?${loginParams}`);
        }
      }).finally(() => {
        if (snapshotRequestRef.current === snapshots) snapshotRequestRef.current = null;
      });
      const restoredTree = buildTrajectoryTree(data);
      const restoredDoc = restoredTree
        ? (findNodeByPath(restoredTree, initialPath).doc ?? data)
        : data;
      // History can change the highlight while this same target is loading.
      const latest = searchParamsRef.current;
      const callId = latest.get('type') === qt && latest.get('id') === i.trim()
        ? latest.get('highlight_call_id')
        : nextParams.highlight_call_id ?? null;
      const { sections, round } = linkedRound(restoredDoc, callId, t);
      setExpandedSections(sections);
      setSelectedRound(round);
      // Fetch savings data for the session
      if (data.session_id) {
        fetchSessionSavings(data.session_id)
          .then((detail) => {
            if (requestId === loadRequestIdRef.current) setSavingsDetail(detail);
          })
          .catch(() => {
            if (requestId === loadRequestIdRef.current) setSavingsDetail(null);
          });
      }
    } catch (e: any) {
      if (requestId === loadRequestIdRef.current) {
        setError(e.message ?? t('atif.loadFailed'));
      }
    } finally {
      if (requestId === loadRequestIdRef.current) {
        setLoading(false);
      }
    }
  }, [queryType, queryId, setSearchParams, t]);

  // Back/forward can change just the highlighted call. Leave manual expansion
  // alone when neither the selected node nor the URL highlight has changed.
  useEffect(() => {
    const previousCall = searchParamsRef.current.get('highlight_call_id');
    searchParamsRef.current = searchParams;
    if (!doc) return;
    const callId = searchParams.get('highlight_call_id');
    const urlPath = decodeNodePath(searchParams.get('node'));
    const nodeChanged = tree && encodeNodePath(urlPath) !== encodeNodePath(nodePath);
    if (!nodeChanged && previousCall === callId) return;
    if (nodeChanged) setNodePath(urlPath);
    const target = tree ? findNodeByPath(tree, urlPath).doc ?? doc : doc;
    // Import keeps the server URL. Back to the local root must not replay its old call.
    const inherited = urlPath.length === 0 && callId === loadedQuery?.inheritedRootCallId;
    const { sections, round } = linkedRound(target, inherited ? null : callId, t);
    setExpandedSections(sections);
    setSelectedRound(round);
  }, [searchParams, tree, nodePath, doc, loadedQuery, t]);

  // URL changes can reuse this mounted route. A button-driven load has already
  // claimed its target before updating the URL, so do not request it twice.
  const urlType = searchParams.get('type');
  const urlId = searchParams.get('id') ?? '';
  const loadFromUrlRef = useRef(handleLoad);
  loadFromUrlRef.current = handleLoad;
  useEffect(() => {
    const valid = (urlType === 'session' || urlType === 'conversation') && !!urlId?.trim();
    const target = valid ? JSON.stringify([urlType, urlId.trim()]) : '';
    if (requestedTargetRef.current === target) return;
    requestedTargetRef.current = target;
    if (valid) {
      setQueryType(urlType);
      setQueryId(urlId);
      void loadFromUrlRef.current(urlType, urlId);
    } else {
      ++loadRequestIdRef.current;
      snapshotRequestRef.current?.abort();
      snapshotRequestRef.current = null;
      setSnapshotBatch(null);
      setDoc(null);
      setLoadedQuery(null);
      setSavingsDetail(null);
      setLoading(false);
      setError(null);
      setQueryId('');
    }
  }, [urlType, urlId]);

  // JSON file import
  const handleFileImport = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    // Local imports share the load identity with network loads: taking the
    // next request id invalidates any in-flight network response (and any
    // earlier import), and this read is in turn invalidated by a newer load.
    const requestId = ++loadRequestIdRef.current;
    snapshotRequestRef.current?.abort();
    snapshotRequestRef.current = null;
    setLoading(true);
    setError(null);
    setSnapshotBatch(null);
    const reader = new FileReader();
    reader.onload = (ev) => {
      if (requestId !== loadRequestIdRef.current) return;
      try {
        const parsed = JSON.parse(ev.target?.result as string);
        if (!isRecord(parsed) || typeof parsed.schema_version !== 'string' || !parsed.schema_version.startsWith('ATIF')) {
          setError(t('atif.jsonParseFailedNotATIF'));
          return;
        }
        if (!isAtifDocument(parsed)) {
          setError(t('atif.malformedDocument'));
          return;
        }
        setDoc(parsed as AtifDocument);
        // The imported document replaces the loaded one, and the import never
        // asks for this document's own savings: keeping the old detail would
        // attribute the previous trajectory's numbers to the imported file.
        setSavingsDetail(null);
        setNodePath([]);
        const nextParams = new URLSearchParams(searchParamsRef.current);
        nextParams.delete('node');
        // Import replaces the current display without navigating to a server
        // document. Node-only URL changes must keep the imported root.
        setSearchParams(nextParams, { replace: true });
        setError(null);
        setQueryId(parsed.session_id ?? '');
        setLoadedQuery({
          type: 'session',
          id: parsed.session_id ?? '',
          inheritedRootCallId: nextParams.get('highlight_call_id'),
        });
        setExpandedSections(new Set());
        setSelectedRound(initialRound(groupIntoRounds(stepsOf(parsed as AtifDocument), t), new Set()));
      } catch {
        setError(t('atif.jsonParseFailed'));
      } finally {
        // Only the current load may finish its own loading state.
        if (requestId === loadRequestIdRef.current) setLoading(false);
      }
    };
    reader.onerror = () => {
      if (requestId !== loadRequestIdRef.current) return;
      setError(t('atif.loadFailed'));
      setLoading(false);
    };
    reader.readAsText(file);
    e.target.value = '';
  }, [setSearchParams, t]);

  // JSON download
  const handleDownload = useCallback(() => {
    if (!doc) return;
    const blob = new Blob([JSON.stringify(doc, null, 2)], { type: 'application/json' });
    downloadBlob(blob, `atif-${(doc.session_id ?? 'trajectory').slice(0, 16)}.json`);
  }, [doc]);

  const roundListRef = useRef<HTMLDivElement>(null);
  // Compute metrics (fallback when final_metrics is partial)
  const steps = activeDoc?.steps ?? [];
  const rounds = React.useMemo(() => groupIntoRounds(activeDoc?.steps ?? [], t), [activeDoc, t]);
  const visibleRounds = React.useMemo(
    () => rounds.filter((round) => roundMatchesText(round.steps, roundFilter)),
    [rounds, roundFilter],
  );
  const hasRoundFilter = roundFilter.trim().length > 0;
  const canNavigateMatches = hasRoundFilter && visibleRounds.length > 0;
  const matchIndex = hasRoundFilter ? visibleRounds.findIndex(round => round.key === selectedRound) : -1;

  function navigateRoundMatch(direction: -1 | 1) {
    if (!canNavigateMatches) return;
    const count = visibleRounds.length;
    const boundary = direction === 1 ? 0 : count - 1;
    const nextIndex = matchIndex < 0 ? boundary : (matchIndex + direction + count) % count;
    const key = visibleRounds[nextIndex].key;
    setSelectedRound(key);

    // Scroll only the results pane. Scrolling the row into view through all
    // ancestors could move the page and take the filter out of view.
    const list = roundListRef.current;
    if (!list || list.scrollHeight <= list.clientHeight) return;
    const row = list.querySelector<HTMLButtonElement>(`[data-round-key="${key}"]`);
    if (!row) return;
    const top = list.getBoundingClientRect().top + list.clientTop;
    const bottom = top + list.clientHeight;
    const rowBounds = row.getBoundingClientRect();
    if (rowBounds.top < top) list.scrollTop += rowBounds.top - top;
    else if (rowBounds.bottom > bottom) list.scrollTop += rowBounds.bottom - bottom;
  }

  const activeRound = rounds.find(r => r.key === selectedRound) ?? null;
  const computedMetrics = activeDoc ? (() => {
    const fm = activeDoc.final_metrics;
    let promptSum = 0, completionSum = 0, cachedSum = 0;
    for (const s of steps) {
      if (s.metrics) {
        promptSum += s.metrics.prompt_tokens ?? 0;
        completionSum += s.metrics.completion_tokens ?? 0;
        cachedSum += s.metrics.cached_tokens ?? 0;
      }
    }
    return {
      steps: fm?.total_steps ?? steps.length,
      prompt: fm?.total_prompt_tokens ?? promptSum,
      completion: fm?.total_completion_tokens ?? completionSum,
      cached: fm?.total_cached_tokens ?? cachedSum,
    };
  })() : null;

  return (
    <>
      {/* Header */}
      <header className="bg-white border-b border-gray-200 px-6 py-4">
        <div className="max-w-screen-xl mx-auto flex items-center gap-4">
          <div className="flex-1 min-w-0">
            <h1 className="text-lg font-bold text-gray-900">{t('atif.trajectoryViewer')}</h1>
            {doc && (
              <div className="flex items-center gap-2 mt-0.5">
                <span className="px-2 py-0.5 bg-gray-100 text-gray-600 rounded text-xs">
                  {doc.schema_version}
                </span>
                <span className="text-xs text-gray-400 font-mono truncate">{doc.session_id}</span>
              </div>
            )}
          </div>
          {doc && (
            <button onClick={handleDownload}
              className="flex-shrink-0 px-3 py-1.5 bg-gray-100 hover:bg-gray-200 text-gray-700 rounded-lg text-sm transition-colors">
              {t('atif.downloadJson')}
            </button>
          )}
        </div>
      </header>

      <main className="max-w-screen-xl mx-auto px-6 py-6 space-y-6">
        {pendingRestore && (
          <aside aria-label={t(restoreAttention?.status === 'failed' ? 'snapshot.failedRestoreLabel' : 'snapshot.pendingRestoreLabel')}
            className="sticky top-3 z-30 ml-auto flex max-w-[22rem] flex-col gap-3 rounded-xl border-2 border-red-400 bg-red-50 p-5 shadow-md">
            <p role="status" className="break-words text-base font-semibold leading-snug text-red-950">
              {pendingRestoreTitle}
            </p>
            <p title={pendingRestore.scope.path} className="truncate font-mono text-xs text-red-800">{pendingRestore.scope.path}</p>
            <button type="button" onClick={() => setSnapshotSelection(pendingRestore)}
              className="rounded-lg border border-red-300 bg-white px-3 py-2 text-sm font-medium text-red-900 hover:bg-red-100">
              {t(restoreAttention?.status === 'failed' ? 'snapshot.viewFailedRestore' : 'snapshot.viewPendingRestore')}
            </button>
          </aside>
        )}
        {/* Input Controls */}
        <div className="bg-white rounded-xl shadow-sm border border-gray-200 p-4 flex flex-wrap items-end gap-4">
          {/* Type toggle */}
          <div className="flex gap-1">
            {(['session', 'conversation'] as const).map(mode => (
              <button
                key={mode}
                onClick={() => setQueryType(mode)}
                className={`px-3 py-1.5 text-sm rounded-lg transition-colors ${
                  queryType === mode
                    ? 'bg-blue-600 text-white'
                    : 'bg-gray-100 text-gray-600 hover:bg-gray-200'
                }`}
              >
                {mode === 'conversation' ? t('atif.byConversation') : t('atif.bySession')}
              </button>
            ))}
          </div>

          {/* ID input */}
          <div className="flex-1 min-w-[240px]">
            <input
              type="text"
              value={queryId}
              onChange={e => setQueryId(e.target.value)}
              onKeyDown={e => { if (e.key === 'Enter') handleLoad(); }}
              placeholder={queryType === 'conversation' ? t('atif.enterConversationId') : t('atif.enterSessionId')}
              className="w-full border border-gray-300 rounded-lg px-3 py-1.5 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-blue-400"
            />
          </div>

          {/* Load button */}
          <button
            onClick={() => handleLoad()}
            disabled={loading || !queryId.trim()}
            className="px-4 py-1.5 bg-blue-600 text-white text-sm rounded-lg hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
          >
            {loading ? t('atif.loading') : t('atif.load')}
          </button>

          {/* File import */}
          <input
            ref={fileInputRef}
            type="file"
            accept=".json"
            onChange={handleFileImport}
            className="hidden"
          />
          <button
            onClick={() => fileInputRef.current?.click()}
            className="px-3 py-1.5 bg-gray-100 hover:bg-gray-200 text-gray-700 text-sm rounded-lg transition-colors"
          >
            {t('atif.importJson')}
          </button>
        </div>

        {/* Error */}
        {error && (
          <div className="bg-red-50 border border-red-200 rounded-xl p-4 text-red-600 text-sm">
            {'\u26a0\ufe0f'} {error}
          </div>
        )}

        {/* Loading */}
        {loading && (
          <div className="flex items-center justify-center py-16">
            <div className="text-center">
              <div className="w-8 h-8 border-4 border-blue-200 border-t-blue-600 rounded-full animate-spin mx-auto mb-4" />
              <p className="text-gray-600">{t('atif.loading')}</p>
            </div>
          </div>
        )}

        {/* Empty state */}
        {!loading && !doc && !error && (
          <div className="flex items-center justify-center py-24">
            <div className="text-center">
              <p className="text-3xl text-gray-300 mb-4">ATIF</p>
              <p className="text-gray-500">{t('atif.enterSessionOrConv')}</p>
              <p className="text-gray-400 text-sm mt-1">{t('atif.orImportLocal')}</p>
            </div>
          </div>
        )}

        {/* Loaded content */}
        {doc && !loading && (
          <>
            {/* Agent info + Metrics */}
            <div className="grid grid-cols-1 lg:grid-cols-5 gap-4">
              <AgentInfoCard doc={activeDoc!} />
              {computedMetrics && (
                <>
                  <MetricCard
                    label={t('atif.totalSteps')}
                    value={String(computedMetrics.steps)}
                    color="text-indigo-600"
                  />
                  <MetricCard
                    label={t('atif.totalInputTokens')}
                    value={fmtTokens(computedMetrics.prompt)}
                    color="text-blue-600"
                    sub={computedMetrics.cached > 0 ? t('atif.ofWhichCached', { n: fmtTokens(computedMetrics.cached) }) : undefined}
                  />
                  <MetricCard
                    label={t('atif.totalOutputTokens')}
                    value={fmtTokens(computedMetrics.completion)}
                    color="text-green-600"
                  />
                </>
              )}
            </div>

            {/* Token Savings Comparison Card */}
            {savingsDetail && savingsDetail.total_compounded_saved > 0 && (
              <div className="bg-white rounded-xl shadow-sm border border-gray-200 p-5">
                <h3 className="text-sm font-semibold text-gray-900 mb-3">{t('atif.tokenSavingsComparison')}</h3>
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 mb-4">
                  <div>
                    <span className="text-xs text-gray-500">{t('atif.originalTokens')}</span>
                    <p className="text-xl font-bold text-gray-700">{fmtTokens(savingsDetail.total_original_tokens)}</p>
                  </div>
                  <div>
                    <span className="text-xs text-gray-500">{t('atif.actualTokens')}</span>
                    <p className="text-xl font-bold text-blue-600">{fmtTokens(savingsDetail.total_actual_tokens)}</p>
                  </div>
                  <div>
                    <span className="text-xs text-gray-500">{t('atif.savedLabel')}</span>
                    <p className="text-xl font-bold text-green-600">
                      {fmtTokens(savingsDetail.total_compounded_saved)}
                      <span className="text-sm font-normal text-gray-400 ml-1">
                        ({compoundedSavingsRate(
                          savingsDetail.total_compounded_saved,
                          savingsDetail.total_original_tokens,
                        ).toFixed(1)}%)
                      </span>
                    </p>
                  </div>
                </div>
                {/* Comparison bar */}
                <div className="space-y-1">
                  <div className="flex items-center gap-2">
                    <span className="text-xs text-gray-400 w-10">{t('atif.originalLabel')}</span>
                    <div className="flex-1 h-3 bg-gray-100 rounded-full overflow-hidden">
                      <div className="h-full bg-gray-400 rounded-full" style={{ width: '100%' }} />
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className="text-xs text-gray-400 w-10">{t('atif.actualLabel')}</span>
                    <div className="flex-1 h-3 bg-gray-100 rounded-full overflow-hidden">
                      <div
                        className="h-full bg-green-500 rounded-full"
                        style={{
                          width: savingsDetail.total_original_tokens > 0
                            ? `${(savingsDetail.total_actual_tokens / savingsDetail.total_original_tokens) * 100}%`
                            : '100%',
                        }}
                      />
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* Subagent topology graph — the single navigation surface */}
            {tree && (
              <div ref={graphRef}>
                <SubagentGraph root={tree} selectedPath={nodePath} onSelect={selectNode} />
              </div>
            )}

            {/* Round master-detail: left = round list, right = round detail */}
            <div>
              <h2 className="text-lg font-semibold text-gray-900 mb-4">
                {selectedNode && selectedNode.depth > 0 && (
                  <span className="text-indigo-600">{selectedNode.label} · </span>
                )}
                {t('atif.interactionTrajectory')}
                {hasSnapshots && <span className="ml-3 inline-block max-w-full truncate align-middle rounded-md bg-green-50 px-2 py-1 font-mono text-xs font-normal text-green-700" title={activeSnapshots!.scope!.path}>
                  {t('snapshot.workspace', { path: activeSnapshots!.scope!.path })}
                </span>}
                <span className="ml-2 text-sm font-normal text-gray-400">
                  {t('atif.roundsSteps', { rounds: rounds.length, steps: steps.length })}
                </span>
              </h2>

              {steps.length === 0 ? (
                <div className="bg-white rounded-xl border border-gray-200 p-8 text-center">
                  <p className="text-4xl text-gray-300 mb-2">--</p>
                  <p className="text-gray-400">{t('atif.noStepData')}</p>
                </div>
              ) : (
                <div className="grid grid-cols-1 lg:grid-cols-[minmax(240px,1fr)_2fr_minmax(300px,380px)] gap-4 items-start">
                  {/* Left: round list */}
                  <div className="space-y-2 lg:sticky lg:top-4 lg:flex lg:max-h-[calc(100vh-200px)] lg:flex-col">
                    <div className="bg-white rounded-xl border border-gray-200 p-3 space-y-2 lg:shrink-0">
                      <input
                        type="search"
                        value={roundFilter}
                        onChange={(event) => setRoundFilter(event.target.value)}
                        onKeyDown={(event) => {
                          if (!canNavigateMatches || event.key !== 'Enter' || event.nativeEvent.isComposing ||
                              event.altKey || event.ctrlKey || event.metaKey) return;
                          event.preventDefault();
                          navigateRoundMatch(event.shiftKey ? -1 : 1);
                        }}
                        aria-label={t('atif.filterRounds')}
                        placeholder={t('atif.filterRounds')}
                        className="w-full border border-gray-300 rounded-lg px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-400"
                      />
                      <div className="flex items-center justify-between gap-2 text-xs text-gray-500">
                        <span aria-live="polite">
                          {matchIndex < 0
                            ? t('atif.matchingRounds', { matched: visibleRounds.length, total: rounds.length })
                            : t('atif.activeRoundMatch', { index: matchIndex + 1, matched: visibleRounds.length, total: rounds.length })}
                        </span>
                        {roundFilter && <button onClick={() => setRoundFilter('')} className="text-blue-600 hover:text-blue-800">{t('atif.clearRoundFilter')}</button>}
                      </div>
                      {hasRoundFilter && (
                        <div className="flex flex-wrap gap-2">
                          <button
                            type="button" disabled={!canNavigateMatches} onClick={() => navigateRoundMatch(-1)}
                            className="rounded-md border border-gray-300 px-2 py-1 text-xs text-gray-700 enabled:hover:bg-gray-50 disabled:opacity-50"
                          >
                            {t('atif.previousRoundMatch')}
                          </button>
                          <button
                            type="button" disabled={!canNavigateMatches} onClick={() => navigateRoundMatch(1)}
                            className="rounded-md border border-gray-300 px-2 py-1 text-xs text-gray-700 enabled:hover:bg-gray-50 disabled:opacity-50"
                          >
                            {t('atif.nextRoundMatch')}
                          </button>
                        </div>
                      )}
                    </div>
                    <div ref={roundListRef} className="space-y-2 lg:min-h-0 lg:overflow-y-auto lg:pr-1">
                      {visibleRounds.length === 0 && <p className="p-4 text-sm text-gray-500">{t('atif.noMatchingRounds')}</p>}
                      {visibleRounds.map(round => (
                        <RoundListItem
                          key={round.key}
                          round={round}
                          isActive={round.key === selectedRound}
                          onSelect={() => setSelectedRound(round.key)}
                        />
                      ))}
                    </div>
                  </div>

                  {/* Center: selected round detail */}
                  <div>
                    {activeRound ? (
                      <RoundDetail
                        round={activeRound}
                        expandedSections={expandedSections}
                        onToggleSection={toggleSection}
                        savingsMap={savingsMap}
                        onNavigateSubagent={navigateToSubagent}
                        snapshotBatch={activeSnapshots}
                        onOpenSnapshot={openSnapshot}
                      />
                    ) : (
                      <div className="bg-white rounded-xl border border-gray-200 p-12 text-center">
                        <p className="text-gray-400">{t('atif.clickRoundToView')}</p>
                      </div>
                    )}
                  </div>

                  {/* Right: causal attribution panel */}
                  <div className="lg:sticky lg:top-4 lg:max-h-[calc(100vh-2rem)] lg:overflow-y-auto">
                    {(() => {
                      const isSubagentView = activeDoc !== doc;
                      const rootIds = new Set<string>();
                      if (doc?.session_id?.trim()) rootIds.add(doc.session_id.trim());
                      if (loadedQuery?.id?.trim()) rootIds.add(loadedQuery.id.trim());
                      const subSessionId = isSubagentView ? (activeDoc?.session_id?.trim() ?? '') : '';
                      const unsupportedSubagent = isSubagentView && (!subSessionId || rootIds.has(subSessionId));
                      const causalSessionId = isSubagentView
                        ? (unsupportedSubagent ? '' : subSessionId)
                        : (loadedQuery?.id ?? '');
                      const causalIdKind = isSubagentView ? 'session' : loadedQuery?.type;
                      return (
                        <CausalAttributionPanel
                          sessionId={causalSessionId}
                          roundIndex={selectedRound ?? undefined}
                          roundLabel={activeRound?.label}
                          isPreambleRound={activeRound?.isPreamble ?? false}
                          idKind={causalIdKind}
                          unsupportedTarget={unsupportedSubagent}
                        />
                      );
                    })()}
                  </div>
                </div>
              )}
            </div>
          </>
        )}
      </main>
      {snapshotDialogs.map(selection => selection && <WorkspaceSnapshotDialog key={selection.key} selection={selection}
        open={selection.key === snapshotSelection?.key} onClose={() => setSnapshotSelection(null)}
        restoreBlocked={pendingRestore !== null && pendingRestore.key !== selection.key}
        onRestoreAttentionChange={status => setRestoreAttention(status ? { selection, status } : null)} />)}
    </>
  );
};
