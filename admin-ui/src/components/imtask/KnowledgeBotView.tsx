import { useCallback, useEffect, useState } from 'react';
import { Copy, Plug, RefreshCw, Save, Users, X } from 'lucide-react';
import { api, plainError } from '../../lib/api';
import { copyText } from '../../lib/clipboard';
import { useToast } from '../../lib/toast';
import { OrgPickerModal, type SelectedDepartment, type SelectedMember } from './OrgPickerModal';

const endpoint = '/api/admin/channel-config/kb';

type ScopeMode = 'all_except' | 'allow_only';

interface SourceScope {
  mode: ScopeMode;
  departments: SelectedDepartment[];
  members: SelectedMember[];
}

interface BotConfig {
  enabled: boolean;
  running: boolean;
  restart_required: boolean;
  fields: Array<{ key: string; label: string; secret: boolean; required: boolean }>;
  values: Record<string, string>;
}

interface Overview {
  config: BotConfig;
  callback_url: string;
  sag_status: 'connected' | 'unavailable' | 'unconfigured';
  sources: Array<{ id: string; name: string; document_count: number | null }>;
  scopes: Record<string, SourceScope>;
}

const defaultScope: SourceScope = { mode: 'all_except', departments: [], members: [] };
const input = 'w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-800';
const button = 'inline-flex items-center justify-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-medium text-slate-700 disabled:opacity-50';
const primary = 'inline-flex items-center justify-center gap-2 rounded-lg bg-blue-600 px-3 py-2 text-sm font-medium text-white disabled:opacity-50';
const scopeNames: Record<ScopeMode, string> = { all_except: '默认全员可查', allow_only: '仅所选对象可查' };

function maskPhone(phone: string) {
  return phone.slice(0, 3) + '****' + phone.slice(-4);
}

export function KnowledgeBotView() {
  const toast = useToast();
  const [data, setData] = useState<Overview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [configError, setConfigError] = useState('');
  const [payload, setPayload] = useState<Record<string, string>>({});
  const [enabled, setEnabled] = useState(false);
  const [configAction, setConfigAction] = useState<'save' | 'test' | null>(null);
  const [probe, setProbe] = useState<{ zdxlz: boolean; sag: boolean } | null>(null);
  const [restartRequired, setRestartRequired] = useState(false);
  const [sourceId, setSourceId] = useState('');
  const [draft, setDraft] = useState<SourceScope | null>(null);
  const [scopeSaving, setScopeSaving] = useState(false);
  const [scopeError, setScopeError] = useState('');
  const [pickerOpen, setPickerOpen] = useState(false);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const overview = await api.get<Overview>(endpoint);
      setData(overview);
      setEnabled(overview.config.enabled);
      setPayload({});
      setSourceId(current => overview.sources.some(source => source.id === current) ? current : '');
    } catch (err) {
      setError(plainError((err as Error).message));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void refresh(); }, [refresh]);

  const config = data?.config;
  const configDirty = Boolean(config && (enabled !== config.enabled ||
    Object.entries(payload).some(([key, value]) => value.trim() && (config.fields.some(
      field => field.key === key && field.secret,
    ) || value.trim() !== config.values[key]))));
  const storedScope = data?.scopes[sourceId] ?? defaultScope;
  const scope = draft ?? storedScope;
  const actionLabel = scope.mode === 'all_except' ? '排除' : '允许';
  const busy = Boolean(configAction) || loading || scopeSaving;

  async function saveConfig() {
    setConfigAction('save');
    setConfigError('');
    setProbe(null);
    try {
      const response = await api.post<{ config: BotConfig; restart_required: boolean }>(
        endpoint + '/config', { enabled, payload },
      );
      setData(current => current && { ...current, config: response.config });
      setRestartRequired(response.restart_required);
      setPayload({});
      toast.success('机器人配置已加密保存');
      await refresh();
    } catch (err) {
      setConfigError(plainError((err as Error).message));
    } finally {
      setConfigAction(null);
    }
  }

  async function testConnection() {
    setConfigAction('test');
    setConfigError('');
    setProbe(null);
    try {
      const result = await api.post<{ checks: { zdxlz: boolean; sag: boolean } }>(endpoint + '/test', { payload });
      setProbe(result.checks);
    } catch (err) {
      setConfigError(plainError((err as Error).message));
    } finally {
      setConfigAction(null);
    }
  }

  async function saveScope() {
    setScopeSaving(true);
    setScopeError('');
    try {
      const result = await api.put<{ scope: SourceScope }>(endpoint + '/scope', {
        source_id: sourceId,
        mode: scope.mode,
        department_ids: scope.departments.map(dept => dept.dept_id),
        members: scope.members,
      });
      setData(current => current && { ...current, scopes: { ...current.scopes, [sourceId]: result.scope } });
      setDraft(null);
      toast.success('信源范围已生效');
    } catch (err) {
      setScopeError(plainError((err as Error).message));
    } finally {
      setScopeSaving(false);
    }
  }

  return (
    <div className="max-w-5xl space-y-5">
      <header className="flex items-center justify-between gap-3">
        <h2 className="text-lg font-bold text-slate-900">知识库机器人</h2>
        <button type="button" className={button} disabled={busy || configDirty || !!draft}
          onClick={() => { setProbe(null); void refresh(); }}>
          <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />刷新
        </button>
      </header>
      {error && <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
      {loading && !data && <p role="status" className="text-sm text-slate-500">正在加载知识库配置…</p>}
      {config && data && (
        <>
          <form onSubmit={event => { event.preventDefault(); if (!busy && configDirty && !draft) void saveConfig(); }}
            className="space-y-4 rounded-xl border border-slate-200 bg-white p-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <h3 className="font-semibold text-slate-900">机器人配置</h3>
                <p className="mt-1 text-sm text-slate-600">
                  {config.running ? '当前运行中' : '当前未运行'}。凭据、SAG 设置和启停在服务重启后生效。
                </p>
              </div>
              <label className="flex items-center gap-2 text-sm font-medium text-slate-800">
                <input type="checkbox" checked={enabled} disabled={busy}
                  onChange={event => setEnabled(event.target.checked)} />启用知识库机器人
              </label>
            </div>
            <p className="text-xs text-slate-500">使用独立的量子密信机器人。凭据留空时沿用已配置的值。</p>
            <div className="grid gap-3 sm:grid-cols-2">
              {config.fields.map(field => (
                <label key={field.key} className="space-y-1 text-sm font-medium text-slate-700">
                  <span>{field.label}{field.required && <span className="ml-1 text-rose-600">*</span>}</span>
                  <input type={field.secret ? 'password' : 'text'} autoComplete={field.secret ? 'new-password' : 'off'}
                    className={input} disabled={busy}
                    placeholder={field.secret ? (config.values[field.key] || '请输入') : undefined}
                    value={payload[field.key] ?? (field.secret ? '' : config.values[field.key] ?? '')}
                    onChange={event => { setProbe(null); setPayload(values => ({ ...values, [field.key]: event.target.value })); }} />
                </label>
              ))}
            </div>
            <div className="flex flex-wrap items-end gap-2">
              <label className="min-w-0 flex-1 space-y-1 text-sm font-medium text-slate-700">
                <span>公网回调地址</span>
                <input readOnly className={input} value={data.callback_url} onFocus={event => event.target.select()} />
              </label>
              <button type="button" className={button} onClick={async () => {
                if (await copyText(data.callback_url)) toast.success('已复制回调地址');
                else toast.error('复制失败，请手动复制回调地址');
              }}><Copy className="h-4 w-4" />复制</button>
            </div>
            {configError && <p role="alert" className="text-sm text-rose-700">{configError}</p>}
            {probe && (
              <p role="status" className={`text-sm ${probe.zdxlz && probe.sag ? 'text-emerald-700' : 'text-amber-800'}`}>
                量子密信{probe.zdxlz ? '获取令牌成功' : '获取令牌失败'}，SAG {probe.sag ? '登录和访问成功' : '登录或访问失败'}。
              </p>
            )}
            {(config.restart_required || restartRequired) &&
              <p role="status" className="rounded-lg bg-amber-50 px-3 py-2 text-sm text-amber-800">已保存的配置将在服务重启后生效。</p>}
            <div className="flex flex-wrap gap-2">
              <button type="button" className={button} disabled={busy} onClick={() => void testConnection()}>
                <Plug className="h-4 w-4" />{configAction === 'test' ? '测试中…' : '测试连接'}
              </button>
              <button type="submit" className={primary} disabled={busy || !configDirty || !!draft}>
                <Save className="h-4 w-4" />{configAction === 'save' ? '保存中…' : '保存配置'}
              </button>
            </div>
          </form>

          <section className="space-y-4 rounded-xl border border-slate-200 bg-white p-5">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div>
                <h3 className="font-semibold text-slate-900">信源查询范围</h3>
                <p className="mt-1 text-sm text-slate-600">新信源默认开放给已启用、未离职且绑定量子密信的成员。范围保存后即时生效。</p>
              </div>
              <span className={`text-sm ${data.sag_status === 'connected' ? 'text-emerald-700' : 'text-slate-500'}`}>
                {data.sag_status === 'connected' ? 'SAG 已连通' : data.sag_status === 'unavailable' ? 'SAG 暂不可用' : '请先配置 SAG'}
              </span>
            </div>
            {data.sources.length ? (
              <label className="block space-y-1 text-sm font-medium text-slate-700">
                <span>选择信源</span>
                <select className={input} value={sourceId} disabled={!!draft || busy || scopeSaving}
                  onChange={event => { setSourceId(event.target.value); setScopeError(''); }}>
                  <option value="">请选择</option>
                  {data.sources.map(source => (
                    <option key={source.id} value={source.id}>
                      {source.name} · {scopeNames[(data.scopes[source.id] ?? defaultScope).mode]}
                    </option>
                  ))}
                </select>
              </label>
            ) : data.sag_status === 'connected' && <p className="text-sm text-slate-500">暂无信源。</p>}
            {sourceId && (
              <div className="space-y-3 rounded-lg border border-slate-200 bg-slate-50 p-4">
                <label className="block space-y-1 text-sm font-medium text-slate-700">
                  <span>范围模式</span>
                  <select className={input} value={scope.mode} disabled={scopeSaving || busy}
                    onChange={event => setDraft({ ...scope, mode: event.target.value as ScopeMode })}>
                    <option value="all_except">默认全员可查，可排除指定部门或成员</option>
                    <option value="allow_only">仅所选部门或成员可查</option>
                  </select>
                </label>
                <p className="text-xs text-slate-500">选择部门会覆盖其全部下级部门。</p>
                <div className="flex flex-wrap gap-2">
                  {scope.departments.map(dept => (
                    <button type="button" key={dept.dept_id} className={button} disabled={scopeSaving || busy}
                      aria-label={`移除${actionLabel}部门 ${dept.name}`}
                      onClick={() => setDraft({ ...scope, departments: scope.departments.filter(d => d.dept_id !== dept.dept_id) })}>
                      部门 · {dept.name}<X className="h-3.5 w-3.5" />
                    </button>
                  ))}
                  {scope.members.map(member => (
                    <button type="button" key={member.phone} className={button} disabled={scopeSaving || busy}
                      aria-label={`移除${actionLabel}成员 ${member.name} ${maskPhone(member.phone)}`}
                      onClick={() => setDraft({ ...scope, members: scope.members.filter(m => m.phone !== member.phone) })}>
                      成员 · {member.name} {maskPhone(member.phone)}<X className="h-3.5 w-3.5" />
                    </button>
                  ))}
                  {!scope.departments.length && !scope.members.length &&
                    <span className="text-sm text-slate-500">尚未选择{actionLabel}的部门或成员</span>}
                </div>
                {scopeError && <p role="alert" className="text-sm text-rose-700">{scopeError}</p>}
                <div className="flex flex-wrap gap-2">
                  <button type="button" className={button} disabled={scopeSaving || busy} onClick={() => setPickerOpen(true)}>
                    <Users className="h-4 w-4" />选择{actionLabel}对象
                  </button>
                  {draft && <button type="button" className={button} disabled={scopeSaving}
                    onClick={() => { setDraft(null); setScopeError(''); }}>取消修改</button>}
                  <button type="button" className={primary} disabled={!draft || scopeSaving || busy} onClick={() => void saveScope()}>
                    <Save className="h-4 w-4" />{scopeSaving ? '保存中…' : '保存范围'}
                  </button>
                </div>
              </div>
            )}
          </section>
        </>
      )}
      {pickerOpen && (
        <OrgPickerModal open platform="zdxlz" onClose={() => setPickerOpen(false)} scope={{
          title: `从量子密信组织架构选择${actionLabel}对象`,
          departments: scope.departments,
          members: scope.members,
          onSelected: (departments, members) => setDraft({ ...scope, departments, members }),
        }} />
      )}
    </div>
  );
}
