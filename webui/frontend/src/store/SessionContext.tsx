import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  ConversationBinding,
  createConversation,
  listConversations,
} from '../api/chat';
import { PersonaSummary, personasApi } from '../api/personas';
import { ModelResponse, modelApi } from '../api/settings';
import { CompanionState, fetchState } from '../api/state';
import { useUI } from './UIContext';

export interface SessionContextValue {
  conversations: ConversationBinding[];
  activeConversationId: string | null;
  activeConversation: ConversationBinding | null;
  setActiveConversationId: (id: string | null) => void;
  reloadConversations: () => Promise<ConversationBinding[]>;
  startNewConversation: (personaId?: string) => Promise<ConversationBinding | null>;

  personas: PersonaSummary[];
  reloadPersonas: () => Promise<void>;

  companionState: CompanionState | null;
  stateRevision: number;
  bumpState: () => void;

  modelSummary: ModelResponse | null;
  reloadModels: () => Promise<void>;
}

const SessionContext = createContext<SessionContextValue | null>(null);

export function SessionProvider({ children }: { children: React.ReactNode }) {
  const { notify, settingsOpen } = useUI();

  const [conversations, setConversations] = useState<ConversationBinding[]>([]);
  const [activeConversationId, setActiveConvState] = useState<string | null>(null);
  const [conversationsLoaded, setConversationsLoaded] = useState(false);
  const [personas, setPersonas] = useState<PersonaSummary[]>([]);
  const [companionState, setCompanionState] = useState<CompanionState | null>(null);
  const [stateRevision, setStateRevision] = useState(0);
  const [modelSummary, setModelSummary] = useState<ModelResponse | null>(null);

  const setActiveConversationId = useCallback((id: string | null) => {
    setActiveConvState(id);
    try {
      if (id) localStorage.setItem('cc-active-conv', id);
      else localStorage.removeItem('cc-active-conv');
    } catch {
      /* ignore */
    }
  }, []);

  const reloadConversations = useCallback(async () => {
    try {
      const list = await listConversations();
      const webFirst = list.filter((c) => c.platform === 'web' || !c.platform);
      setConversations(list);
      setActiveConvState((curr) => {
        let saved: string | null = null;
        try {
          saved = localStorage.getItem('cc-active-conv');
        } catch {
          /* ignore */
        }
        const candidate = curr || saved;
        if (candidate && list.some((c) => c.conversation_id === candidate)) {
          return candidate;
        }
        const pick = webFirst[0]?.conversation_id || list[0]?.conversation_id || null;
        try {
          if (pick) localStorage.setItem('cc-active-conv', pick);
          else localStorage.removeItem('cc-active-conv');
        } catch {
          /* ignore */
        }
        return pick;
      });
      setConversationsLoaded(true);
      return list;
    } catch {
      setConversationsLoaded(true);
      return [];
    }
  }, []);

  const reloadPersonas = useCallback(async () => {
    const r = await personasApi.list();
    if (r.ok && Array.isArray(r.data)) setPersonas(r.data);
  }, []);

  const reloadModels = useCallback(async () => {
    const r = await modelApi.get();
    if (r.ok && r.data) setModelSummary(r.data);
  }, []);

  const startNewConversation = useCallback(
    async (personaId?: string) => {
      try {
        const pid = personaId || personas[0]?.id || 'girlfriend_001';
        const created = await createConversation(pid, 'web');
        await reloadConversations();
        setActiveConversationId(created.conversation_id);
        return created;
      } catch (err) {
        notify(err instanceof Error ? err.message : '新建会话失败', 'error');
        return null;
      }
    },
    [personas, reloadConversations, setActiveConversationId, notify],
  );

  const bumpState = useCallback(() => setStateRevision((n) => n + 1), []);

  useEffect(() => {
    reloadConversations();
    reloadPersonas();
    reloadModels();
  }, [reloadConversations, reloadPersonas, reloadModels]);

  // Refresh models, personas, and state when settings modal closes
  const prevSettingsOpenRef = useRef(settingsOpen);
  useEffect(() => {
    if (prevSettingsOpenRef.current && !settingsOpen) {
      reloadModels();
      reloadPersonas();
      bumpState();
    }
    prevSettingsOpenRef.current = settingsOpen;
  }, [settingsOpen, reloadModels, reloadPersonas, bumpState]);

  useEffect(() => {
    if (!conversationsLoaded) return;
    let alive = true;
    fetchState(activeConversationId)
      .then((d) => {
        if (alive) setCompanionState(d);
      })
      .catch(() => {
        if (alive) setCompanionState(null);
      });
    return () => {
      alive = false;
    };
  }, [activeConversationId, stateRevision, conversationsLoaded]);

  const activeConversation = useMemo(
    () => conversations.find((c) => c.conversation_id === activeConversationId) || null,
    [conversations, activeConversationId],
  );

  const value = useMemo<SessionContextValue>(
    () => ({
      conversations,
      activeConversationId,
      activeConversation,
      setActiveConversationId,
      reloadConversations,
      startNewConversation,
      personas,
      reloadPersonas,
      companionState,
      stateRevision,
      bumpState,
      modelSummary,
      reloadModels,
    }),
    [
      conversations,
      activeConversationId,
      activeConversation,
      setActiveConversationId,
      reloadConversations,
      startNewConversation,
      personas,
      reloadPersonas,
      companionState,
      stateRevision,
      bumpState,
      modelSummary,
      reloadModels,
    ],
  );

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionContextValue {
  const ctx = useContext(SessionContext);
  if (!ctx) throw new Error('useSession must be used inside SessionProvider');
  return ctx;
}
