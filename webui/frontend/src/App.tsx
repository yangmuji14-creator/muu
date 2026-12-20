import { Suspense, lazy } from 'react';
import { AdaptiveCursor } from './components/AdaptiveCursor';
import { ConfirmDialog } from './components/ConfirmDialog';
import { ConversationDrawer } from './components/ConversationDrawer';
import { ErrorBoundary } from './components/ErrorBoundary';
import { StateDrawer } from './components/StateDrawer';
import { Toast } from './components/Toast';
import { TopBar } from './components/TopBar';
import { useUI } from './store/UIContext';
import { ChatView } from './views/ChatView';

const TodayView = lazy(() =>
  import('./views/TodayView').then((m) => ({ default: m.TodayView })),
);
const MemoryView = lazy(() =>
  import('./views/MemoryView').then((m) => ({ default: m.MemoryView })),
);
const DiscoverView = lazy(() =>
  import('./views/DiscoverView').then((m) => ({ default: m.DiscoverView })),
);
const PersonasView = lazy(() =>
  import('./views/PersonasView').then((m) => ({ default: m.PersonasView })),
);
const SettingsModal = lazy(() =>
  import('./components/settings/SettingsModal').then((m) => ({ default: m.SettingsModal })),
);

function ViewFallback() {
  return (
    <div className="flex h-full w-full items-center justify-center pt-12 text-[13px] text-[var(--c-text-2)]">
      正在加载视图…
    </div>
  );
}

export function App() {
  const { route, settingsOpen } = useUI();

  return (
    <ErrorBoundary>
      <div className="relative h-full w-full overflow-hidden bg-[var(--c-bg)] text-[var(--c-text)]">
        <AdaptiveCursor />
        <TopBar />

        <main className="h-full w-full">
          <div className={route === 'chat' ? 'h-full w-full' : 'hidden'}>
            <ChatView />
          </div>
          {route !== 'chat' && (
            <Suspense fallback={<ViewFallback />}>
              {route === 'today' && <TodayView />}
              {route === 'memory' && <MemoryView />}
              {route === 'discover' && <DiscoverView />}
              {route === 'personas' && <PersonasView />}
            </Suspense>
          )}
        </main>

        <ConversationDrawer />
        <StateDrawer />
        {settingsOpen && (
          <Suspense fallback={null}>
            <SettingsModal />
          </Suspense>
        )}
        <ConfirmDialog />
        <Toast />
      </div>
    </ErrorBoundary>
  );
}
