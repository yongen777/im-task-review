import { useEffect, useState } from 'react';
import { RefreshCw, Save } from 'lucide-react';
import { api, plainError } from '../../lib/api';
import { useToast } from '../../lib/toast';

const endpoint = '/api/admin/channel-config/kb';

interface Source {
  id: string;
  name: string;
  document_count: number | null;
  status: string;
}

interface Overview {
  sag_status: 'connected' | 'unavailable';
  sources: Source[];
  roles: Array<{ id: string; name: string; owner: string | null }>;
  grants: Array<{ role_id: string | null; source_id: string }>;
  recent: Array<{ created_at: string; summary: string; elapsed_ms: number; source_ids: string[]; status: string }>;
}

const callStatus: Record<string, string> = {
  processing: '处理中',
  answered: '已回复',
  denied: '权限未开通',
  no_match: '未命中',
  invalid_query: '问题过长',
  rate_limited: '限流',
  sag_error: '查询失败',
  send_error: '发送失败',
};

const sourceStatus: Record<string, string> = {
  ready: '就绪',
  pending: '待处理',
  processing: '处理中',
  failed: '失败',
  empty: '无文档',
  deleting: '删除中',
};

function grantsFor(data: Overview | null, roleId: string) {
  return data?.grants.filter((grant) => grant.role_id === (roleId || null)).map((grant) => grant.source_id) ?? [];
}

export function KnowledgeBotView() {
  const toast = useToast();
  const [data, setData] = useState<Overview | null>(null);
  const [roleId, setRoleId] = useState('');
  const [selected, setSelected] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    api.get<Overview>(endpoint).then((overview) => {
      if (!active) return;
      setData(overview);
      setSelected(grantsFor(overview, ''));
    }).catch((err: Error) => {
      if (active) setError(plainError(err.message));
    }).finally(() => {
      if (active) setLoading(false);
    });
    return () => { active = false; };
  }, []);

  const previous = grantsFor(data, roleId);
  const dirty = previous.length !== selected.length || selected.some((id) => !previous.includes(id));
  const existingIds = new Set(data?.sources.map(({ id }) => id));
  const sources: Source[] = [
    ...(data?.sources ?? []),
    ...previous.filter((id) => !existingIds.has(id)).map((id) => ({
      id, name: '信源信息不可用', document_count: null, status: '—',
    })),
  ];
  const sourceNames = new Map(data?.sources.map((source) => [source.id, source.name]));

  async function refresh() {
    setLoading(true);
    setError('');
    try {
      const overview = await api.get<Overview>(endpoint);
      const currentRole = overview.roles.some((role) => role.id === roleId) ? roleId : '';
      setData(overview);
      setRoleId(currentRole);
      setSelected(grantsFor(overview, currentRole));
    } catch (err) {
      setError(plainError((err as Error).message));
    } finally {
      setLoading(false);
    }
  }

  async function save() {
    setSaving(true);
    setError('');
    try {
      await api.put(endpoint, { role_id: roleId || null, source_ids: selected });
      setData((current) => current && ({
        ...current,
        grants: [
          ...current.grants.filter((grant) => grant.role_id !== (roleId || null)),
          ...selected.map((id) => ({ role_id: roleId || null, source_id: id })),
        ],
      }));
      toast.success('信源授权已保存');
    } catch (err) {
      setError(plainError((err as Error).message));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="space-y-5">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-bold text-slate-900">知识库机器人</h2>
          {data && (
            <p className={`mt-1 text-sm ${data.sag_status === 'connected' ? 'text-emerald-700' : 'text-amber-700'}`}>
              {data.sag_status === 'connected' ? 'SAG 已连通' : 'SAG 暂不可用'}
            </p>
          )}
        </div>
        <button type="button" onClick={() => void refresh()} disabled={loading || saving || dirty}
          className="inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm disabled:opacity-50">
          <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />刷新
        </button>
      </header>

      {error && <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
      {loading && !data && <p role="status" className="text-sm text-slate-500">正在加载知识库配置…</p>}
      {data && (
        <>
          <section className="overflow-hidden rounded-xl border border-slate-200 bg-white">
            <div className="flex flex-wrap items-end justify-between gap-3 border-b border-slate-100 p-4">
              <div>
                <h3 className="text-sm font-semibold">信源授权</h3>
                <p className="mt-1 text-xs text-slate-500">全员默认授权适用于已激活的启用量子密信成员，角色授权在此基础上叠加。</p>
                <label className="mt-3 flex items-center gap-2 text-sm">
                  授权对象
                  <select value={roleId} disabled={loading || saving || dirty} onChange={(event) => {
                    setRoleId(event.target.value);
                    setSelected(grantsFor(data, event.target.value));
                  }} className="max-w-xs rounded-lg border border-slate-200 px-2 py-1.5 disabled:opacity-60">
                    <option value="">全员默认</option>
                    {data.roles.map((role) => (
                      <option key={role.id} value={role.id}>{role.name}{role.owner ? `（${role.owner}）` : ''}</option>
                    ))}
                  </select>
                </label>
              </div>
              <div className="flex items-center gap-2">
                {dirty && (
                  <button type="button" onClick={() => setSelected(previous)} disabled={saving}
                    className="rounded-lg border border-slate-200 px-3 py-2 text-sm disabled:opacity-50">取消更改</button>
                )}
                <button type="button" onClick={() => void save()} disabled={!dirty || saving || loading}
                  className="inline-flex items-center gap-2 rounded-lg bg-blue-600 px-3 py-2 text-sm font-medium text-white disabled:opacity-50">
                  <Save className="h-4 w-4" />{saving ? '保存中…' : '保存授权'}
                </button>
              </div>
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead className="bg-slate-50 text-xs text-slate-600">
                  <tr><th className="px-4 py-2">可查</th><th>信源名称</th><th>信源 ID</th><th>文档数</th><th>状态</th></tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {sources.map((source) => (
                    <tr key={source.id}>
                      <td className="px-4 py-2.5">
                        <input type="checkbox" aria-label={`允许查询 ${source.name} ${source.id}`}
                          disabled={saving || loading} checked={selected.includes(source.id)}
                          onChange={(event) => setSelected(event.target.checked
                            ? [...selected, source.id] : selected.filter((id) => id !== source.id))} />
                      </td>
                      <td>{source.name}</td>
                      <td className="font-mono text-xs text-slate-500">{source.id}</td>
                      <td className="tabular-nums">{source.document_count ?? '—'}</td>
                      <td>{sourceStatus[source.status] ?? source.status}</td>
                    </tr>
                  ))}
                  {!sources.length && <tr><td colSpan={5} className="p-4 text-slate-500">暂无可显示的信源</td></tr>}
                </tbody>
              </table>
            </div>
          </section>

          <section className="overflow-hidden rounded-xl border border-slate-200 bg-white">
            <h3 className="p-4 text-sm font-semibold">最近问答记录</h3>
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead className="bg-slate-50 text-xs text-slate-600">
                  <tr><th className="px-4 py-2">时间</th><th>脱敏摘要</th><th>耗时</th><th>命中信源</th><th>状态</th></tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {data.recent.map((entry, index) => (
                    <tr key={`${entry.created_at}-${index}`}>
                      <td className="whitespace-nowrap px-4 py-2.5 tabular-nums">{entry.created_at}</td>
                      <td>{entry.summary}</td>
                      <td className="whitespace-nowrap tabular-nums">{entry.elapsed_ms} ms</td>
                      <td>{entry.source_ids.map((id) => sourceNames.get(id) ?? id).join('、') || '—'}</td>
                      <td>{callStatus[entry.status] ?? entry.status}</td>
                    </tr>
                  ))}
                  {!data.recent.length && <tr><td colSpan={5} className="p-4 text-slate-500">暂无问答记录</td></tr>}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </div>
  );
}
