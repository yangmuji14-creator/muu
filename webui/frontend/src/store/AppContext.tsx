import React, { createContext, useContext, useMemo } from 'react';
import { SessionContextValue, SessionProvider, useSession } from './SessionContext';
import {
  ConfirmRequest,
  NavTab,
  SettingsTabKey,
  ThemeMode,
  ToastMessage,
  UIContextValue,
  UIProvider,
  useUI,
} from './UIContext';

export type { ConfirmRequest, NavTab, SettingsTabKey, ThemeMode, ToastMessage };
export { UIProvider, useUI, SessionProvider, useSession };

export type AppContextValue = UIContextValue & SessionContextValue;

const AppContext = createContext<AppContextValue | null>(null);

function AppContextBridge({ children }: { children: React.ReactNode }) {
  const ui = useUI();
  const session = useSession();

  const value = useMemo<AppContextValue>(
    () => ({
      ...ui,
      ...session,
    }),
    [ui, session],
  );

  return <AppContext.Provider value={value}>{children}</AppContext.Provider>;
}

export function AppProvider({ children }: { children: React.ReactNode }) {
  return (
    <UIProvider>
      <SessionProvider>
        <AppContextBridge>{children}</AppContextBridge>
      </SessionProvider>
    </UIProvider>
  );
}

export function useApp(): AppContextValue {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useApp must be used inside AppProvider');
  return ctx;
}
