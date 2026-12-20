import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  ChatMessage,
  ConversationBinding,
  chatStream,
  parseInlineThink,
} from '../api/chat';

export interface StickerMeta {
  pack: string;
  emotion: string;
  filename: string;
  url: string;
}

export interface UseChatStreamOptions {
  activeConversationId: string | null;
  personaId: string;
  startNewConversation: () => Promise<ConversationBinding | null>;
  setMessages: React.Dispatch<React.SetStateAction<ChatMessage[]>>;
  onScrollToBottom?: () => void;
  onStreamComplete?: () => void;
}

export interface UseChatStreamReturn {
  streaming: boolean;
  sendStream: (combinedText: string, stickerMeta?: StickerMeta) => Promise<void>;
  handleStop: () => void;
  abortStream: () => void;
  hasActiveStream: () => boolean;
  ensureConversation: () => Promise<string | null>;
  isSelfCreatedTransition: (conversationId: string | null) => boolean;
  consumeSelfCreatedTransition: (conversationId: string | null) => boolean;
}

export function useChatStream({
  activeConversationId,
  personaId,
  startNewConversation,
  setMessages,
  onScrollToBottom,
  onStreamComplete,
}: UseChatStreamOptions): UseChatStreamReturn {
  const [streaming, setStreaming] = useState(false);

  const streamRef = useRef<{ abort: () => void } | null>(null);
  const streamSeqRef = useRef(0);
  const activeConvIdRef = useRef<string | null>(activeConversationId);
  activeConvIdRef.current = activeConversationId;
  const creatingConversationRef = useRef(false);
  const skipNextConversationResetRef = useRef<string | null>(null);

  const hasActiveStream = useCallback(() => streamRef.current !== null, []);

  const abortStream = useCallback(() => {
    streamSeqRef.current += 1;
    streamRef.current?.abort();
    streamRef.current = null;
    setStreaming(false);
  }, []);

  const handleStop = useCallback(() => {
    streamSeqRef.current += 1;
    streamRef.current?.abort();
    streamRef.current = null;
    setStreaming(false);
    setMessages((prev) => {
      const copy = [...prev];
      const last = copy[copy.length - 1];
      if (last?.role === 'assistant' && last.streaming) {
        copy[copy.length - 1] = {
          ...last,
          streaming: false,
          phaseLabel: '',
          reasoningDone: true,
        };
      }
      return copy;
    });
  }, [setMessages]);

  const ensureConversation = useCallback(async (): Promise<string | null> => {
    let cid = activeConvIdRef.current;
    if (!cid) {
      creatingConversationRef.current = true;
      try {
        const created = await startNewConversation();
        if (!created) return null;
        cid = created.conversation_id;
        if (activeConvIdRef.current !== cid) {
          skipNextConversationResetRef.current = cid;
        }
      } finally {
        creatingConversationRef.current = false;
      }
    }
    return cid;
  }, [startNewConversation]);

  const isSelfCreatedTransition = useCallback((cid: string | null) => {
    return Boolean(
      cid && (creatingConversationRef.current || skipNextConversationResetRef.current === cid),
    );
  }, []);

  const consumeSelfCreatedTransition = useCallback((cid: string | null) => {
    if (
      cid &&
      (creatingConversationRef.current || skipNextConversationResetRef.current === cid)
    ) {
      if (skipNextConversationResetRef.current === cid) {
        skipNextConversationResetRef.current = null;
      }
      return true;
    }
    skipNextConversationResetRef.current = null;
    return false;
  }, []);

  useEffect(() => {
    return () => {
      streamSeqRef.current += 1;
      streamRef.current?.abort();
      streamRef.current = null;
    };
  }, []);

  const sendStream = useCallback(
    async (combinedText: string, stickerMeta?: StickerMeta) => {
      const cid = await ensureConversation();
      if (!cid) return;

      const requestId = `web_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;

      // Abort any prior active stream cleanly before starting a new one
      streamRef.current?.abort();
      const tokenSeq = ++streamSeqRef.current;

      setStreaming(true);
      const thinkStartRef = { ts: 0 };

      setMessages((prev) => [
        ...prev,
        {
          role: 'assistant',
          content: '',
          reasoning: '',
          streaming: true,
          phaseLabel: '连接思考中…',
          timestamp: new Date().toISOString(),
        },
      ]);

      let rawAccum = '';
      let sseReasoning = '';

      const handle = chatStream({
        body: {
          content: combinedText,
          conversation_id: cid,
          persona_id: personaId,
          request_id: requestId,
          ...(stickerMeta
            ? {
                sticker: {
                  pack: stickerMeta.pack,
                  emotion: stickerMeta.emotion,
                  filename: stickerMeta.filename,
                },
              }
            : {}),
        },
        onPhase: ({ label }) => {
          if (streamSeqRef.current !== tokenSeq) return;
          setMessages((prev) => {
            const copy = [...prev];
            const last = copy[copy.length - 1];
            if (last?.role === 'assistant' && last.streaming) {
              copy[copy.length - 1] = { ...last, phaseLabel: label };
            }
            return copy;
          });
        },
        onReasoning: ({ text }) => {
          if (streamSeqRef.current !== tokenSeq) return;
          if (!thinkStartRef.ts) thinkStartRef.ts = performance.now();
          sseReasoning += text;
          setMessages((prev) => {
            const copy = [...prev];
            const last = copy[copy.length - 1];
            if (last?.role === 'assistant') {
              copy[copy.length - 1] = {
                ...last,
                reasoning: sseReasoning,
                reasoningDone: false,
                phaseLabel: '深度思考中…',
              };
            }
            return copy;
          });
        },
        onToken: ({ token }) => {
          if (streamSeqRef.current !== tokenSeq) return;
          rawAccum += token;
          const inline = parseInlineThink(rawAccum);
          if (inline.inThink && !thinkStartRef.ts) thinkStartRef.ts = performance.now();
          const finalReasoning = sseReasoning || inline.thinking;
          const isThinkActive = Boolean(
            !inline.reply && (inline.inThink || (sseReasoning && !rawAccum)),
          );

          const durationMs =
            !isThinkActive && thinkStartRef.ts
              ? Math.max(200, performance.now() - thinkStartRef.ts)
              : undefined;

          setMessages((prev) => {
            const copy = [...prev];
            const last = copy[copy.length - 1];
            if (last?.role === 'assistant') {
              copy[copy.length - 1] = {
                ...last,
                content: inline.reply,
                reasoning: finalReasoning,
                reasoningDone: !isThinkActive,
                reasoningDurationMs: durationMs ?? last.reasoningDurationMs,
                phaseLabel: isThinkActive ? '深度思考中…' : '',
              };
            }
            return copy;
          });
          onScrollToBottom?.();
        },
        onSticker: (st) => {
          if (streamSeqRef.current !== tokenSeq) return;
          setMessages((prev) => {
            const copy = [...prev];
            const last = copy[copy.length - 1];
            if (last?.role === 'assistant') {
              copy[copy.length - 1] = { ...last, sticker: st };
            }
            return copy;
          });
        },
        onDone: ({ reply, voice_url }) => {
          if (streamSeqRef.current !== tokenSeq) return;
          streamRef.current = null;
          setStreaming(false);
          const inline = parseInlineThink(reply ?? rawAccum);
          const finalReasoning = sseReasoning || inline.thinking;
          const durationMs = thinkStartRef.ts
            ? Math.max(200, performance.now() - thinkStartRef.ts)
            : undefined;

          setMessages((prev) => {
            const copy = [...prev];
            const last = copy[copy.length - 1];
            if (last?.role === 'assistant') {
              copy[copy.length - 1] = {
                ...last,
                content: inline.reply || last.content,
                reasoning: finalReasoning || last.reasoning,
                reasoningDone: true,
                reasoningDurationMs: durationMs ?? last.reasoningDurationMs,
                voice: voice_url || last.voice,
                streaming: false,
                phaseLabel: '',
              };
            }
            return copy;
          });
          onStreamComplete?.();
        },
        onError: ({ error }) => {
          if (streamSeqRef.current !== tokenSeq) return;
          streamRef.current = null;
          setStreaming(false);
          setMessages((prev) => {
            const copy = [...prev];
            const last = copy[copy.length - 1];
            if (last?.role === 'assistant') {
              copy[copy.length - 1] = {
                ...last,
                content: last.content || error,
                streaming: false,
                phaseLabel: '',
                error: true,
              };
            }
            return copy;
          });
        },
      });

      streamRef.current = handle;
    },
    [ensureConversation, personaId, setMessages, onScrollToBottom, onStreamComplete],
  );

  return {
    streaming,
    sendStream,
    handleStop,
    abortStream,
    hasActiveStream,
    ensureConversation,
    isSelfCreatedTransition,
    consumeSelfCreatedTransition,
  };
}
