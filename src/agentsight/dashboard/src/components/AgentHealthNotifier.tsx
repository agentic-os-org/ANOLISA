import React, { useState, useEffect, useRef, useCallback } from 'react';
import { fetchAgentProcessHealth } from '../utils/apiClient';
import { useI18n } from '../i18n';

interface Toast {
  id: number;
  message: string;
}

/**
 * AgentHealthNotifier — invisible global watcher that polls agent health and
 * raises toast notifications for crashes and hangs on every page.
 *
 * The visible health panel lives in pages/AgentHealthPage; this component only
 * keeps the cross-page alerting behavior of the former sidebar.
 */
export const AgentHealthNotifier: React.FC = () => {
  const { t } = useI18n();
  const [toasts, setToasts] = useState<Toast[]>([]);
  const toastIdRef = useRef(0);
  // Track which PIDs we've already notified about (negative PID = hung notice)
  const notifiedRef = useRef<Set<number>>(new Set());
  // A tick starts a request, but only a newer snapshot can supersede one.
  // Otherwise every response slower than the interval gets discarded.
  // Failed polls leave appliedRef unchanged so an older success can still notify.
  const startedRef = useRef(0);
  const appliedRef = useRef(0);
  const pendingRef = useRef(new Map<AbortController, ReturnType<typeof setTimeout>>());

  const addToast = useCallback((message: string) => {
    const id = ++toastIdRef.current;
    setToasts(prev => [...prev, { id, message }]);
    setTimeout(() => setToasts(prev => prev.filter(t => t.id !== id)), 5000);
  }, []);

  const poll = useCallback(async () => {
    const token = ++startedRef.current;
    const controller = new AbortController();
    const deadline = setTimeout(() => controller.abort(), 60_000);
    pendingRef.current.set(controller, deadline);
    try {
      const data = await fetchAgentProcessHealth({ includeClients: true, signal: controller.signal });
      if (controller.signal.aborted || token <= appliedRef.current) return;
      appliedRef.current = token;
      const agents = Array.isArray(data?.agents) ? data.agents : [];

      // 检测新增异常退出（仅 has_crash=true 的才通知）和卡顿 agent
      agents.forEach(a => {
        if (a.status === 'offline' && a.has_crash && !notifiedRef.current.has(a.pid)) {
          notifiedRef.current.add(a.pid);
          addToast(t('comp.agentHealth.crashToast', { name: a.agent_name, pid: a.pid }));
        }
        if (a.status === 'hung' && !notifiedRef.current.has(-a.pid)) {
          notifiedRef.current.add(-a.pid);
          addToast(t('comp.agentHealth.hungToast', { name: a.agent_name, pid: a.pid }));
        }
      });
      // 清理不再存在的 PID
      const currentPids = new Set(agents.map(a => a.pid));
      notifiedRef.current.forEach(pid => {
        if (!currentPids.has(Math.abs(pid))) notifiedRef.current.delete(pid);
      });
      // Recovery starts a new episode for either notice type, including PID reuse.
      agents.forEach(a => {
        if (a.status !== 'hung') notifiedRef.current.delete(-a.pid);
        if (a.status !== 'offline' || !a.has_crash) notifiedRef.current.delete(a.pid);
      });
    } catch {
      // 通知是尽力而为的能力，接口失败时静默跳过本轮
    } finally {
      clearTimeout(deadline);
      pendingRef.current.delete(controller);
    }
  }, [addToast, t]);

  useEffect(() => {
    const pending = pendingRef.current;
    void poll();
    const timer = setInterval(poll, 10_000);
    return () => {
      clearInterval(timer);
      // Unmount (or a StrictMode remount): invalidate any response that is
      // still in flight so it cannot raise toasts or mutate markers.
      appliedRef.current = startedRef.current;
      pending.forEach((deadline, controller) => {
        clearTimeout(deadline);
        controller.abort();
      });
      pending.clear();
    };
  }, [poll]);

  return (
    <div className="fixed top-4 left-1/2 -translate-x-1/2 z-50 flex flex-col items-center gap-2 pointer-events-none">
      {toasts.map(t => (
        <div
          key={t.id}
          className="bg-red-600 text-white text-sm px-5 py-3 rounded-lg shadow-xl animate-pulse pointer-events-auto"
        >
          {t.message}
        </div>
      ))}
    </div>
  );
};

export default AgentHealthNotifier;
