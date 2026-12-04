import { StrictMode, useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import App from './App.tsx';
import { LoginPage } from './pages/LoginPage.tsx';
import { ChangePasswordPage } from './pages/ChangePasswordPage.tsx';
import { api, setCsrfToken } from './lib/api.ts';
import { registerOnUnauthorized } from './lib/realApi.ts';
import { ToastProvider } from './lib/toast.tsx';
import { BrandingProvider } from './lib/branding';
import { ErrorBoundary } from './components/system/ErrorBoundary';
import './index.css';

interface MeResponse {
  ok: boolean;
  id?: number;
  username: string;
  display_name?: string;
  role_level?: 'super_admin' | 'sub_admin';
  allowed_platforms?: Array<'zdxlz' | 'wecom'>;
  must_change_password: boolean;
  knowledge_bot_enabled?: boolean;
  csrf_token: string;
}

type BootState =
  | { phase: 'loading' }
  | { phase: 'unauthed' }
  | { phase: 'authed'; me: MeResponse };

const RootRouter = () => {
  const path = window.location.pathname;
  const [state, setState] = useState<BootState>(() =>
    path === '/login' ? { phase: 'unauthed' } : { phase: 'loading' },
  );

  useEffect(() => {
    let active = true;
    const unregister = registerOnUnauthorized(() => {
      active = false;
      if (window.location.pathname !== '/login') {
        window.history.replaceState(null, '', '/login');
      }
      setState({ phase: 'unauthed' });
    });
    if (path !== '/login') {
      api.get<MeResponse>('/api/admin/me')
        .then((me) => {
          if (!active) return;
          setCsrfToken(me.csrf_token);
          setState({ phase: 'authed', me });
        })
        .catch(() => {
          if (active) setState({ phase: 'unauthed' });
        });
    }
    return () => {
      active = false;
      unregister();
    };
  }, [path]);

  if (path === '/login' || state.phase === 'unauthed') {
    return <LoginPage />;
  }
  if (state.phase === 'loading') {
    return <div className="min-h-screen w-full bg-[#f7f8fa]" />;
  }
  if (path === '/change-password' || state.me.must_change_password) {
    return <ChangePasswordPage onChanged={() => {
      if (path === '/change-password') window.history.replaceState(null, '', '/');
      setState({ phase: 'authed', me: { ...state.me, must_change_password: false } });
    }} />;
  }
  return (
    <App
      me={state.me}
      onLoggedOut={() => {
        setCsrfToken('');
        setState({ phase: 'unauthed' });
      }}
    />
  );
};

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary>
      <BrandingProvider>
        <ToastProvider>
          <RootRouter />
        </ToastProvider>
      </BrandingProvider>
    </ErrorBoundary>
  </StrictMode>,
);
