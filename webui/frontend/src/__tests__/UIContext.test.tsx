import React from 'react';
import { act, renderHook } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { UIProvider, useUI } from '../store/UIContext';

function wrapper({ children }: { children: React.ReactNode }) {
  return <UIProvider>{children}</UIProvider>;
}

describe('UIContext confirm()', () => {
  it('resolves confirm Promise with true or false via resolveConfirm', async () => {
    const { result } = renderHook(() => useUI(), { wrapper });

    let promiseA!: Promise<boolean>;
    act(() => {
      promiseA = result.current.confirm('删除这条记录？', { title: '删除确认', danger: true });
    });

    expect(result.current.confirmRequest?.title).toBe('删除确认');
    expect(result.current.confirmRequest?.message).toBe('删除这条记录？');

    act(() => {
      result.current.resolveConfirm(true);
    });

    await expect(promiseA).resolves.toBe(true);
    expect(result.current.confirmRequest).toBeNull();
  });

  it('resolves the prior Promise with false when an overlapping confirm() is triggered', async () => {
    const { result } = renderHook(() => useUI(), { wrapper });

    let firstPromise!: Promise<boolean>;
    let secondPromise!: Promise<boolean>;

    act(() => {
      firstPromise = result.current.confirm('第一个确认');
    });

    act(() => {
      secondPromise = result.current.confirm('第二个确认', { title: '新确认' });
    });

    await expect(firstPromise).resolves.toBe(false);
    expect(result.current.confirmRequest?.title).toBe('新确认');
    expect(result.current.confirmRequest?.message).toBe('第二个确认');

    act(() => {
      result.current.resolveConfirm(true);
    });

    await expect(secondPromise).resolves.toBe(true);
    expect(result.current.confirmRequest).toBeNull();
  });

  it('resolves any pending confirm Promise with false on unmount', async () => {
    const { result, unmount } = renderHook(() => useUI(), { wrapper });

    let pendingPromise!: Promise<boolean>;
    act(() => {
      pendingPromise = result.current.confirm('离开前确认');
    });

    unmount();

    await expect(pendingPromise).resolves.toBe(false);
  });
});
