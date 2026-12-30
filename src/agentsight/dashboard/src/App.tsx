import React, { useEffect, useState } from 'react';
import { HashRouter, Routes, Route, Navigate, useNavigate, useLocation } from 'react-router-dom';
import { NavBar } from './components/NavBar';
import { AgentHealthNotifier } from './components/AgentHealthNotifier';
import { ConversationList } from './pages/ConversationList';
import { AgentHealthPage } from './pages/AgentHealthPage';
import { ResourceAnomaliesPage } from './pages/ResourceAnomaliesPage';
import { ReuseLabelsPage } from './pages/ReuseLabelsPage';
import { AtifViewerPage } from './pages/AtifViewerPage';
import { TokenSavingsPage } from './pages/TokenSavingsPage';
import { SkillMetricsPage } from './pages/SkillMetricsPage';
import { SecurityObservabilityPage } from './pages/SecurityObservabilityPage';
import { OptimizationPage } from './pages/OptimizationPage';
import { AgentSessionsPage } from './pages/AgentSessionsPage';
import { SettingsPage } from './pages/SettingsPage';
import { RiskEnforcementPage } from './pages/RiskEnforcementPage';
import { SystemAuditPage } from './pages/SystemAuditPage';
import { LoginPage } from './pages/LoginPage';
import { useI18n } from './i18n';
import { fetchAuthStatus, fetchAuthVerify, login } from './utils/apiClient';
import type { AppCapability, AuthStatusResponse } from './utils/apiClient';
import { ALL_CAPABILITIES, HEALTH_PATH, OBSERVABILITY_PATH, defaultPath, pathAllowed, savingsRouteKey } from './utils/navigation';

// Used when /api/auth/status is unreachable, so an offline dashboard still
// offers every page it ships. Derived from the nav model to stay complete.
const DEFAULT_CAPABILITIES: AppCapability[] = [...ALL_CAPABILITIES];

function capabilitiesFromStatus(status: AuthStatusResponse | null): AppCapability[] {
  return Array.isArray(status?.capabilities) ? status.capabilities : DEFAULT_CAPABILITIES;
}

/** Auth gate: checks auth status and renders LoginPage when needed. */
const AuthGate: React.FC<{ children: (status: AuthStatusResponse | null) => React.ReactNode }> = ({ children }) => {
  const [authState, setAuthState] = useState<'loading' | 'authenticated' | 'unauthenticated' | 'disabled'>('loading');
  const [status, setStatus] = useState<AuthStatusResponse | null>(null);
  const navigate = useNavigate();
  const location = useLocation();
  const { t } = useI18n();

  useEffect(() => {
    let cancelled = false;
    // Check for token in URL query parameter (e.g. ?token=xxx from CLI link)
    const urlParams = new URLSearchParams(window.location.search);
    const urlToken = urlParams.get('token');
    if (urlToken) {
      // Auto-login with the token from URL, then clean the URL unconditionally
      (async () => {
        let ok = false;
        try {
          ok = await login(urlToken);
        } catch {
          ok = false;
        } finally {
          // Remove token from URL regardless of success, failure, or cancellation
          const currentParams = new URLSearchParams(window.location.search);
          if (currentParams.has('token')) {
            currentParams.delete('token');
            const cleanSearch = currentParams.toString();
            const cleanUrl = window.location.pathname
              + (cleanSearch ? '?' + cleanSearch : '')
              + window.location.hash;
            window.history.replaceState(null, '', cleanUrl);
          }
        }
        if (cancelled) return;
        let nextStatus: AuthStatusResponse | null = null;
        try {
          nextStatus = await fetchAuthStatus();
          if (cancelled) return;
          setStatus(nextStatus);
        } catch {
          if (cancelled) return;
          // Status endpoint unreachable — fall back to full capabilities like the non-token path.
          setStatus(null);
        }
        if (ok) {
          setAuthState('authenticated');
        } else if (nextStatus && !nextStatus.auth_enabled) {
          setAuthState('disabled');
        } else {
          setAuthState('unauthenticated');
        }
      })();
    } else if (location.pathname === '/login') {
      // Always allow the login page itself
      setAuthState('unauthenticated');
    } else {
      (async () => {
        try {
          const nextStatus = await fetchAuthStatus();
          if (cancelled) return;
          setStatus(nextStatus);
          if (!nextStatus.auth_enabled) {
            setAuthState('disabled');
            return;
          }
          const verify = await fetchAuthVerify();
          if (cancelled) return;
          if (verify.authenticated) {
            setAuthState('authenticated');
          } else {
            setAuthState('unauthenticated');
          }
        } catch {
          if (cancelled) return;
          // Server unreachable — skip auth check and assume full capabilities for compatibility.
          setStatus(null);
          setAuthState('disabled');
        }
      })();
    }

    return () => {
      cancelled = true;
    };
  }, [location.pathname]);

  const handleAuthenticated = () => {
    setAuthState('authenticated');
    if (location.pathname !== '/atif') navigate(defaultPath(capabilitiesFromStatus(status)));
  };

  if (authState === 'loading') {
    return (
      <div className="min-h-screen flex items-center justify-center text-gray-400">
        {t('app.loading')}
      </div>
    );
  }

  if (authState === 'unauthenticated') {
    return <LoginPage onAuthenticated={handleAuthenticated} />;
  }

  return <>{children(status)}</>;
};

const AppShell: React.FC<{ status: AuthStatusResponse | null }> = ({ status }) => {
  const location = useLocation();
  const capabilities = capabilitiesFromStatus(status);
  const fallbackPath = defaultPath(capabilities);

  if (!pathAllowed(location.pathname, capabilities)) {
    return <Navigate to={fallbackPath} replace />;
  }

  // The trajectory viewer pins its pending rollback to the page scroll.
  const trajectoryViewer = location.pathname === '/atif';
  return (
    <div className="min-h-screen bg-gray-50 flex flex-col">
      <NavBar capabilities={capabilities} />
      <div className={`flex flex-1 ${trajectoryViewer ? 'overflow-clip' : 'overflow-hidden'}`}>
        <main className={`flex-1 ${trajectoryViewer ? 'min-w-0 overflow-clip' : 'overflow-auto'}`}>
          <Routes>
            {/* The bare root renders no page: a fresh visit lands on the
                Agent dashboard (#2723). `/observability` keeps serving the
                conversation list, so the nav entry still has an address. */}
            <Route path="/" element={<Navigate to={fallbackPath} replace />} />
            <Route path={OBSERVABILITY_PATH} element={<ConversationList />} />
            <Route path="/sessions" element={<AgentSessionsPage />} />
            <Route path="/resources" element={<ResourceAnomaliesPage />} />
            <Route path="/savings" element={<TokenSavingsPage key={savingsRouteKey(location.search)} />} />
            <Route path="/optimization" element={<OptimizationPage />} />
            <Route path="/optimization/:sessionId" element={<OptimizationPage />} />
            <Route path="/skills" element={<SkillMetricsPage />} />
            <Route path="/security" element={<SecurityObservabilityPage />} />
            <Route path="/audit" element={<SystemAuditPage />} />
            <Route path="/enforcement" element={<RiskEnforcementPage />} />
            <Route path="/reuse" element={<ReuseLabelsPage />} />
            <Route path="/atif" element={<AtifViewerPage />} />
            <Route path="/settings" element={<SettingsPage />} />
            <Route path={HEALTH_PATH} element={<AgentHealthPage />} />
            <Route path="*" element={<Navigate to={fallbackPath} replace />} />
          </Routes>
        </main>
        {capabilities.includes('agent_health') && <AgentHealthNotifier />}
      </div>
    </div>
  );
};

const LoginRoute: React.FC = () => {
  const { search } = useLocation();
  const navigate = useNavigate();
  const atif = new URLSearchParams(search).get('atif');
  return <LoginPage onAuthenticated={() => {
    if (atif) {
      navigate({ pathname: '/atif', search: `?${atif}` }, { replace: true });
    } else {
      window.location.hash = '#/';
      window.location.reload();
    }
  }} />;
};

const App: React.FC = () => {
  return (
    <HashRouter>
      <Routes>
        <Route path="/login" element={<LoginRoute />} />
        <Route path="/*" element={
          <AuthGate>
            {(status) => <AppShell status={status} />}
          </AuthGate>
        } />
      </Routes>
    </HashRouter>
  );
};

export default App;
