import { afterEach, describe, expect, it, vi } from 'vitest';
import { chatStream, parseInlineThink } from '../api/chat';

function createControlledStream() {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });
  return {
    stream,
    enqueue(chunk: Uint8Array) {
      controller.enqueue(chunk);
    },
    close() {
      controller.close();
    },
  };
}

function createImmediateStream(chunks: Uint8Array[]) {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(chunk);
      }
      controller.close();
    },
  });
}

describe('api/chat SSE streaming & parseInlineThink', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('parses SSE events including split multi-byte UTF-8 chunks', async () => {
    const encoder = new TextEncoder();
    const ssePayload = [
      'event: phase\ndata: {"name":"think","label":"思考中…"}\n\n',
      'event: reasoning\ndata: {"text":"先理一下思路"}\n\n',
      'event: token\ndata: {"token":"你好，世界🌟"}\n\n',
      'event: sticker\ndata: {"pack":"cat","emotion":"happy","filename":"a.png","url":"/stickers/a.png"}\n\n',
      'event: done\ndata: {"reply":"你好，世界🌟","level":3,"voice_url":"/voice/1.mp3"}\n\n',
    ].join('');

    const fullBytes = encoder.encode(ssePayload);
    // Deliberately split inside multi-byte UTF-8 sequences (every 5 bytes)
    const chunks: Uint8Array[] = [];
    for (let i = 0; i < fullBytes.length; i += 5) {
      chunks.push(fullBytes.slice(i, i + 5));
    }

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(createImmediateStream(chunks), { status: 200 })),
    );

    const phases: string[] = [];
    const reasonings: string[] = [];
    const tokens: string[] = [];
    let stickerUrl = '';
    let donePayload: { reply?: string; level?: number; voice_url?: string | null } | null = null;

    await new Promise<void>((resolve, reject) => {
      chatStream({
        body: { content: 'hi', conversation_id: 'c1' },
        onPhase: ({ label }) => phases.push(label),
        onReasoning: ({ text }) => reasonings.push(text),
        onToken: ({ token }) => tokens.push(token),
        onSticker: (s) => {
          stickerUrl = s.url;
        },
        onDone: (d) => {
          donePayload = d;
          resolve();
        },
        onError: ({ error }) => reject(new Error(error)),
      });
    });

    expect(phases).toEqual(['思考中…']);
    expect(reasonings).toEqual(['先理一下思路']);
    expect(tokens).toEqual(['你好，世界🌟']);
    expect(stickerUrl).toBe('/stickers/a.png');
    expect(donePayload).toEqual({
      reply: '你好，世界🌟',
      level: 3,
      voice_url: '/voice/1.mp3',
    });
  });

  it('keeps concurrent streams isolated with independent TextDecoder instances', async () => {
    const encoder = new TextEncoder();
    const s1 = createControlledStream();
    const s2 = createControlledStream();

    let callIdx = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        callIdx += 1;
        return new Response(callIdx === 1 ? s1.stream : s2.stream, { status: 200 });
      }),
    );

    const bytes1 = encoder.encode('event: token\ndata: {"token":"春风十里"}\n\nevent: done\ndata: {"reply":"春风十里"}\n\n');
    const bytes2 = encoder.encode('event: token\ndata: {"token":"星河万里🚀"}\n\nevent: done\ndata: {"reply":"星河万里🚀"}\n\n');

    // Find split index right inside a 3-byte Chinese character for both streams
    const split1 = bytes1.indexOf(0xe6); // first byte of UTF-8 CJK char
    const split2 = bytes2.indexOf(0xe6);
    expect(split1).toBeGreaterThan(0);
    expect(split2).toBeGreaterThan(0);

    const tokens1: string[] = [];
    const tokens2: string[] = [];

    const p1 = new Promise<void>((resolve, reject) => {
      chatStream({
        body: { content: '1', conversation_id: 'conv-1' },
        onToken: ({ token }) => tokens1.push(token),
        onDone: () => resolve(),
        onError: ({ error }) => reject(new Error(error)),
      });
    });

    const p2 = new Promise<void>((resolve, reject) => {
      chatStream({
        body: { content: '2', conversation_id: 'conv-2' },
        onToken: ({ token }) => tokens2.push(token),
        onDone: () => resolve(),
        onError: ({ error }) => reject(new Error(error)),
      });
    });

    // Interleave incomplete multi-byte halves across the two concurrent streams
    s1.enqueue(bytes1.slice(0, split1 + 1));
    s2.enqueue(bytes2.slice(0, split2 + 2));
    await Promise.resolve();
    s1.enqueue(bytes1.slice(split1 + 1));
    s1.close();
    s2.enqueue(bytes2.slice(split2 + 2));
    s2.close();

    await Promise.all([p1, p2]);

    expect(tokens1).toEqual(['春风十里']);
    expect(tokens2).toEqual(['星河万里🚀']);
  });

  it('stops dispatching and suppresses onError when aborted mid-stream', async () => {
    const encoder = new TextEncoder();
    const controlled = createControlledStream();

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(controlled.stream, { status: 200 })),
    );

    const tokens: string[] = [];
    const onError = vi.fn();
    const onDone = vi.fn();

    const firstTokenSeen = new Promise<void>((resolve) => {
      const handle = chatStream({
        body: { content: 'abort me', conversation_id: 'c-abort' },
        onToken: ({ token }) => {
          tokens.push(token);
          if (tokens.length === 1) {
            handle.abort();
            resolve();
          }
        },
        onDone,
        onError,
      });
    });

    controlled.enqueue(encoder.encode('event: token\ndata: {"token":"前半段"}\n\n'));
    await firstTokenSeen;

    // Enqueue more data after abort — should be ignored
    controlled.enqueue(
      encoder.encode('event: token\ndata: {"token":"后半段"}\n\nevent: done\ndata: {"reply":"完整"}\n\n'),
    );
    controlled.close();
    await new Promise((r) => setTimeout(r, 20));

    expect(tokens).toEqual(['前半段']);
    expect(onDone).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
  });

  it('parses inline <think> blocks properly', () => {
    expect(parseInlineThink('<think>推理中')).toEqual({
      thinking: '推理中',
      reply: '',
      inThink: true,
    });
    expect(parseInlineThink('<think>思考完成</think>\n\n你好呀')).toEqual({
      thinking: '思考完成',
      reply: '你好呀',
      inThink: false,
    });
  });
});
