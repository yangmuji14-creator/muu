import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';

export type NavTab = 'chat' | 'today' | 'memory' | 'discover' | 'personas';
export type SettingsTabKey = 'model' | 'params' | 'appearance' | 'voice' | 'integrations' | 'system';
export type ThemeMode = 'light' | 'dark';

export interface ToastMessage {
  id: number;
  text: string;
  type: 'info' | 'success' | 'error';
}

export interface ConfirmRequest {
  title: string;
  message: string;
  confirmText?: string;
  danger?: boolean;
  resolve: (ok: boolean) => void;
}

export interface UIContextValue {
  route: NavTab;
  navigate: (tab: NavTab) => void;
  theme: ThemeMode;
  setTheme: (theme: ThemeMode) => void;
  toggleTheme: () => void;
  cursorEnabled: boolean;
  setCursorEnabled: (v: boolean) => void;
  welcomeGridEnabled: boolean;
  setWelcomeGridEnabled: (v: boolean) => void;

  historyDrawerOpen: boolean;
  setHistoryDrawerOpen: (v: boolean) => void;
  stateDrawerOpen: boolean;
  setStateDrawerOpen: (v: boolean) => void;
  settingsOpen: boolean;
  settingsTab: SettingsTabKey;
  openSettings: (tab?: SettingsTabKey) => void;
  closeSettings: () => void;

  toast: ToastMessage | null;
  notify: (text: string, type?: 'info' | 'success' | 'error') => void;

  confirmRequest: ConfirmRequest | null;
  confirm: (
    message: string,
    opts?: { title?: string; confirmText?: string; danger?: boolean },
  ) => Promise<boolean>;
  resolveConfirm: (ok: boolean) => void;
}

const UIContext = createContext<UIContextValue | null>(null);

const VALID_TABS: NavTab[] = ['chat', 'today', 'memory', 'discover', 'personas'];

function parseHashTab(): NavTab {
  const raw = window.location.hash.replace(/^#\/?/, '').split('/')[0];
  if (VALID_TABS.includes(raw as NavTab)) return raw as NavTab;
  return 'chat';
}

export function UIProvider({ children }: { children: React.ReactNode }) {
  const [route, setRoute] = useState<NavTab>(() => parseHashTab());

  const [theme, setThemeState] = useState<ThemeMode>(() => {
    try {
      return localStorage.getItem('cc-theme') === 'dark' ? 'dark' : 'light';
    } catch {
      return 'light';
    }
  });

  const [cursorEnabled, setCursorState] = useState<boolean>(() => {
    try {
      return localStorage.getItem('cc-cursor') !== 'off';
    } catch {
      return true;
    }
  });

  const [welcomeGridEnabled, setWelcomeGridState] = useState<boolean>(() => {
    try {
      return localStorage.getItem('cc-welcome-grid') !== 'off';
    } catch {
      return true;
    }
  });

  const [historyDrawerOpen, setHistoryDrawerOpen] = useState(false);
  const [stateDrawerOpen, setStateDrawerOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsTab, setSettingsTab] = useState<SettingsTabKey>('model');

  const [toast, setToast] = useState<ToastMessage | null>(null);
  const toastIdRef = useRef(0);
  const toastTimerRef = useRef<number | null>(null);

  const [confirmRequest, setConfirmRequest] = useState<ConfirmRequest | null>(null);
  const confirmResolveRef = useRef<((ok: boolean) => void) | null>(null);

  const notify = useCallback((text: string, type: 'info' | 'success' | 'error' = 'info') => {
    const id = ++toastIdRef.current;
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
    }
    setToast({ id, text, type });
    toastTimerRef.current = window.setTimeout(() => {
      toastTimerRef.current = null;
      setToast((prev) => (prev?.id === id ? null : prev));
    }, 2800);
  }, []);

  const confirm = useCallback(
    (
      message: string,
      opts?: { title?: string; confirmText?: string; danger?: boolean },
    ) => {
      return new Promise<boolean>((resolve) => {
        if (confirmResolveRef.current) {
          confirmResolveRef.current(false);
        }
        confirmResolveRef.current = resolve;
        setConfirmRequest({
          title: opts?.title || '请确认',
          message,
          confirmText: opts?.confirmText || '确认',
          danger: opts?.danger,
          resolve,
        });
      });
    },
    [],
  );

  const resolveConfirm = useCallback((ok: boolean) => {
    const resolver = confirmResolveRef.current;
    confirmResolveRef.current = null;
    resolver?.(ok);
    setConfirmRequest((curr) => {
      if (curr && curr.resolve !== resolver) {
        curr.resolve(ok);
      }
      return null;
    });
  }, []);

  useEffect(() => {
    return () => {
      if (toastTimerRef.current !== null) {
        window.clearTimeout(toastTimerRef.current);
        toastTimerRef.current = null;
      }
      confirmResolveRef.current?.(false);
      confirmResolveRef.current = null;
    };
  }, []);

  const navigate = useCallback((tab: NavTab) => {
    setRoute(tab);
    window.location.hash = `/${tab}`;
  }, []);

  useEffect(() => {
    const onHash = () => setRoute(parseHashTab());
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);

  const setTheme = useCallback((next: ThemeMode) => {
    setThemeState(next);
    document.documentElement.setAttribute('data-theme', next);
    try {
      localStorage.setItem('cc-theme', next);
    } catch {
      /* ignore */
    }
  }, []);

  const toggleTheme = useCallback(() => {
    setThemeState((prev) => {
      const next: ThemeMode = prev === 'light' ? 'dark' : 'light';
      document.documentElement.setAttribute('data-theme', next);
      try {
        localStorage.setItem('cc-theme', next);
      } catch {
        /* ignore */
      }
      return next;
    });
  }, []);

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
  }, [theme]);

  const setCursorEnabled = useCallback((v: boolean) => {
    setCursorState(v);
    try {
      localStorage.setItem('cc-cursor', v ? 'on' : 'off');
    } catch {
      /* ignore */
    }
  }, []);

  const setWelcomeGridEnabled = useCallback((v: boolean) => {
    setWelcomeGridState(v);
    try {
      localStorage.setItem('cc-welcome-grid', v ? 'on' : 'off');
    } catch {
      /* ignore */
    }
  }, []);

  const openSettings = useCallback((tab: SettingsTabKey = 'model') => {
    setSettingsTab(tab);
    setSettingsOpen(true);
  }, []);

  const closeSettings = useCallback(() => {
    setSettingsOpen(false);
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === ',') {
        e.preventDefault();
        setSettingsOpen((prev) => !prev);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const value = useMemo<UIContextValue>(
    () => ({
      route,
      navigate,
      theme,
      setTheme,
      toggleTheme,
      cursorEnabled,
      setCursorEnabled,
      welcomeGridEnabled,
      setWelcomeGridEnabled,
      historyDrawerOpen,
      setHistoryDrawerOpen,
      stateDrawerOpen,
      setStateDrawerOpen,
      settingsOpen,
      settingsTab,
      openSettings,
      closeSettings,
      toast,
      notify,
      confirmRequest,
      confirm,
      resolveConfirm,
    }),
    [
      route,
      navigate,
      theme,
      setTheme,
      toggleTheme,
      cursorEnabled,
      setCursorEnabled,
      welcomeGridEnabled,
      setWelcomeGridEnabled,
      historyDrawerOpen,
      stateDrawerOpen,
      settingsOpen,
      settingsTab,
      openSettings,
      closeSettings,
      toast,
      notify,
      confirmRequest,
      confirm,
      resolveConfirm,
    ],
  );

  return <UIContext.Provider value={value}>{children}</UIContext.Provider>;
}

export function useUI(): UIContextValue {
  const ctx = useContext(UIContext);
  if (!ctx) throw new Error('useUI must be used inside UIProvider');
  return ctx;
}
