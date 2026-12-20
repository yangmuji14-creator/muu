import { useCallback, useEffect, useRef } from 'react';

export interface UseMessageDebounceOptions {
  delayMs?: number;
  conversationId?: string | null;
  shouldSkipReset?: (nextConversationId: string | null) => boolean;
  onFlush: (combinedText: string) => void;
}

export interface UseMessageDebounceReturn {
  enqueue: (text: string) => void;
  flush: () => void;
  cancel: () => void;
}

export function useMessageDebounce({
  delayMs = 220,
  conversationId = null,
  shouldSkipReset,
  onFlush,
}: UseMessageDebounceOptions): UseMessageDebounceReturn {
  const timerRef = useRef<number | null>(null);
  const pendingTextsRef = useRef<string[]>([]);
  const onFlushRef = useRef(onFlush);
  onFlushRef.current = onFlush;
  const shouldSkipResetRef = useRef(shouldSkipReset);
  shouldSkipResetRef.current = shouldSkipReset;
  const prevConversationIdRef = useRef<string | null>(conversationId);

  const cancel = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    pendingTextsRef.current = [];
  }, []);

  const flush = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    if (pendingTextsRef.current.length === 0) return;
    const joined = pendingTextsRef.current.join('\n');
    pendingTextsRef.current = [];
    onFlushRef.current(joined);
  }, []);

  const enqueue = useCallback(
    (text: string) => {
      pendingTextsRef.current.push(text);
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
      timerRef.current = window.setTimeout(() => {
        flush();
      }, delayMs);
    },
    [delayMs, flush],
  );

  useEffect(() => {
    if (prevConversationIdRef.current !== conversationId) {
      prevConversationIdRef.current = conversationId;
      if (!shouldSkipResetRef.current?.(conversationId)) {
        cancel();
      }
    }
  }, [conversationId, cancel]);

  useEffect(() => {
    return () => {
      cancel();
    };
  }, [cancel]);

  return { enqueue, flush, cancel };
}
