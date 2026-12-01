import { useEffect, useRef, useState } from 'react';
import { plainError } from './api';

export type ListPage<T> = { items: T[]; total: number; page: number; has_more: boolean };

export function useLoadMore<T>(
  url: string, loadPage: (url: string) => Promise<ListPage<T>>, revision = 0, delay = 0,
) {
  const scope = `${url}\n${revision}`;
  const [result, setResult] = useState<(ListPage<T> & { scope: string }) | null>(null);
  const [request, setRequest] = useState<{ scope: string; loading: boolean; error?: string } | null>(null);
  const generation = useRef(0);
  const inFlight = useRef(false);

  async function load(page: number) {
    const id = ++generation.current;
    inFlight.current = true;
    setRequest({ scope, loading: true });
    try {
      const data = await loadPage(`${url}${url.includes('?') ? '&' : '?'}page=${page}`);
      if (id !== generation.current) return;
      setResult((previous) => ({ ...data, scope, items: page > 1 && previous?.scope === scope
        ? [...previous.items, ...data.items] : data.items }));
      setRequest({ scope, loading: false });
    } catch (error) {
      if (id === generation.current) setRequest({ scope, loading: false,
        error: error instanceof Error ? plainError(error.message) : '列表加载失败' });
    } finally {
      if (id === generation.current) inFlight.current = false;
    }
  }

  useEffect(() => {
    if (!url) return;
    const timer = window.setTimeout(() => void load(1), delay);
    return () => {
      window.clearTimeout(timer);
      generation.current += 1;
      inFlight.current = false;
    };
  }, [url, loadPage, revision, delay]);

  const data = url && result?.scope === scope ? result : null;
  return {
    data,
    loading: !!url && (request?.scope !== scope || request.loading),
    error: request?.scope === scope ? request.error : undefined,
    loadMore: () => { if (data?.has_more && !inFlight.current) void load(data.page + 1); },
    retry: () => { if (!inFlight.current) void load(data ? data.page + 1 : 1); },
    updateItems: (update: (items: T[]) => T[]) => setResult((previous) =>
      previous?.scope === scope ? { ...previous, items: update(previous.items) } : previous),
  };
}
