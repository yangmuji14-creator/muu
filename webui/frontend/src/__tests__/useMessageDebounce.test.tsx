import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useMessageDebounce } from '../hooks/useMessageDebounce';

describe('useMessageDebounce', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('batches rapid messages and flushes them joined by newline after delay', () => {
    const onFlush = vi.fn();
    const { result } = renderHook(() =>
      useMessageDebounce({
        delayMs: 220,
        conversationId: 'conv-1',
        onFlush,
      }),
    );

    act(() => {
      result.current.enqueue('第一句');
    });

    act(() => {
      vi.advanceTimersByTime(100);
      result.current.enqueue('第二句');
    });

    // Timer was reset by second enqueue, so 150ms later it still should not have flushed
    act(() => {
      vi.advanceTimersByTime(150);
    });
    expect(onFlush).not.toHaveBeenCalled();

    act(() => {
      vi.advanceTimersByTime(70);
    });
    expect(onFlush).toHaveBeenCalledTimes(1);
    expect(onFlush).toHaveBeenCalledWith('第一句\n第二句');
  });

  it('supports immediate flush without firing a duplicate timer callback', () => {
    const onFlush = vi.fn();
    const { result } = renderHook(() =>
      useMessageDebounce({
        delayMs: 220,
        conversationId: 'conv-1',
        onFlush,
      }),
    );

    act(() => {
      result.current.enqueue('立刻发');
      result.current.flush();
    });

    expect(onFlush).toHaveBeenCalledTimes(1);
    expect(onFlush).toHaveBeenCalledWith('立刻发');

    act(() => {
      vi.advanceTimersByTime(500);
    });
    expect(onFlush).toHaveBeenCalledTimes(1);
  });

  it('cancels pending queued messages when conversationId changes', () => {
    const onFlush = vi.fn();
    const { result, rerender } = renderHook(
      ({ cid }: { cid: string | null }) =>
        useMessageDebounce({
          delayMs: 220,
          conversationId: cid,
          onFlush,
        }),
      { initialProps: { cid: 'conv-1' as string | null } },
    );

    act(() => {
      result.current.enqueue('旧会话消息');
    });

    rerender({ cid: 'conv-2' });

    act(() => {
      vi.advanceTimersByTime(500);
    });

    expect(onFlush).not.toHaveBeenCalled();
  });

  it('clears pending debounce timer on unmount', () => {
    const onFlush = vi.fn();
    const { result, unmount } = renderHook(() =>
      useMessageDebounce({
        delayMs: 220,
        conversationId: 'conv-1',
        onFlush,
      }),
    );

    act(() => {
      result.current.enqueue('卸载前输入');
    });

    unmount();

    act(() => {
      vi.advanceTimersByTime(500);
    });

    expect(onFlush).not.toHaveBeenCalled();
  });
});
