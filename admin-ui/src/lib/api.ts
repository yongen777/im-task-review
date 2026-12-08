import { realApi, requestBlob } from './realApi';
import { humanizeMessage } from './toast';

export { ApiRequestError, getCsrfToken, setCsrfToken } from './realApi';

export function plainError(raw: string): string {
  return humanizeMessage(raw, '操作未成功，请稍后重试');
}

export async function exportInstancesCsv(params: Record<string, string | number | undefined>) {
  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== '') qs.set(key, String(value));
  }
  const { blob } = await requestBlob('/api/admin/instances/export?' + qs);
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = 'imtask_instances_' + new Date().toISOString().slice(0, 10) + '.csv';
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export const api = {
  get: <T = any>(path: string): Promise<T> => realApi<T>('GET', path),
  post: <T = any>(path: string, body?: any): Promise<T> => realApi<T>('POST', path, body),
  put: <T = any>(path: string, body?: any): Promise<T> => realApi<T>('PUT', path, body),
  delete: <T = any>(path: string): Promise<T> => realApi<T>('DELETE', path),
};
