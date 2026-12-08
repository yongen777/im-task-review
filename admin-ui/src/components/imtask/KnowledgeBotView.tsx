import { useCallback, useEffect, useRef, useState } from 'react';
import { Copy, Plus, Plug, RefreshCw, Save, X } from 'lucide-react';
import { api, plainError } from '../../lib/api';
import { copyText } from '../../lib/clipboard';
import { useToast } from '../../lib/toast';
import { AdminScopeHeader } from './AdminScopeHeader';
import { KnowledgeDocuments, type KnowledgeUploadLimits } from './KnowledgeDocuments';
import { KnowledgeScopeOptions, type ScopeDepartment, type ScopeMember } from './KnowledgeScopeOptions';

const endpoint = '/api/admin/channel-config/kb';

type ScopeMode = 'all_except' | 'allow_only';

interface SourceScope {
  mode: ScopeMode;
  departments: ScopeDepartment[];
  members: ScopeMember[];
}

interface BotConfig {
  enabled: boolean;
  running: boolean;
  restart_required: boolean;
  fields: Array<{ key: string; label: string; secret: boolean; required: boolean; group?: 'channel' | 'model' | 'ocr' }>;
  values: Record<string, string>;
}

interface Overview {
  config: BotConfig;
  callback_url: string;
  sag_status: 'connected' | 'unavailable' | 'unconfigured';
  sag_restart_required: boolean;
  sources: KnowledgeSource[];
  scopes: Record<string, SourceScope>;
  upload: KnowledgeUploadLimits;
}

interface KnowledgeSource {
  id: string;
  name: string;
  description?: string;
  document_count: number;
  status: string;
  deletion_job?: { id: string; status: string; error: string | null } | null;
}

const defaultScope: SourceScope = { mode: 'allow_only', departments: [], members: [] };
const input = 'w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-800';
const button = 'inline-flex items-center justify-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-medium text-slate-700 disabled:opacity-50';
const primary = 'inline-flex items-center justify-center gap-2 rounded-lg bg-blue-600 px-3 py-2 text-sm font-medium text-white disabled:opacity-50';
const panel = 'min-w-0 space-y-4 rounded-2xl border border-slate-200/90 bg-white p-5 shadow-2xs';
const scopeNames: Record<ScopeMode, string> = { all_except: '全员可查', allow_only: '仅所选对象可查' };
const unavailableSource = new Set(['deleting', 'delete_failed']);
const sourceStatuses: Record<string, string> = { paused: '已暂停', error: '异常', deleting: '删除中', delete_failed: '删除失败' };

function maskPhone(phone: string) {
  return phone.slice(0, 3) + '****' + phone.slice(-4);
}

export function KnowledgeBotView() {
  const toast = useToast();
  const [view, setView] = useState<'sources' | 'config'>('sources');
  const [data, setData] = useState<Overview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [configError, setConfigError] = useState('');
  const [payload, setPayload] = useState<Record<string, string>>({});
  const [enabled, setEnabled] = useState(false);
  const [configAction, setConfigAction] = useState<'save' | 'test' | null>(null);
  const [probe, setProbe] = useState<{ zdxlz: boolean; sag: boolean; llm?: boolean; rerank?: boolean; ocr?: boolean } | null>(null);
  const [restartRequired, setRestartRequired] = useState(false);
  const [sourceId, setSourceId] = useState('');
  const [draft, setDraft] = useState<SourceScope | null>(null);
  const [scopeSaving, setScopeSaving] = useState(false);
  const [scopeError, setScopeError] = useState('');
  const [scopeOpen, setScopeOpen] = useState(false);
  const [editor, setEditor] = useState<{ id?: string; name: string; description: string } | null>(null);
  const [sourceSaving, setSourceSaving] = useState(false);
  const [sourceError, setSourceError] = useState('');
  const requests = useRef(0);

  const refresh = useCallback(async (resetConfig = true, preferred?: string) => {
    const request = ++requests.current;
    if (resetConfig) {
      setLoading(true);
      setError('');
    }
    try {
      const overview = await api.get<Overview>(endpoint);
      if (request !== requests.current) return;
      if (overview.sag_status !== 'connected') {
        setData(current => current && !resetConfig
          ? { ...current, sag_status: overview.sag_status, sag_restart_required: overview.sag_restart_required }
          : overview);
      } else {
        setData(overview);
        setSourceId(current => {
          const selected = preferred || current;
          return overview.sources.some(source => source.id === selected && !unavailableSource.has(source.status))
            ? selected : overview.sources.find(source => !unavailableSource.has(source.status))?.id ?? '';
        });
      }
      if (resetConfig) {
        setEnabled(overview.config.enabled);
        setPayload({});
      }
    } catch (err) {
      if (request === requests.current) setError(plainError((err as Error).message));
    } finally {
      if (resetConfig) setLoading(false);
    }
  }, []);

  useEffect(() => { void refresh(); }, [refresh]);

  const deletingSource = data?.sources.some(source => source.status === 'deleting');
  useEffect(() => {
    if (!deletingSource || loading || sourceSaving || scopeSaving || configAction) return;
    let inFlight = false;
    const poll = async () => {
      if (document.hidden || inFlight) return;
      inFlight = true;
      try {
        await refresh(false);
      } finally {
        inFlight = false;
      }
    };
    const interval = window.setInterval(poll, 4000);
    document.addEventListener('visibilitychange', poll);
    return () => {
      window.clearInterval(interval);
      document.removeEventListener('visibilitychange', poll);
    };
  }, [configAction, deletingSource, loading, refresh, scopeSaving, sourceSaving]);

  const config = data?.config;
  const configDirty = Boolean(config && (enabled !== config.enabled ||
    Object.entries(payload).some(([key, value]) => {
      const field = config.fields.find(item => item.key === key);
      if (!field) return false;
      if (field.secret) return Boolean(value.trim()) || (!field.required && value === '' && Boolean(config.values[key]));
      return value.trim() !== (config.values[key] ?? '');
    })));
  const storedScope = data?.scopes[sourceId] ?? defaultScope;
  const selectedSource = data?.sources.find(source => source.id === sourceId && !unavailableSource.has(source.status));
  const scope = draft ?? storedScope;
  const actionLabel = scope.mode === 'all_except' ? '排除' : '允许';
  const busy = Boolean(configAction) || loading || scopeSaving || sourceSaving;

  const updateDocumentCount = useCallback((id: string, document_count: number) => {
    setData(current => current && ({
      ...current,
      sources: current.sources.map(source => source.id === id ? { ...source, document_count } : source),
    }));
  }, []);

  function selectSource(id: string, openScope: boolean) {
    setSourceId(id);
    setScopeOpen(openScope);
    setScopeError('');
  }

  async function saveSource() {
    if (!editor || !editor.name.trim() || sourceSaving) return;
    setSourceSaving(true);
    setSourceError('');
    const fields = { name: editor.name.trim(), description: editor.description.trim() };
    try {
      const path = endpoint + '/sources';
      const response = editor.id
        ? await api.put<{ source: KnowledgeSource }>(`${path}/${encodeURIComponent(editor.id)}`, fields)
        : await api.post<{ source: KnowledgeSource }>(path, fields);
      setEditor(null);
      if (!editor.id) selectSource(response.source.id, false);
      toast.success(editor.id ? '信源已更新' : '信源已创建');
      await refresh(false, editor.id ? undefined : response.source.id);
    } catch (err) {
      setSourceError(plainError((err as Error).message));
    } finally {
      setSourceSaving(false);
    }
  }

  async function deleteSource(source: KnowledgeSource) {
    if (!window.confirm(`确认删除信源「${source.name}」？该信源下的全部文档和索引都会清空，操作不可撤销。`)) return;
    setSourceSaving(true);
    setSourceError('');
    try {
      const response = await api.delete<{ job: KnowledgeSource['deletion_job'] }>(
        `${endpoint}/sources/${encodeURIComponent(source.id)}`,
      );
      setData(current => current && ({
        ...current,
        sources: response.job?.status === 'succeeded' ? current.sources.filter(item => item.id !== source.id) :
          current.sources.map(item => item.id === source.id ? { ...item, status: 'deleting', deletion_job: response.job } : item),
      }));
      if (sourceId === source.id) selectSource('', false);
      toast.success(response.job?.status === 'succeeded' ? '信源已删除' : '信源删除任务已提交');
      await refresh(false);
    } catch (err) {
      setSourceError(plainError((err as Error).message));
    } finally {
      setSourceSaving(false);
    }
  }

  function validateConfigDraft(requireAll: boolean) {
    const missing = config?.fields.find(field =>
      field.required && !field.secret && (requireAll || payload[field.key] !== undefined)
      && !(payload[field.key] ?? config.values[field.key] ?? '').trim(),
    );
    if (!missing) return true;
    setConfigError(`缺少必填项：${missing.label}`);
    return false;
  }

  async function saveConfig() {
    if (!validateConfigDraft(enabled)) return;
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
      toast.success(response.restart_required ? '机器人配置已加密保存（重启后生效）' : '机器人配置已加密保存（OCR 配置已即时生效）');
      await refresh();
    } catch (err) {
      setConfigError(plainError((err as Error).message));
    } finally {
      setConfigAction(null);
    }
  }

  async function testConnection() {
    if (!validateConfigDraft(true)) return;
    setConfigAction('test');
    setConfigError('');
    setProbe(null);
    try {
      const result = await api.post<{ checks: { zdxlz: boolean; sag: boolean; llm?: boolean; rerank?: boolean; ocr?: boolean } }>(
        endpoint + '/test', { payload },
      );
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
      setScopeOpen(false);
      toast.success('信源范围已生效');
    } catch (err) {
      setScopeError(plainError((err as Error).message));
    } finally {
      setScopeSaving(false);
    }
  }

  function configField(field: BotConfig['fields'][number]) {
    const savedValue = config?.values[field.key] || '';
    const keyCleared = field.secret && !field.required && payload[field.key] === '';
    return (
      <div key={field.key} className="space-y-1">
        <label className="block space-y-1 text-xs font-semibold text-slate-700">
          <span>{field.label}{field.required && <span className="ml-1 text-rose-600">*</span>}</span>
          <input type={field.secret ? 'password' : 'text'} autoComplete={field.secret ? 'new-password' : 'off'}
            className={input} disabled={busy}
            placeholder={field.secret ? (keyCleared ? '保存后清空' : savedValue || '请输入') : undefined}
            value={payload[field.key] ?? (field.secret ? '' : savedValue)}
            onChange={event => {
              const nextValue = event.target.value;
              setProbe(null);
              setPayload(values => {
                if (field.secret && nextValue === '') {
                  const next = { ...values };
                  delete next[field.key];
                  return next;
                }
                return { ...values, [field.key]: nextValue };
              });
            }} />
        </label>
        {field.secret && !field.required && savedValue && (
          <button type="button" className="text-xs font-semibold text-blue-700" disabled={busy}
            onClick={() => {
              setProbe(null);
              setPayload(values => {
                const next = { ...values };
                if (keyCleared) delete next[field.key];
                else next[field.key] = '';
                return next;
              });
            }}>{keyCleared ? '撤销清空' : '清空已保存密钥'}</button>
        )}
      </div>
    );
  }

  return (
    <div className="min-w-0 space-y-4">
      <AdminScopeHeader title="知识库机器人" showOwnerFilter={false}
        description={config ? (config.running ? '机器人运行中' : '机器人未运行') : '信源、文档与机器人设置'}
        actions={(
          <button type="button" className={button} disabled={busy || configDirty || !!draft}
            onClick={() => { setProbe(null); void refresh(); }}>
            <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />刷新
          </button>
        )}
      />
      {error && <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</p>}
      {loading && !data && <p role="status" className="text-sm text-slate-500">正在加载知识库配置…</p>}
      {config && data && (
        <>
          <nav aria-label="知识库机器人管理" className="inline-flex flex-wrap gap-1 rounded-xl border border-slate-200 bg-white p-1 shadow-2xs">
            {(['sources', 'config'] as const).map(item => (
              <button key={item} type="button" aria-pressed={view === item} onClick={() => setView(item)}
                className={`rounded-lg px-3.5 py-2 text-xs font-semibold ${view === item ?
                  'bg-blue-50 text-blue-700' : 'text-slate-600 hover:bg-slate-50'}`}>
                {item === 'sources' ? '信源与文档' : '机器人配置'}
              </button>
            ))}
          </nav>
          <section className={`${panel} ${view === 'config' ? '' : 'hidden'}`}>
            <div>
              <h3 className="text-sm font-bold text-slate-900">机器人配置</h3>
              <p className="mt-1 text-xs text-slate-500">凭据未编辑时沿用已保存的值。保存后重启服务生效。</p>
            </div>
            <form onSubmit={event => { event.preventDefault(); if (!busy && configDirty && !draft) void saveConfig(); }}
              className="space-y-4">
              <label className="flex items-center gap-2 text-xs font-semibold text-slate-800">
                <input type="checkbox" checked={enabled} disabled={busy}
                  onChange={event => setEnabled(event.target.checked)} />启用知识库机器人
              </label>
              <div className="grid gap-3 sm:grid-cols-2">
                {config.fields.filter(field => !field.group || field.group === 'channel').map(configField)}
              </div>
              {config.fields.some(field => field.group === 'model') && (
                <div className="space-y-3 rounded-xl border border-slate-200/80 bg-slate-50/70 p-4">
                  <div>
                    <h4 className="text-xs font-bold text-slate-800">问答大模型与精排配置（可选，私有化通用）</h4>
                    <p className="mt-0.5 text-xs text-slate-500">
                      支持任意 OpenAI 兼容对话模型与标准 Rerank 接口。留空时自动平滑降级（无精排退回 SAG 粗排，无独立模型退回 SAG 默认问答）。
                    </p>
                  </div>
                  <div className="grid gap-3 sm:grid-cols-2">
                    {config.fields.filter(field => field.group === 'model').map(configField)}
                  </div>
                </div>
              )}
              {config.fields.some(field => field.group === 'ocr') && (
                <div className="space-y-3 rounded-xl border border-slate-200/80 bg-slate-50/70 p-4">
                  <div>
                    <h4 className="text-xs font-bold text-slate-800">扫描 PDF 与图片 OCR 配置（可选，OpenAI 视觉兼容）</h4>
                    <p className="mt-0.5 text-xs text-slate-500">
                      接口地址与密钥留空时自动复用上方问答模型端点与密钥；全部留空则自动降级原流程。保存后立即生效，无需重启。
                    </p>
                  </div>
                  <div className="grid gap-3 sm:grid-cols-2">
                    {config.fields.filter(field => field.group === 'ocr').map(configField)}
                  </div>
                </div>
              )}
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
                <p role="status" className={`text-sm ${Object.values(probe).every(Boolean) ? 'text-emerald-700' : 'text-amber-800'}`}>
                  量子密信{probe.zdxlz ? '获取令牌成功' : '获取令牌失败'}，SAG {probe.sag ? '登录和访问成功' : '登录或访问失败'}
                  {probe.llm !== undefined && `，问答模型${probe.llm ? '连通正常' : '连接失败'}`}
                  {probe.rerank !== undefined && `，精排模型${probe.rerank ? '连通正常' : '连接失败'}`}
                  {probe.ocr !== undefined && `，OCR 视觉模型${probe.ocr ? '连通正常' : '连接失败'}`}。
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
          </section>

          <div className={`min-w-0 items-start gap-4 xl:grid-cols-[minmax(17rem,22rem)_minmax(0,1fr)] ${view === 'sources' ? 'grid' : 'hidden'}`}>
            <section className={panel}>
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h3 className="font-semibold text-slate-900">信源</h3>
                  <p className={`mt-1 text-sm ${data.sag_status === 'connected' ? 'text-emerald-700' : 'text-slate-500'}`}>
                    {data.sag_status === 'connected' ? 'SAG 已连通' : data.sag_status === 'unavailable' ? 'SAG 暂不可用' : '请先配置 SAG'}
                  </p>
                </div>
                <button type="button" className={primary} disabled={busy || !!draft || data.sag_status !== 'connected'}
                  onClick={() => { setSourceError(''); setEditor({ name: '', description: '' }); }}>
                  <Plus className="h-4 w-4" />新建信源
                </button>
              </div>
              {data.sag_restart_required && <p className="text-sm text-amber-800">
                当前管理的是运行中机器人的 SAG。保存的新 SAG 配置将在服务重启后使用。
              </p>}
              {!editor && sourceError && <p role="alert" className="text-sm text-rose-700">{sourceError}</p>}
              {data.sources.length ? <ul className="divide-y divide-slate-100 rounded-lg border border-slate-200">
                {data.sources.map(source => {
                  const selected = sourceId === source.id;
                  const unavailable = unavailableSource.has(source.status);
                  const disabled = busy || !!draft || data.sag_status !== 'connected';
                  return <li key={source.id} className={`space-y-2.5 p-3 ${selected ? 'bg-blue-50/60' : ''}`}>
                    <button type="button" aria-pressed={selected} className="block w-full text-left disabled:cursor-default"
                      disabled={disabled || unavailable} onClick={() => selectSource(source.id, false)}>
                      <span className={`block break-words text-sm font-semibold ${selected ? 'text-blue-800' : 'text-slate-900'}`}>{source.name}</span>
                      {source.description && <span className="mt-1 block break-words text-xs text-slate-600">{source.description}</span>}
                      {source.deletion_job?.error && <span className="mt-1 block break-words text-xs text-rose-700">{source.deletion_job.error}</span>}
                    </button>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-xs text-slate-600">{source.document_count ?? '—'} 个文档</span>
                      {(() => {
                        const sourceScope = data.scopes[source.id] ?? defaultScope;
                        const emptyAllowOnly = sourceScope.mode === 'allow_only'
                          && !sourceScope.departments.length && !sourceScope.members.length;
                        return (
                          <span className={`rounded-md px-2 py-0.5 text-[11px] font-semibold ${
                            emptyAllowOnly ? 'bg-amber-50 text-amber-800' : 'bg-slate-100 text-slate-600'
                          }`}>
                            {emptyAllowOnly ? '未授权（无人可查）' : scopeNames[sourceScope.mode]}
                          </span>
                        );
                      })()}
                      {sourceStatuses[source.status] && <span className="text-xs text-amber-800">{sourceStatuses[source.status]}</span>}
                    </div>
                    <div className="flex flex-wrap gap-2">
                      <button type="button" className={button} disabled={disabled || unavailable}
                        aria-label={`设置 ${source.name} 的查询范围`}
                        onClick={() => selectSource(source.id, true)}>范围设置</button>
                      <button type="button" className={button} disabled={disabled || unavailable}
                        aria-label={`编辑 ${source.name}`}
                        onClick={() => { setSourceError(''); setEditor({ id: source.id, name: source.name, description: source.description ?? '' }); }}>编辑</button>
                      <button type="button" className={`${button} text-rose-700`} disabled={disabled || source.status === 'deleting'}
                        aria-label={`删除 ${source.name}`}
                        onClick={() => void deleteSource(source)}>{source.status === 'delete_failed' ? '重试删除' : '删除'}</button>
                    </div>
                  </li>;
                })}
              </ul> : data.sag_status === 'connected' && <p className="text-sm text-slate-500">暂无信源。</p>}
            </section>
            {selectedSource && <KnowledgeDocuments key={selectedSource.id} endpoint={endpoint}
              sourceId={selectedSource.id} sourceName={selectedSource.name} limits={data.upload} onCount={updateDocumentCount} />}
          </div>
          {selectedSource && scopeOpen && (
            <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4">
              <section role="dialog" aria-modal="true" aria-labelledby="knowledge-scope-title"
                className="max-h-[90vh] w-full max-w-3xl space-y-4 overflow-y-auto rounded-2xl border border-slate-200 bg-white p-5 shadow-xl"
                onKeyDown={event => {
                  if (event.key === 'Escape' && !scopeSaving) { setDraft(null); setScopeOpen(false); }
                }}>
                <div className="flex items-center justify-between gap-2">
                  <h4 id="knowledge-scope-title" className="font-semibold text-slate-900">{selectedSource.name} · 查询范围</h4>
                  <button type="button" aria-label="关闭范围设置" className={button} disabled={scopeSaving} onClick={() => {
                    setDraft(null);
                    setScopeOpen(false);
                  }}><X className="h-4 w-4" /></button>
                </div>
                <label className="block space-y-1 text-sm font-medium text-slate-700">
                  <span>范围模式</span>
                  <select autoFocus className={input} value={scope.mode} disabled={scopeSaving || busy}
                    onChange={event => setDraft({ ...scope, mode: event.target.value as ScopeMode })}>
                    <option value="all_except">全员可查，可排除指定部门或成员</option>
                    <option value="allow_only">仅所选部门或成员可查</option>
                  </select>
                </label>
                <p className="text-xs text-slate-500">部门来自已激活的量子密信成员名册，勾选后含全部下级。</p>
                <KnowledgeScopeOptions key={sourceId} endpoint={endpoint} departments={scope.departments}
                  members={scope.members} disabled={busy}
                  onChange={(departments, members) => setDraft({ ...scope, departments, members })} />
                <div className="flex max-h-24 flex-wrap gap-2 overflow-y-auto">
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
                <div className="flex flex-wrap justify-end gap-2">
                  <button type="button" className={button} disabled={scopeSaving}
                    onClick={() => { setDraft(null); setScopeError(''); setScopeOpen(false); }}>取消</button>
                  <button type="button" className={primary} disabled={!draft || scopeSaving || busy} onClick={() => void saveScope()}>
                    <Save className="h-4 w-4" />{scopeSaving ? '保存中…' : '保存范围'}
                  </button>
                </div>
              </section>
            </div>
          )}
        </>
      )}
      {editor && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4">
          <form role="dialog" aria-modal="true" aria-labelledby="knowledge-source-editor" className="w-full max-w-md space-y-4 rounded-xl bg-white p-5 shadow-xl"
            onKeyDown={event => { if (event.key === 'Escape' && !sourceSaving) setEditor(null); }}
            onSubmit={event => { event.preventDefault(); void saveSource(); }}>
            <h3 id="knowledge-source-editor" className="font-semibold text-slate-900">{editor.id ? '编辑信源' : '新建信源'}</h3>
            <label className="block space-y-1 text-sm font-medium text-slate-700">
              <span>信源名称</span>
              <input required autoFocus maxLength={200} className={input} disabled={sourceSaving} value={editor.name}
                onChange={event => setEditor({ ...editor, name: event.target.value })} />
            </label>
            <label className="block space-y-1 text-sm font-medium text-slate-700">
              <span>简介</span>
              <textarea rows={3} className={input} disabled={sourceSaving} value={editor.description}
                onChange={event => setEditor({ ...editor, description: event.target.value })} />
            </label>
            {!editor.id && <p className="text-xs text-slate-500">新信源默认仅所选部门或成员可查（初始为空，任何员工不可查），创建后请在范围设置中配置授权。</p>}
            {sourceError && <p role="alert" className="text-sm text-rose-700">{sourceError}</p>}
            <div className="flex justify-end gap-2">
              <button type="button" className={button} disabled={sourceSaving} onClick={() => { setSourceError(''); setEditor(null); }}>取消</button>
              <button type="submit" className={primary} disabled={sourceSaving || !editor.name.trim()}>{sourceSaving ? '保存中…' : '保存信源'}</button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
